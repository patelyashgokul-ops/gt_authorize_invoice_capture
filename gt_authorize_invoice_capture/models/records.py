import base64
import re
from uuid import uuid4

from odoo import api, fields, models
from odoo.exceptions import AccessError

from ..services.validation import access, amount, require, validate_charge, validate_consent, provider_ready


def choices(names):
    return [(s, s.replace('_', ' ').capitalize()) for s in names.split()]


def link(model, required=True, **kw):
    return fields.Many2one(model, required=required, ondelete='restrict', **kw)


def clean(record):
    return record.with_context({'allowed_company_ids': record.env.companies.ids})


class Protected(models.AbstractModel):
    _name = 'gt.authorize.protected'
    _description = 'Controlled payment record'
    _inputs = frozenset()

    def _add_missing_default_values(self, values):
        # Keep per-user ir.default values out of protected workflow fields.
        allowed = ('state', 'processor_status', 'accounting_status', 'event_at', 'requested_at',
                   'consent_type', 'authorization_scope', 'consent_date', 'effective_date')
        return {key: self._fields[key].default(self) for key in allowed
                if key in self._fields and key not in values and self._fields[key].default} | values

    name = fields.Char(required=True, readonly=True, copy=False)
    company_id = link('res.company', readonly=True)
    _reference_unique = models.Constraint('UNIQUE(name)', 'Reference already used.')

    @api.model_create_multi
    def create(self, vals_list):
        target = clean(self)
        target.check_access('create')
        records = self.browse()
        for vals in vals_list:
            if not self._inputs or vals.keys() - self._inputs:
                raise AccessError('Only original request details can be entered.')
            data = target._prepare(dict(vals))
            data['name'] = self._table.split('_')[-1].upper() + '-' + uuid4().hex[:16].upper()
            rec = super(Protected, target).create([data])
            rec._created()
            records |= rec
        return records

    def _created(self):
        self._audit('created')

    def write(self, vals):
        raise AccessError('Use an authorized transition or create a replacement.')

    def unlink(self):
        raise AccessError('Payment history must be retained.')

    def _audit(self, event, old=False):
        self.env['gt.authorize.audit.event']._log(self, event, old)

    def _guard(self, role, states):
        access(self, role)
        self.lock_for_update()
        require(self.state in states, 'Refresh the record and check its current state.')

    def _change(self, event, **values):
        old = self.state
        super(Protected, clean(self).sudo()).write(values)
        self._audit(event, old)
        return True


class Consent(models.Model):
    _name = 'gt.authorize.consent'
    _inherit = 'gt.authorize.protected'
    _description = 'Customer payment consent'
    _inputs = set('partner_id token_id consent_type consent_date effective_date expiry_date limit_amount evidence evidence_file'.split())

    partner_id = link('res.partner')
    provider_id = link('payment.provider', readonly=True)
    token_id = link('payment.token')
    scope = fields.Char(required=True, readonly=True)
    consent_type = fields.Selection(choices('signed electronic'), required=True, default='signed')
    authorization_scope = fields.Selection(choices('staff_invoice_payments'), default='staff_invoice_payments', required=True)
    consent_date = fields.Date(required=True, default=fields.Date.today)
    effective_date = fields.Date(required=True, default=fields.Date.today)
    expiry_date = fields.Date()
    limit_amount = fields.Monetary(string='Maximum charge (zero for unlimited)')
    currency_id = link('res.currency', readonly=True)
    evidence = fields.Char(string='Signed document locator', help='Use DOC- followed by 6 to 32 uppercase letters.')
    evidence_file = fields.Binary(attachment=False, string='Evidence receipt')
    responsible_id = link('res.users', readonly=True)
    approved_by = link('res.users', False)
    approved_at = fields.Datetime()
    revoked_by = link('res.users', False)
    revoked_at = fields.Datetime()
    revocation_reason = fields.Selection(choices('customer_withdrawal replaced security_review'))
    state = fields.Selection(choices('draft active revoked expired'), default='draft', required=True)
    audit_ids = fields.One2many('gt.authorize.audit.event', 'consent_id')

    def _prepare(self, vals):
        token = self.env['payment.token'].browse(vals.get('token_id'))
        access(token, 'operator')
        p = token.provider_id.sudo()
        if vals.get('evidence'):
            require(re.fullmatch(r'DOC-[A-Z]{6,32}', vals['evidence']), 'Enter a valid document locator.')
        if vals.get('evidence_file'):
            receipt = self._fields['evidence_file'].convert_to_cache(vals['evidence_file'], self)
            require(vals.get('evidence') and receipt.content == ('SIGNED ' + vals['evidence']).encode(),
                'Only a plain signed document receipt matching the locator is permitted.')
            vals['evidence_file'] = base64.b64encode(receipt.content).decode()
        return dict(vals, company_id=p.company_id.id, provider_id=p.id, scope=p.gt_scope,
                    currency_id=self.env.ref('base.USD').id, responsible_id=self.env.uid)

    def _created(self):
        validate_consent(self, False)
        super()._created()

    def action_activate(self):
        self._guard('manager', ['draft'])
        validate_consent(self)
        self.token_id._gt_bind()
        return self._change('activated', state='active', approved_by=self.env.uid,
                            approved_at=fields.Datetime.now())

    def action_revoke(self, reason='customer_withdrawal'):
        self._guard('operator', ['active'])
        require(reason in ('customer_withdrawal', 'replaced', 'security_review'), 'Select a reason.')
        return self._change('revoked', state='revoked', revoked_by=self.env.uid,
                            revoked_at=fields.Datetime.now(), revocation_reason=reason)


