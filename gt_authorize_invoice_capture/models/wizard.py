from odoo import api, fields, models
from odoo.exceptions import UserError

from .execution import CAPTURED
from .records import clean
from ..services.gateway import identifier
from ..services.validation import amount as validate_amount, access, require, validate_consent, PREFIX


class ProductionWizard(models.TransientModel):
    _name = 'gt.authorize.production.wizard'
    _description = 'Confirm production payments'

    provider_id = fields.Many2one('payment.provider', required=True, readonly=True)
    company_id = fields.Many2one(related='provider_id.company_id', compute_sudo=False)
    journal_id = fields.Many2one(related='provider_id.journal_id', compute_sudo=False)
    revision = fields.Char(required=True, readonly=True)
    acknowledged = fields.Boolean('I confirm all production requirements')

    @api.model_create_multi
    def create(self, vals_list):
        values = []
        for vals in vals_list:
            provider = self.env['payment.provider'].browse(vals['provider_id'])
            provider._gt_admin()
            values.append(dict(provider_id=provider.id, acknowledged=False,
                               revision=provider.write_date.isoformat()))
        return super().create(values)

    def write(self, vals):
        require(set(vals) == {'acknowledged'}, 'Reopen the production confirmation.')
        return super().write(vals)

    def action_confirm(self):
        wizard = clean(self)
        wizard.ensure_one()
        wizard.check_access('write')
        wizard.lock_for_update()
        provider = wizard.provider_id
        provider._gt_admin()
        require(wizard.create_uid == wizard.env.user and wizard.acknowledged
                and wizard.revision == provider.write_date.isoformat(),
                'Review the current provider settings and confirm all production requirements.')
        provider._gt_enable_confirmed()
        wizard.unlink()
        return {'type': 'ir.actions.client', 'tag': 'reload'}


class Invoice(models.Model):
    _inherit = 'account.move'

    gt_reserved = fields.Monetary(compute='_gt_summary', groups=PREFIX + 'reader')
    gt_available = fields.Monetary(compute='_gt_summary', groups=PREFIX + 'reader')
    gt_authorized = fields.Monetary(compute='_gt_summary', groups=PREFIX + 'reader')
    gt_captured = fields.Monetary(compute='_gt_summary', groups=PREFIX + 'reader')
    gt_pending = fields.Monetary(compute='_gt_summary', groups=PREFIX + 'reader')
    gt_blocked = fields.Monetary(compute='_gt_summary', groups=PREFIX + 'reader')

    @api.depends('amount_residual', 'gt_operation_ids.state', 'gt_operation_ids.processor_status',
                 'gt_operation_ids.accounting_status')
    def _gt_summary(self):
        for inv in self:
            ops = inv.gt_operation_ids
            reserved = ops.filtered(lambda o: o._reserved())
            inv.gt_reserved = sum(reserved.mapped('amount'))
            inv.gt_available = max(0, inv.amount_residual - inv.gt_reserved)
            inv.gt_authorized = sum(o.amount for o in reserved if o.processor_status == 'authorized')
            inv.gt_captured = sum(o.amount for o in ops if o.processor_status in CAPTURED)
            inv.gt_pending = sum(o.amount for o in reserved if o.accounting_status in ('pending', 'exception'))
            inv.gt_blocked = sum(o.amount for o in reserved if o.state in ('unknown', 'processing'))

    def action_gt_payment(self):
        access(self, 'operator')
        require(self.state == 'posted' and self.move_type == 'out_invoice' and self.gt_available > 0
                and self.currency_id == self.env.ref('base.USD'), 'Select an open USD customer invoice.')
        eligible = self.env['gt.authorize.invoice.payment.wizard']._eligible(self)
        require(eligible, 'Activate consent for this customer and an eligible card first.')
        return dict(type='ir.actions.act_window', res_model='gt.authorize.invoice.payment.wizard',
                    view_mode='form', target='new', name='Authorize.Net Payment',
                    context=dict(default_invoice_id=self.id, default_amount=self.gt_available,
                                 default_consent_id=eligible[0].id))


