from uuid import uuid4

from odoo import api, fields, models
from odoo.exceptions import AccessError

from ..services.gateway import authenticate
from ..services.validation import access, require, provider_ready, PREFIX


class Provider(models.Model):
    _inherit = 'payment.provider'

    gt_enabled = fields.Boolean('Backend invoice operations', copy=False)
    gt_production = fields.Boolean('Permit production operations', copy=False)
    gt_policy = fields.Selection([('always', 'Always'), ('manager', 'Manager may request directly'), ('threshold', 'At or above threshold')],
                                 default='always', required=True, string='Refund approval')
    gt_threshold = fields.Float('Approval threshold (USD)', digits=(16, 2))
    gt_scope = fields.Char(copy=False, readonly=True)
    _gt_unique_scope = models.Constraint('UNIQUE(gt_scope)', 'Merchant scope must be unique.')

    @api.model
    def load(self, fields, data):
        if {'gt_enabled', 'gt_scope', 'gt_production'}.intersection(fields):
            raise AccessError(self.env._('Manage invoice payment activation on the provider form.'))
        return super().load(fields, data)

    def _gt_environment(self):
        return 'production' if self.is_live else 'sandbox'

    def _gt_methods(self):
        journal = self.journal_id
        require(journal.active and journal.company_id == self.company_id and journal.type == 'bank'
                and (not journal.currency_id or journal.currency_id == self.available_currency_ids),
                'Configure a matching USD bank journal.')
        incoming = journal.inbound_payment_method_line_ids.filtered(lambda l: l.payment_provider_id == self)
        outgoing = journal.outbound_payment_method_line_ids.filtered(lambda l: l.code == 'manual')
        for method, direction in [(incoming, 'receipts'), (outgoing, 'payments')]:
            account = method.payment_account_id
            require(len(method) == 1 and account and account.active and account.reconcile
                    and account.account_type in ('asset_current', 'liability_current')
                    and self.company_id in account.company_ids and account != journal.default_account_id
                    and (not account.currency_id or account.currency_id == self.available_currency_ids),
                    'Configure one eligible method with a separate outstanding account for ' + direction + '.')
        return incoming, outgoing

    def _gt_admin(self):
        self.ensure_one()
        if not self.env.user.has_group('base.group_system') or self.company_id not in self.env.companies:
            raise AccessError('Settings access in the provider company is required.')
        self.check_access('write')
        self.lock_for_update()

    def action_gt_enable(self):
        self._gt_admin()
        require(self.code == 'authorize' and self.is_live and not self.gt_production,
                'Select a suspended live Authorize.Net provider.')
        confirmation = self.env['gt.authorize.production.wizard'].create({'provider_id': self.id})
        return dict(type='ir.actions.act_window', res_model=confirmation._name,
                    name=self.env._('Confirm production payments'), res_id=confirmation.id,
                    view_mode='form', target='new')

    def _gt_enable_confirmed(self):
        self._gt_admin()
        require(self.is_live and self.active and self.code == 'authorize'
                and not self.gt_production and self.gt_policy == 'always'
                and self.authorize_login and self.authorize_transaction_key
                and self.available_currency_ids == self.env.ref('base.USD') == self.company_id.currency_id
                and self.payment_method_ids.filtered(lambda m: m.active and m.code == 'card'),
                'Review live merchant, USD card and mandatory independent approval settings.')
        require(not self.sudo().with_context(active_test=False).search_count([
            ('id', '!=', self.id), ('code', '=', 'authorize'), ('is_live', '=', True),
            ('authorize_login', '=ilike', self.authorize_login)]), 'Duplicate live merchant.')
        self._gt_methods()
        require(authenticate(self), 'Merchant authentication failed. Verify native credentials.')
        super(Provider, self).write(dict(gt_scope=self.gt_scope or uuid4().hex,
                                         gt_enabled=True, gt_production=True))
        self._gt_configured()
        self.env['gt.authorize.audit.event']._log(self, 'production_acknowledged')
        return True

    def action_gt_suspend(self):
        self._gt_admin()
        return self.write({'gt_enabled': False})

    @api.model_create_multi
    def create(self, vals_list):
        require(not any(v.get('gt_production') for v in vals_list), 'Enable production separately.')
        providers = super().create([dict(v, gt_scope=uuid4().hex, gt_production=False) for v in vals_list])
        for p in providers.filtered('gt_enabled'):
            p._gt_configured()
        return providers

    def write(self, vals):
        if 'gt_scope' in vals:
            raise AccessError('Merchant identifiers are generated internally.')
        if 'gt_production' in vals and vals['gt_production'] is not False:
            self.check_access('write')
            require(False, 'Use the dedicated production confirmation.')
        if vals.get('gt_enabled') is False or vals.get('gt_production') is False:
            vals = dict(vals, gt_enabled=False, gt_production=False)
        if {'authorize_transaction_key', 'journal_id', 'gt_policy', 'available_currency_ids'} & vals.keys():
            for provider in self.filtered('gt_production'):
                provider.action_gt_suspend()
        rotate = {'authorize_login', 'company_id', 'is_live', 'code'} & vals.keys()
        settings = {'gt_enabled', 'gt_production', 'gt_policy', 'gt_threshold'} & vals.keys()
        if vals.get('active') is False:
            vals = dict(vals, gt_enabled=False, gt_production=False)
        if rotate or settings:
            for p in self:
                changes = dict(vals)
                changed = any((p[k].id if k == 'company_id' else p[k]) != vals[k] for k in rotate)
                if changed or not p.gt_scope:
                    changes['gt_scope'] = uuid4().hex
                if changed:
                    p.lock_for_update()
                    require(not self.env['gt.authorize.operation'].sudo().search([
                        ('provider_id', '=', p.id)]).filtered(lambda o: o._reserved()),
                        'Resolve active payments before replacing this merchant.')
                    changes['gt_production'] = False
                    changes.setdefault('gt_enabled', False)
                super(Provider, p).write(changes)
        else:
            super().write(vals)
        if settings or rotate or {'available_currency_ids', 'active', 'authorize_transaction_key',
                                  'authorize_signature_key'} & vals.keys():
            for p in self.filtered(lambda r: r.code == 'authorize' or r.gt_enabled):
                p._gt_configured()
        return True

    def _gt_configured(self):
        if self.gt_enabled:
            provider_ready(self)
        require(not self.gt_production or (self.is_live and self.gt_enabled and self.gt_policy == 'always'),
                'Suspend production before changing settings.')
        require(self.gt_policy != 'threshold' or 0 < self.gt_threshold < float('inf'),
                'Set a positive refund threshold.')
        self.env['gt.authorize.audit.event']._log(self, 'configuration')