class Operation(models.Model):
    _name = 'gt.authorize.operation'
    _inherit = 'gt.authorize.protected'
    _description = 'Invoice payment operation'
    _inputs = {'invoice_id', 'consent_id', 'kind', 'amount'}

    uuid = fields.Char(required=True, readonly=True)
    provider_id = link('payment.provider', index=True)
    scope = fields.Char(required=True)
    environment = fields.Selection(choices('sandbox production'), required=True)
    partner_id = link('res.partner')
    invoice_id = link('account.move', index=True)
    token_id = link('payment.token')
    consent_id = link('gt.authorize.consent')
    kind = fields.Selection(choices('authorize authorize_capture capture void refund'), required=True)
    original_id = link('gt.authorize.operation', False)
    child_ids = fields.One2many('gt.authorize.operation', 'original_id')
    transaction_id = link('payment.transaction', False, index=True)
    payment_id = link('account.payment', False)
    amount = fields.Monetary(required=True)
    currency_id = link('res.currency')
    residual = fields.Monetary()
    processor_reference = fields.Char()
    original_reference = fields.Char()
    processor_status = fields.Selection(choices(
        'not_submitted authorized captured_by_child captured_unsettled settled voided refund_pending refunded declined expired held unknown'),
        default='not_submitted', required=True)
    state = fields.Selection(choices(
        'draft awaiting_approval ready processing succeeded declined failed unknown cancelled'),
        required=True, default='draft')
    accounting_status = fields.Selection(choices('not_required pending completed exception'),
                                         required=True, default='not_required')
    requested_by = link('res.users')
    approved_by = link('res.users', False)
    requested_at = fields.Datetime(default=fields.Datetime.now)
    submitted_at = fields.Datetime()
    responded_at = fields.Datetime()
    verified_at = fields.Datetime()
    error_code = fields.Char()
    error_summary = fields.Char()
    recovery_required = fields.Boolean()
    audit_ids = fields.One2many('gt.authorize.audit.event', 'operation_id')

    _uuid_unique = models.Constraint('UNIQUE(uuid)', 'Duplicate operation UUID.')
    _reservation = models.UniqueIndex(
        "(invoice_id) WHERE state IN ('draft','awaiting_approval','ready','processing','unknown')",
        'An operation already reserves this invoice.')
    _owner = models.UniqueIndex(
        "(scope, environment, processor_reference) WHERE kind IN ('authorize','authorize_capture','refund')",
        'Processor reference already assigned.')

    def _prepare(self, vals):
        require(vals.get('kind') in ('authorize', 'authorize_capture'), 'Only new charge drafts are available.')
        inv = self.env['account.move'].browse(vals.get('invoice_id'))
        c = self.env['gt.authorize.consent'].browse(vals.get('consent_id'))
        value = validate_charge(inv, c, vals.get('amount') or 0)
        return dict(vals, uuid=str(uuid4()), amount=value, requested_by=self.env.uid,
                    provider_id=c.provider_id.id, scope=c.scope, company_id=c.company_id.id,
                    environment='sandbox' if not c.provider_id.sudo().is_live else 'production',
                    partner_id=c.partner_id.id, token_id=c.token_id.id, currency_id=c.currency_id.id,
                    residual=inv.amount_residual)

    def _created(self):
        super()._created()
        self._audit('validated')

    @api.constrains('original_id', 'processor_reference', 'kind', 'transaction_id', 'payment_id')
    def _check_owner(self):
        for op in self:
            parent = op.original_id
            if op.kind in ('capture', 'void', 'refund'):
                require(parent and parent != op and parent.scope == op.scope
                        and parent.environment == op.environment and parent.invoice_id == op.invoice_id
                        and parent.provider_id == op.provider_id and parent.token_id == op.token_id
                        and parent.company_id == op.company_id and parent.partner_id == op.partner_id
                        and parent.currency_id == op.currency_id and parent.processor_reference
                        and op.original_reference == parent.processor_reference,
                        'Original processor ownership mismatch.')
                if op.kind != 'refund':
                    require(not op.processor_reference or op.processor_reference == parent.processor_reference,
                            'Capture or void must reference the original payment.')
            tx = op.transaction_id
            if tx:
                require(tx.provider_id == op.provider_id and tx.partner_id == op.partner_id
                        and tx.currency_id == op.currency_id and op.invoice_id in tx.invoice_ids
                        and tx.token_id == op.token_id and tx.provider_reference == op.processor_reference,
                        'Native transaction mismatch.')
            require(not op.payment_id or tx and tx.payment_id == op.payment_id, 'Payment mismatch.')

    def action_cancel(self):
        self._guard('operator', ['draft'])
        access(self.invoice_id)
        return self._change('cancelled', state='cancelled')