class Wizard(models.TransientModel):
    _name = 'gt.authorize.invoice.payment.wizard'
    _description = 'Confirm invoice payment'

    invoice_id = fields.Many2one('account.move', required=True)
    company_id = fields.Many2one(related='invoice_id.company_id', compute_sudo=False)
    partner_id = fields.Many2one(related='invoice_id.partner_id', compute_sudo=False)
    currency_id = fields.Many2one(related='invoice_id.currency_id', compute_sudo=False)
    total = fields.Monetary(related='invoice_id.amount_total', compute_sudo=False)
    residual = fields.Monetary(related='invoice_id.amount_residual', compute_sudo=False)
    reserved = fields.Monetary(related='invoice_id.gt_reserved', compute_sudo=False)
    available = fields.Monetary(related='invoice_id.gt_available', compute_sudo=False)
    eligible_ids = fields.Many2many('gt.authorize.consent', compute='_choices')
    consent_id = fields.Many2one('gt.authorize.consent', required=True)
    provider_id = fields.Many2one(related='consent_id.provider_id', compute_sudo=False)
    consent_state = fields.Selection(related='consent_id.state', compute_sudo=False)
    card = fields.Char(compute='_choices')
    amount = fields.Monetary(required=True)
    kind = fields.Selection([('authorize', 'Authorize only — reserve funds'),
                             ('authorize_capture', 'Authorize and capture — collect payment')], required=True)
    live = fields.Boolean(compute='_choices')
    confirmed = fields.Boolean('I confirm this operation and amount')

    @api.constrains('invoice_id', 'consent_id')
    def _check_documents(self):
        for wizard in self:
            access(wizard.invoice_id, 'operator')
            access(wizard.consent_id)
            require(wizard.invoice_id.company_id == wizard.consent_id.company_id,
                    'Choose consent from the invoice company.')

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if 'amount' in vals:
                validate_amount(self.env.ref('base.USD'), vals['amount'], vals['amount'])
        return super().create(vals_list)

    def write(self, vals):
        if 'amount' in vals:
            validate_amount(self.env.ref('base.USD'), vals['amount'], vals['amount'])
        return super().write(vals)

    def _eligible(self, inv):
        access(inv, 'operator')
        records = self.env['gt.authorize.consent'].search([
            ('partner_id', '=', inv.partner_id.id), ('company_id', '=', inv.company_id.id),
            ('state', '=', 'active')])
        valid = records.browse()
        for c in records:
            try:
                validate_consent(c)
                if identifier(c.token_id.authorize_profile) and identifier(c.token_id.provider_ref):
                    valid |= c
            except UserError:
                continue
        return valid

    @api.depends('invoice_id', 'consent_id')
    def _choices(self):
        for w in self:
            w.eligible_ids = w._eligible(w.invoice_id) if w.invoice_id else False
            # Operators can see the environment of an eligible consent, never provider credentials.
            w.live = bool(w.consent_id and w.consent_id in w.eligible_ids
                          and w.consent_id.provider_id.sudo().is_live)
            suffix = (w.consent_id.token_id.payment_details or '')[-4:]
            w.card = 'Card •••• ' + (suffix if suffix.isdigit() else '')

    def action_submit(self):
        access(self, 'operator')
        w = clean(self)
        w.lock_for_update()
        require(w.confirmed and w.consent_id in w._eligible(w.invoice_id), 'Confirm an eligible payment.')
        key = 'wizard-%s' % w.id
        ops = w.env['gt.authorize.operation']
        existing = ops.search([('submission', '=', key)])
        if existing:
            existing._audit('duplicate')
            return existing._open_operation()
        op = ops.create(dict(invoice_id=w.invoice_id.id, consent_id=w.consent_id.id,
                             amount=w.amount, kind=w.kind))
        return op._queue_payment(key)