class Token(models.Model):
    _inherit = 'payment.token'

    gt_scope = fields.Char(readonly=True, copy=False)

    @api.model
    def load(self, fields, data):
        if 'gt_scope' in fields:
            raise AccessError(self.env._('Merchant binding is internal.'))
        return super().load(fields, data)

    @api.model_create_multi
    def create(self, vals_list):
        tokens = super().create([dict(v, gt_scope=False) for v in vals_list])
        for token in tokens.sudo():
            if token.provider_id.code == 'authorize':
                super(Token, token).write({'gt_scope': token.provider_id.gt_scope})
        return tokens

    def write(self, vals):
        if 'gt_scope' in vals:
            raise AccessError('Merchant binding is internal.')
        if {'provider_id', 'partner_id', 'provider_ref', 'authorize_profile', 'payment_method_id'} & vals.keys():
            require(not self.env['gt.authorize.consent'].sudo().search_count([('token_id', 'in', self.ids)]),
                    'Replace tokens linked to consent instead of reassigning them.')
        return super().write(vals)

    def _gt_validate(self, provider, partner):
        method = self.payment_method_id.sudo()
        require(self.active and self.partner_id == partner and self.provider_id == provider
                and self.company_id == provider.company_id and self.provider_ref and self.authorize_profile
                and (not self.gt_scope or self.gt_scope == provider.gt_scope),
                'Check token ownership, merchant and active status.')
        require(method.active and method.provider_id == provider
                and (method.primary_payment_method_id or method).code == 'card',
                'Only an active card payment method is supported.')

    def _gt_bind(self):
        # Pre-installation tokens require manager verification at activation.
        self.lock_for_update()
        if not self.gt_scope:
            super(Token, self.sudo()).write({'gt_scope': self.provider_id.sudo().gt_scope})


class Transaction(models.Model):
    _inherit = 'payment.transaction'

    gt_operation_ids = fields.One2many('gt.authorize.operation', 'transaction_id', readonly=True,
                                      groups=PREFIX + 'reader')


class Payment(models.Model):
    _inherit = 'account.payment'

    gt_operation_ids = fields.One2many('gt.authorize.operation', 'payment_id', readonly=True,
                                      groups=PREFIX + 'reader')


class Invoice(models.Model):
    _inherit = 'account.move'

    gt_operation_ids = fields.One2many('gt.authorize.operation', 'invoice_id', readonly=True,
                                      groups=PREFIX + 'reader')

    def action_gt_operations(self):
        access(self, 'reader')
        require(self.move_type == 'out_invoice', 'Select a customer invoice.')
        return dict(type='ir.actions.act_window', name='Payment operations',
                    res_model='gt.authorize.operation', view_mode='list,form',
                    domain=[('invoice_id', '=', self.id)], context={'default_invoice_id': self.id})