class Refund(models.Model):
    _name = 'gt.authorize.refund.request'
    _inherit = 'gt.authorize.protected'
    _description = 'Linked refund request'
    _inputs = {'original_id', 'credit_note_id', 'amount', 'reason'}

    original_id = link('gt.authorize.operation')
    transaction_id = link('payment.transaction')
    invoice_id = link('account.move', index=True)
    partner_id = link('res.partner')
    credit_note_id = link('account.move', False)
    currency_id = link('res.currency')
    amount = fields.Monetary(required=True)
    reason = fields.Selection(choices('returned_goods duplicate billing_error cancellation'), required=True)
    requested_by = link('res.users')
    requested_at = fields.Datetime(default=fields.Datetime.now)
    approved_by = link('res.users', False)
    approved_at = fields.Datetime()
    policy = fields.Selection(choices('always threshold'))
    threshold = fields.Monetary()
    operation_id = link('gt.authorize.operation', False)
    state = fields.Selection(choices('draft submitted approved rejected processing completed cancelled exception'),
                             required=True, default='draft')
    audit_ids = fields.One2many('gt.authorize.audit.event', 'refund_id')
    _reservation = models.UniqueIndex(
        "(original_id) WHERE state IN ('draft','submitted','approved','processing','exception')",
        'An open refund already reserves this payment.')

    def _prepare(self, vals):
        op = self.env['gt.authorize.operation'].browse(vals.get('original_id'))
        access(op, 'accountant')
        op.lock_for_update()
        access(op.invoice_id)
        access(op.partner_id)
        access(op.token_id)
        p = op.provider_id.sudo()
        provider_ready(p)
        require(op.kind in ('authorize_capture', 'capture') and op.state == 'succeeded'
                and op.processor_status == 'settled' and op.transaction_id and op.processor_reference
                and op.scope == p.gt_scope and op.company_id == p.company_id
                and op.invoice_id.partner_id == op.partner_id and op.invoice_id.company_id == op.company_id
                and op.currency_id == p.available_currency_ids and op.invoice_id.currency_id == op.currency_id,
                'Select a verified settled payment.')
        access(op.transaction_id)
        op._check_owner()
        require(op.transaction_id.state == 'done' and op.currency_id.compare_amounts(
            op.amount, op.transaction_id.amount) == 0, 'Original transaction is inconsistent.')
        used = sum(self.sudo().search([('original_id', '=', op.id),
                                       ('state', '=', 'completed')]).mapped('amount'))
        value = amount(op.currency_id, vals.get('amount') or 0, op.amount - used)
        require(vals.get('reason'), 'Select a refund reason.')
        if vals.get('credit_note_id'):
            note = self.env['account.move'].browse(vals['credit_note_id'])
            access(note)
            require(note.move_type == 'out_refund' and note.state == 'posted'
                    and note.reversed_entry_id == op.invoice_id and note.partner_id == op.partner_id
                    and note.currency_id == op.currency_id and note.company_id == op.company_id,
                    'Choose a posted credit note reversing the original invoice.')
            amount(op.currency_id, value, note.amount_residual)
        return dict(vals, amount=value, company_id=op.company_id.id, partner_id=op.partner_id.id,
                    invoice_id=op.invoice_id.id, transaction_id=op.transaction_id.id,
                    currency_id=op.currency_id.id, requested_by=self.env.uid,
                    policy=p.gt_policy, threshold=p.gt_threshold)

    def _review(self, states):
        self._guard('accountant', states)
        data = self._prepare({k: self[k].id if k.endswith('_id') else self[k] for k in self._inputs})
        require(data['policy'] == self.policy and self.currency_id.compare_amounts(
            self.threshold, data['threshold']) == 0, 'Policy changed. Cancel and replace the request.')

    def action_submit(self):
        self._review(['draft'])
        require(self.requested_by == self.env.user, 'Only the maker may submit.')
        if self.policy == 'threshold' and self.currency_id.compare_amounts(self.amount, self.threshold) < 0:
            return self._change('policy_approved', state='approved', approved_at=fields.Datetime.now())
        return self._change('approval_requested', state='submitted')

    def action_approve(self):
        access(self, 'manager')
        self._review(['submitted'])
        require(self.requested_by != self.env.user, 'A different manager must approve.')
        return self._change('approved', state='approved', approved_by=self.env.uid,
                            approved_at=fields.Datetime.now())

    def action_reject(self):
        self._guard('manager', ['submitted'])
        access(self.invoice_id)
        return self._change('rejected', state='rejected')

    def action_cancel(self):
        self._guard('accountant', ['draft', 'submitted', 'approved'])
        access(self.invoice_id)
        require(self.requested_by == self.env.user or self.env.user.has_group(
            'gt_authorize_invoice_capture.manager'), 'Only the maker or manager may cancel.')
        return self._change('cancelled', state='cancelled')


