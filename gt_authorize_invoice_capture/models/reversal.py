"""Managed reversals use the collection worker's committed, single-use claim."""
from datetime import timedelta, timezone
from hashlib import sha256
from uuid import uuid4

from odoo import api, fields, models, Command
from odoo.exceptions import UserError

from .guards import internal
from .records import Protected, choices, clean, link
from ..services.gateway import Gateway, Result, identifier
from ..services.validation import PREFIX, access, amount, provider_ready, require

now = fields.Datetime.now
REQUEST = 'gt.authorize.refund.request'
OP = 'gt.authorize.operation'
REVERSALS = ('void', 'refund')
ACCEPTED = ('refund_pending', 'refunded')


def digest(*values):
    return sha256(repr(values).encode()).hexdigest()


def maker(record):
    access(record, 'operator' if record.env.user.has_group(PREFIX + 'operator') else 'accountant')


class Original(models.Model):
    _inherit = OP

    settled_at = fields.Datetime()
    deadline = fields.Datetime()
    confirmed_refunds = fields.Monetary()
    balance_verified = fields.Boolean()
    reserved_refunds = fields.Monetary(compute='_balances')
    available_refund = fields.Monetary(compute='_balances')
    requests = fields.One2many(REQUEST, 'original_id')
    refund_count = fields.Integer(compute='_balances')
    note_count = fields.Integer(compute='_balances')
    void_reason = fields.Selection(choices('duplicate cancellation billing_error'))
    request_id = link(REQUEST, False)
    _request_unique = models.Constraint('UNIQUE(request_id)', 'Refund already queued.')
    _one_void = models.UniqueIndex(
        "(original_id) WHERE kind='void' AND state NOT IN ('failed','cancelled','declined')",
        'Void already requested.')

    @api.depends('requests.state', 'requests.operation_id.processor_status', 'confirmed_refunds',
                 'balance_verified', 'amount')
    def _balances(self):
        for op in self:
            orders = op.requests
            op.refund_count = len(orders)
            op.note_count = len(orders.credit_note_id)
            pending = orders.filtered(lambda r: r.state in ('approved', 'processing', 'exception')
                                      and r.operation_id.processor_status not in ACCEPTED)
            op.reserved_refunds = sum(pending.mapped('amount'))
            op.available_refund = max(0, op.currency_id.round(
                op.amount - op.confirmed_refunds - op.reserved_refunds)) if op.balance_verified else 0

    def _active_void(self):
        return self.sudo().child_ids.filtered(lambda o: o.kind == 'void'
            and o.state not in ('failed', 'cancelled', 'declined'))

    def _origin(self, current=None):
        self.invoice_id._gt_fence()
        self.lock_for_update()
        p = self.provider_id
        provider_ready(p)
        self.token_id._gt_validate(p, self.partner_id)
        self._check_owner()
        tx = self.transaction_id
        require(self.kind in ('authorize', 'capture', 'authorize_capture') and self.state == 'succeeded'
                and self.processor_status in ('authorized', 'captured_unsettled', 'settled')
                and self.environment == 'sandbox' and self.scope == p.gt_scope == self.token_id.gt_scope
                and identifier(self.processor_reference) and self.merchant_ref
                and self.company_id == p.company_id == self.invoice_id.company_id
                and self.invoice_id.partner_id == self.partner_id and self.invoice_id.state == 'posted'
                and self.currency_id == self.invoice_id.currency_id == p.available_currency_ids
                and tx and tx.invoice_ids == self.invoice_id and tx.amount == self.amount
                and tx.payment_method_id == self.token_id.payment_method_id
                and not self._capture_child() and not self._active_void().filtered(lambda o: o != current),
                'Check original payment ownership and conflicting operations.')
        require(not p.with_context(active_test=False).search_count([
            ('id', '!=', p.id), ('code', '=', 'authorize'), ('is_live', '=', False),
            ('authorize_login', '=ilike', p.authorize_login)]), 'Duplicate merchant configuration.')
        if self.kind == 'authorize':
            require(tx.state == 'authorized' and not tx.payment_id, 'Authorization unavailable.')
        else:
            pay = self.payment_id
            require(tx.state == 'done' and pay and pay.move_id.state == 'posted'
                    and pay.amount == self.amount and pay.currency_id == self.currency_id
                    and pay.journal_id == p.journal_id and pay.payment_transaction_id == tx
                    and pay.partner_id == self.partner_id.commercial_partner_id
                    and pay.payment_type == 'inbound', 'Check original posted payment.')
        require(not (tx.child_transaction_ids - self.child_ids.transaction_id),
                'Review unexpected native transactions.')
        return Gateway(self)

    def _evidence(self, current=None):
        gateway = self._origin(current)
        result = gateway.verify()
        require(result.status in (('authorized',) if self.kind == 'authorize'
                else ('captured_unsettled', 'settled')), 'Original transaction cannot be verified.')
        detail = gateway.detail
        profile = detail.get('profile') or {}
        require(str(profile.get('customerProfileId')) == gateway.customer
                and str(profile.get('customerPaymentProfileId')) == gateway.payment
                and str(detail.get('responseCode')) == '1', 'Original card profile unavailable.')
        require(self.processor_status != 'settled' or result.status == 'settled', 'Settlement changed.')
        self._change('verified', processor_status=result.status, verified_at=now(), balance_verified=False)
        if result.status != 'settled':
            return {}
        try:
            stamp = gateway.settlement()
            end = now().replace(tzinfo=timezone.utc)
            require(stamp <= end and (not self.settled_at or self.settled_at == stamp.replace(tzinfo=None)),
                    'Settlement timestamp changed.')
            self._change('verified', settled_at=stamp.replace(tzinfo=None),
                         deadline=stamp.replace(tzinfo=None) + timedelta(days=180))
            require(now() < self.deadline, 'Refund window expired.')
            credits = gateway.history(stamp, end)
        except UserError:
            raise
        except Exception:
            require(False, 'Incomplete processor refund history.')
        for child in self.child_ids.filtered(lambda o: o.kind == 'refund' and o != current):
            if child.processor_status in ACCEPTED:
                row = credits.get(child.processor_reference)
                require(row and row[0] == child.amount and row[2] == child.merchant_ref
                        and (child.processor_status != 'refunded' or row[1] == 'refunded'),
                        'Refund reporting discrepancy.')
            else:
                require(child.state in ('failed', 'declined', 'cancelled'),
                        'Verify the unresolved refund first.')
        total = self.currency_id.round(sum(row[0] for row in credits.values()))
        require(self.confirmed_refunds <= total <= self.amount, 'Conflicting refund totals.')
        self._change('verified', confirmed_refunds=total, balance_verified=True)
        return credits

    def action_refresh_balance(self):
        maker(self)
        try:
            clean(self).sudo()._evidence()
        except UserError as error:
            self._change('blocked', balance_verified=False)
            self._issue('refund_window_expired' if self.deadline and self.deadline <= now()
                        else 'external_refund_discrepancy')
            return dict(type='ir.actions.client', tag='display_notification',
                        params=dict(message=str(error), type='warning', sticky=True))
        return self._open_operation()

    def action_reversal(self, mode):
        access(self, 'manager' if mode == 'void' else 'operator')
        require(mode in ('void', 'full', 'partial', 'remaining'), 'Unsupported reversal.')
        action = self.action_refresh_balance()
        if action.get('tag'):
            return action
        require((mode == 'void' and self.processor_status in ('authorized', 'captured_unsettled'))
                or (mode != 'void' and self.available_refund > 0
                    and (mode == 'partial' or (mode == 'remaining') == bool(self.confirmed_refunds))),
                'Eligibility changed. Refresh the payment before continuing.')
        return dict(type='ir.actions.act_window', res_model='gt.authorize.refund.wizard',
                    view_mode='form', target='new', context=dict(default_original_id=self.id,
                    default_mode=mode, default_amount=self.amount if mode == 'void' else
                    (0 if mode == 'partial' else self.available_refund)))

    def _queue_reversal(self, reason, request=None):
        original = clean(self).sudo()
        tx = original.transaction_id
        kind = 'refund' if request else 'void'
        if request:
            tx = internal(tx)._create_child_transaction(request.amount, is_refund=True,
                invoice_ids=[Command.set(request.credit_note_id.ids)])
        data = {k: self[k].id for k in ('invoice_id', 'partner_id', 'token_id', 'currency_id',
                                       'provider_id', 'company_id', 'consent_id')}
        key = uuid4().hex
        op = super(Protected, original).create(dict(data, name=kind.upper() + '-' + key,
            uuid=key, submission=key, kind=kind, transaction_id=tx.id, state='ready',
            scope=self.scope, environment=self.environment, original_id=self.id,
            original_reference=self.processor_reference, merchant_ref=uuid4().hex[:20],
            processor_reference=False if request else self.processor_reference,
            amount=request.amount if request else self.amount, requested_by=self.env.uid,
            request_id=request.id if request else False, void_reason=False if request else reason,
            approved_by=request.approved_by.id if request else False))
        op._change(kind + '_request', fingerprint=op._reversal_digest())
        if request:
            request._change('reserved', operation_id=op.id, state='processing')
        return op._open_operation()

    def _reversal_digest(self):
        return digest(self.uuid, self.kind, self.amount, self.original_id.id, self.original_reference,
                      self.transaction_id.id, self.merchant_ref, self.requested_by.id, self.void_reason,
                      self.scope, self.environment, self.request_id.id, self.request_id.approval_hash)