class ExceptionRecord(models.Model):
    _name = 'gt.authorize.exception'
    _inherit = 'gt.authorize.protected'
    _description = 'Financial exception'

    operation_id = link('gt.authorize.operation')
    invoice_id = link('account.move', index=True)
    category = fields.Selection(choices(
        'unknown_processor_outcome duplicate_reference_conflict amount_mismatch currency_mismatch '
        'consent_invalid authorization_expired settlement_mismatch accounting_failure '
        'refund_balance_mismatch merchant_scope_mismatch'), required=True)
    severity = fields.Selection(choices('warning critical'), required=True)
    responsible_id = link('res.users', False)
    last_checked = fields.Datetime()
    state = fields.Selection(choices('open under_review resolved'), required=True, default='open')
    error_summary = fields.Char()
    resolution_note = fields.Char()
    resolved_by = link('res.users', False)
    resolved_at = fields.Datetime()

    def _open(self, operation, category):
        if not self.env.is_superuser():
            access(operation, 'manager')
        access(operation.invoice_id)
        return super(Protected, clean(self).sudo()).create({
            'name': 'EX-' + uuid4().hex, 'company_id': operation.company_id.id,
            'operation_id': operation.id, 'invoice_id': operation.invoice_id.id,
            'category': category, 'severity': 'critical', 'responsible_id': operation.requested_by.id,
            'last_checked': fields.Datetime.now(), 'error_summary': category.replace('_', ' ') + '. Check processor and ledger before retrying.',
        })


class Audit(models.Model):
    _name = 'gt.authorize.audit.event'
    _inherit = 'gt.authorize.protected'
    _description = 'Payment audit event'
    _order = 'id desc'

    actor_id = link('res.users')
    event_at = fields.Datetime(default=fields.Datetime.now)
    event = fields.Selection(choices('created activated revoked validated cancelled configuration '
                                     'approval_requested approved policy_approved rejected reserved claimed confirmed declined held unknown verified synchronized accounting accounting_failure released blocked stale duplicate capture_request authorization_request'), required=True)
    previous_state = fields.Char()
    new_state = fields.Char()
    summary = fields.Char()
    consent_id = link('gt.authorize.consent', False)
    operation_id = link('gt.authorize.operation', False)
    refund_id = link('gt.authorize.refund.request', False)
    provider_id = fields.Many2one('payment.provider')

    @api.model
    def _log(self, record, event, old=False):
        key = {'gt.authorize.operation': 'operation_id', 'gt.authorize.consent': 'consent_id',
               'gt.authorize.refund.request': 'refund_id', 'payment.provider': 'provider_id'}[record._name]
        super(Protected, clean(self).sudo()).create({
            'name': 'EV-' + uuid4().hex, 'actor_id': (record.requested_by.id if key == 'operation_id'
                and self.env.uid == 1 else self.env.uid), key: record.id,
            'company_id': record.company_id.id, 'previous_state': old, 'new_state': ('live' if record.is_live else 'test') if key == 'provider_id' else record.state,
            'event': event, 'summary': event.replace('_', ' ').capitalize(),
        })
