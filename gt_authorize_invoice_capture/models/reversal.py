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
    can_request = fields.Boolean(compute='_balances')
    void_pending = fields.Boolean(compute='_balances')
    refund_count = fields.Integer(compute='_balances')
    note_count = fields.Integer(compute='_balances')
    void_reason = fields.Selection(choices('duplicate cancellation billing_error'))
    request_id = link(REQUEST, False)
    _request_unique = models.Constraint('UNIQUE(request_id)', 'Refund already queued.')
    _one_void = models.UniqueIndex(
        "(original_id) WHERE kind='void' AND state NOT IN ('failed','cancelled','declined')",
        'Void already requested.')

    @api.depends('requests.state', 'requests.operation_id.processor_status', 'confirmed_refunds',
                 'balance_verified', 'amount', 'deadline', 'child_ids.state', 'processor_status')
    def _balances(self):
        for op in self:
            orders = op.requests
            op.refund_count = len(orders)
            op.note_count = len(orders.credit_note_id)
            op.void_pending = bool(op._active_void())
            op.can_request = bool(op.processor_status == 'settled' and op.balance_verified
                                  and op.deadline and op.deadline > now() and not orders.filtered(
                                      lambda r: r.state in ('draft', 'submitted', 'approved',
                                                            'processing', 'exception')))
            pending = orders.filtered(lambda r: r.state in ('approved', 'processing', 'exception')
                                      and r.operation_id.processor_status not in ACCEPTED)
            op.reserved_refunds = sum(pending.mapped('amount'))
            op.available_refund = max(0, op.currency_id.round(
                op.amount - op.confirmed_refunds - op.reserved_refunds)) if op.balance_verified else 0

    def _active_void(self):
        return self.sudo().child_ids.filtered(lambda o: o.kind == 'void'
            and o.state not in ('failed', 'cancelled', 'declined'))

    def _verified_origin(self, current=None, *, reporting=False):
        self.invoice_id._gt_fence()
        self.lock_for_update()
        p = self.provider_id
        if not reporting:
            provider_ready(p)
        self.token_id._gt_validate(p, self.partner_id)
        self._check_owner()
        tx = self.transaction_id
        require(not self.external_hold and self.kind in ('authorize', 'capture', 'authorize_capture') and self.state == 'succeeded'
                and self.processor_status in ('authorized', 'captured_unsettled', 'settled')
                and self.environment == p._gt_environment() and self.scope == p.gt_scope == self.token_id.gt_scope
                and identifier(self.processor_reference) and self.merchant_ref
                and self.company_id == p.company_id == self.invoice_id.company_id
                and self.invoice_id.partner_id == self.partner_id and self.invoice_id.state == 'posted'
                and self.currency_id == self.invoice_id.currency_id == p.available_currency_ids
                and tx and tx.invoice_ids == self.invoice_id and tx.amount == self.amount
                and tx.payment_method_id == self.token_id.payment_method_id
                and not self._capture_child() and not self._active_void().filtered(lambda o: o != current),
                'Check original payment ownership and conflicting operations.')
        require(not p.with_context(active_test=False).search_count([
            ('id', '!=', p.id), ('code', '=', 'authorize'), ('is_live', '=', p.is_live),
            ('authorize_login', '=ilike', p.authorize_login)]), 'Duplicate merchant configuration.')
        if self.kind == 'authorize':
            require(tx.state == 'authorized' and not tx.payment_id, 'Authorization unavailable.')
        elif not self.payment_id:
            require(self.processor_status == 'captured_unsettled'
                    and self.accounting_status in ('pending', 'exception')
                    and tx.state == 'done' and not tx.payment_id and not tx.is_post_processed
                    and not self.env['account.payment'].sudo().search_count([
                        ('payment_transaction_id', '=', tx.id)]),
                    'Resolve accounting before requesting a refund.')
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

    def _evidence(self, current=None, recovery=False, verified=None):
        gateway = self._verified_origin(current, reporting=recovery or bool(verified))
        if verified:
            gateway, result = verified
        else:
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
        require(self.payment_id and self.accounting_status == 'completed',
                'Complete receipt accounting before refund review.')
        try:
            stamp = gateway.settlement()
            end = now().replace(tzinfo=timezone.utc)
            require(stamp <= end and (not self.settled_at or self.settled_at == stamp.replace(tzinfo=None)),
                    'Settlement timestamp changed.')
            self._change('verified', settled_at=stamp.replace(tzinfo=None),
                         deadline=stamp.replace(tzinfo=None) + timedelta(days=180))
            require(now() < self.deadline, 'Refund window expired.')
            credits = gateway.history(stamp, end)
            self._bind_batch(gateway, gateway.detail)
            for number, (value, status, order) in credits.items():
                if not self.child_ids.filtered(lambda c: c.kind == 'refund' and (
                        c.processor_reference == number or c.merchant_ref == order)):
                    self._observe('external refund', status, number, value)
                    self._issue('external_refund_detected')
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
        if current and current.kind == 'refund':
            matches = [(ref, row) for ref, row in credits.items() if row[2] == current.merchant_ref]
            if recovery:
                require(len(matches) == 1 and matches[0][1][0] == current.amount
                        and (not current.processor_reference or matches[0][0] == current.processor_reference),
                        'No unique refund match.')
            else:
                require(not matches, 'Processor order already exists.')
        total = self.currency_id.round(sum(row[0] for row in credits.values()))
        require(self.confirmed_refunds <= total <= self.amount, 'Conflicting refund totals.')
        self._change('verified', confirmed_refunds=total, balance_verified=True)
        if recovery:
            return credits, gateway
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

    def action_reversal(self, mode=None):
        mode = mode or self.env.context.get("reversal_mode")
        access(self, 'manager' if mode == 'void' else 'operator')
        require(mode in ('void', 'full', 'partial', 'remaining'), 'Unsupported reversal.')
        action = self.action_refresh_balance()
        if action.get('tag'):
            return action
        require((mode == 'void' and self.processor_status in ('authorized', 'captured_unsettled'))
                or (mode != 'void' and self.available_refund > 0
                    and (mode == 'partial' or (mode == 'remaining') == bool(self.confirmed_refunds))),
                'Eligibility changed. Refresh the payment before continuing.')
        return dict(type='ir.actions.act_window', name=self.env._('Review reversal'), res_model='gt.authorize.refund.wizard',
                    view_mode='form', target='new', context=dict(default_original_id=self.id,
                    default_mode=mode, default_amount=self.amount if mode == 'void' else
                    (0 if mode == 'partial' else self.available_refund)))

    def action_open_related(self):
        access(self, 'reader')
        notes = self.env.context.get('show_notes')
        records = self.requests.credit_note_id if notes else self.requests
        return dict(type='ir.actions.act_window', res_model=records._name, view_mode='list,form',
                    domain=[('id', 'in', records.ids)], context={'create': False})

    def _queue_reversal(self, reason, request=None):
        self.flush_model(['state'])
        original = clean(self).sudo()
        tx = original.transaction_id
        kind = 'refund' if request else 'void'
        if not request and self.accounting_status == 'pending':
            self._change('blocked', recovery_required=True)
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


    def _prepare_dispatch(self):
        if self.kind not in REVERSALS:
            return super()._prepare_dispatch()
        require(self.state == 'processing' and self.attempt, 'Missing claim.')
        req = self.request_id
        try:
            actor = clean(self.with_user(self.requested_by))
            access(actor, 'manager')
            require(actor.env.user.active and self.fingerprint == self._reversal_digest(), 'Intent changed.')
            self._check_owner()
            actor._journal()
            self.original_id._evidence(self)
            require(now() - self.submitted_at < timedelta(minutes=4),
                    'Dispatch review took too long. Verify again.')
            if self.kind == 'void':
                require(self.original_id.processor_status in ('authorized', 'captured_unsettled')
                        and self.amount == self.original_id.amount and self.transaction_id == self.original_id.transaction_id,
                        'Void unavailable. Check settlement and request a refund separately if eligible.')
            else:
                req._validate_request(approved=True)
                require(req.operation_id == self and req.state == 'processing' and req.amount == self.amount
                        and req.original_id == self.original_id and self.transaction_id.state == 'draft'
                        and self.transaction_id.amount == -self.amount
                        and self.transaction_id.invoice_ids == req.credit_note_id, 'Refund changed.')
            return Gateway(self)
        except UserError as error:
            self._change('released', state='failed', error_summary=str(error))
            if req:
                internal(self.transaction_id)._set_canceled()
                req._invalidate()
                self.original_id._change('blocked', balance_verified=False)
            self._issue('refund_approval_invalid' if req else 'settlement_changed')

    def _apply_result(self, result, verification=False):
        if self.kind not in REVERSALS:
            return super()._apply_result(result, verification)
        parent = self.original_id
        parent.invoice_id._gt_fence()
        parent.lock_for_update()
        self.lock_for_update()
        req = self.request_id
        if self.state != 'processing' and not (verification and (
                self.state == 'unknown' or self.processor_status == 'refund_pending'
                or self.processor_status == 'refunded' and not self.batch_id)):
            return
        tx = internal(self.transaction_id)
        status, number = result.status, identifier(result.reference)
        if req:
            if (not number or number == self.original_reference
                    or self.processor_reference and number != self.processor_reference
                    or self.env['payment.transaction'].sudo().search_count([
                        ('provider_id', '=', self.provider_id.id), ('provider_reference', '=', number),
                        ('id', '!=', tx.id)])):
                status, number = 'unknown', ''
            if (self.processor_status in ACCEPTED and status not in ACCEPTED
                    or self.processor_status == 'refunded' and status != 'refunded'):
                self._issue('external_refund_discrepancy')
                return
            if number and not tx.provider_reference:
                tx.write(dict(provider_reference=number))
        elif number != self.original_reference:
            status = 'unknown'
        vals = dict(responded_at=self.responded_at or now(), verified_at=now() if verification else False,
                    processor_reference=number or self.processor_reference, error_code=result.reason,
                    recovery_required=False, error_summary=False)
        if status == 'declined' and not verification:
            self._change('declined', state='declined', processor_status=status, **vals)
            if req:
                tx._set_canceled()
                req._change('released', state='cancelled')
            return
        if req and status in ACCEPTED:
            if self.recovery_required and self.accounting_status == 'pending':
                vals.update(recovery_required=True)
            if self.processor_status not in ACCEPTED:
                if not verification:
                    parent._change('confirmed', confirmed_refunds=parent.currency_id.round(
                        parent.confirmed_refunds + self.amount))
                tx._set_done()
                require(tx.state == 'done', 'Refund transaction conflict.')
                vals.update(accounting_status='pending')
            if self.accounting_status == 'exception':
                vals.update(recovery_required=True, error_summary=self.error_summary)
            self._change('confirmed', state='succeeded', processor_status=status, **vals)
            req._change('confirmed', state=(
                ('completed' if status == 'refunded' else 'pending_settlement')
                if self.accounting_status == 'completed' else
                'exception' if self.accounting_status == 'exception' else 'processing'))
        elif not req and status == 'voided':
            if parent.kind == 'authorize':
                tx._set_canceled()
                require(tx.state == 'cancel', 'Authorization cancellation failed.')
            else:
                vals.update(accounting_status='pending')
            parent._change('released', processor_status=status, balance_verified=False)
            self._change('confirmed', state='succeeded', processor_status=status, **vals)
        else:
            status = 'held' if status == 'held' else 'unknown'
            vals.update(recovery_required=True, error_summary='Verify processor status. Do not resend.')
            self._change(status, state='unknown', processor_status=status, **vals)
            if req:
                req._change(status, state='exception')
            self._issue(self.kind + '_processor_unknown')
            return
        self._audit('synchronized')

    def _verify_reversal(self):
        require(self.state == 'unknown' or self.processor_status == 'refund_pending'
                or self.processor_status == 'refunded' and not self.batch_id,
                'No unresolved result.')
        op = clean(self).sudo()
        parent = op.original_id
        result = Result()
        try:
            if op.kind == 'void':
                result = parent._verified_origin(op, reporting=True).verify()
            else:
                credits, gateway = parent._evidence(op, recovery=True)
                matches = [(ref, row) for ref, row in credits.items() if row[2] == op.merchant_ref]
                if len(matches) == 1 and matches[0][1][0] == op.amount:
                    ref, row = matches[0]
                    result = Result(row[1], ref, 'verified')
        except UserError:
            parent._change('blocked', balance_verified=False)
        self._audit('verified')
        op._apply_result(result, verification=True)
        if result.status == 'refunded' and op.processor_status == 'refunded':
            op._bind_batch(gateway, gateway.credit_details[result.reference])
        return result.reason == 'verified' and result.status == op.processor_status

class RefundRequest(models.Model):
    _inherit = REQUEST
    _inputs = {'original_id', 'amount', 'reason', 'credit_note_id', 'evidence', 'mode'}

    mode = fields.Selection(choices('full remaining partial'))
    evidence = fields.Char(string='Evidence reference')
    treatment = fields.Selection(choices('commercial correction'))
    allocation = fields.Monetary()
    settled_amount = fields.Monetary()
    previous = fields.Monetary()
    available = fields.Monetary()
    approval_required = fields.Boolean()
    approval_hash = fields.Char()
    invalidation = fields.Char()
    rejection = fields.Char()
    settlement_date = fields.Datetime(related='original_id.settled_at', compute_sudo=False)
    commitments = fields.Monetary(related='original_id.reserved_refunds', compute_sudo=False)
    remaining = fields.Monetary(related='original_id.available_refund', compute_sudo=False)
    accepted = fields.Monetary(related='original_id.confirmed_refunds', compute_sudo=False)
    original_reference = fields.Char(related='original_id.processor_reference')
    environment = fields.Selection(related='original_id.environment')
    processor_status = fields.Selection(related='operation_id.processor_status')
    accounting_status = fields.Selection(related='operation_id.accounting_status')
    verified_at = fields.Datetime(related='original_id.verified_at')
    _allocation_index = models.Index('(credit_note_id, state)')
    _review_index = models.Index('(company_id, state)')

    def _allocation(self):
        note = self.credit_note_id
        if not note:
            require(self.reason == 'duplicate' and self.treatment == 'correction',
                    'Commercial returns require a posted credit note.')
            return
        access(note)
        note._gt_fence()
        require(note.move_type == 'out_refund' and note.state == 'posted'
                and note.reversed_entry_id == self.invoice_id and note.partner_id == self.partner_id
                and note.currency_id == self.currency_id and note.company_id == self.company_id
                and self.amount == self.allocation and note.sudo().line_ids.filtered(
                    lambda line: line.account_id.account_type == 'asset_receivable' and not line.reconciled),
                'Choose an open customer credit note reversing this invoice.')
        others = self.sudo().search([('credit_note_id', '=', note.id), ('id', '!=', self.id),
                                     ('state', 'in', ['approved', 'processing', 'exception'])])
        held = sum(others.filtered(lambda r: r.accounting_status != 'completed').mapped('allocation'))
        amount(self.currency_id, self.amount, note.amount_residual - held)

    def _prepare(self, vals):
        require(type(vals.get('original_id')) is int and vals['original_id'] > 0,
                'Choose the original captured payment.')
        op = self.env[OP].browse(vals['original_id'])
        maker(op)
        self.flush_model(['state'])
        access(op.invoice_id)
        require(not op.sudo().requests.filtered(lambda r: r.state in (
            'draft', 'submitted', 'approved', 'processing', 'exception')),
            'Complete or cancel the existing request first.')
        op.sudo()._evidence()
        require(op.balance_verified and not op.reserved_refunds, 'Verify settled balance first.')
        value = amount(op.currency_id, vals.get('amount') or 0, op.available_refund)
        mode = 'partial' if value < op.available_refund else 'remaining' if op.confirmed_refunds else 'full'
        require(vals.get('mode', mode) == mode and vals.get('reason'), 'Refund type or balance changed.')
        code = vals.get('evidence') or ''
        require(len(code) <= 64 and all(ch.isalnum() or ch in '-_.' for ch in code)
                and sum(ch.isdigit() for ch in code) <= 10, 'Use a short document code only.')
        p = op.provider_id.sudo()
        needed = (p.gt_policy == 'always' or p.gt_policy == 'threshold'
                  and op.currency_id.compare_amounts(op.confirmed_refunds + op.reserved_refunds + value,
                                                     p.gt_threshold) >= 0
                  or p.gt_policy == 'manager' and not self.env.user.has_group(PREFIX + 'manager'))
        return dict(vals, amount=value, mode=mode, company_id=op.company_id.id, partner_id=op.partner_id.id,
                    invoice_id=op.invoice_id.id, transaction_id=op.transaction_id.id,
                    currency_id=op.currency_id.id, requested_by=self.env.uid, approval_required=needed,
                    settled_amount=op.amount, previous=op.confirmed_refunds, available=op.available_refund,
                    treatment='commercial' if vals.get('credit_note_id') else 'correction',
                    allocation=value if vals.get('credit_note_id') else 0,
                    policy=p.gt_policy, threshold=p.gt_threshold)

    def _created(self):
        self._allocation()
        super()._created()

    def _hash(self):
        op = self.original_id
        return digest(self.id, self.name, self.company_id.id, self.partner_id.id, self.invoice_id.id,
                      self.currency_id.id, op.id, op.processor_reference, self.transaction_id.id,
                      op.scope, op.environment, self.amount, self.mode, self.treatment, self.reason,
                      self.credit_note_id.id, self.allocation, self.evidence, self.requested_by.id,
                      self.policy, self.threshold, self.approval_required, self.available, self.previous,
                      self.settled_amount, op.settled_at)

    def _validate_request(self, approved=False):
        op = self.original_id
        p = op.provider_id.sudo()
        self._allocation()
        require(op.balance_verified and self.settled_amount == op.amount and self.previous == op.confirmed_refunds
                and self.currency_id.is_zero(self.available - op.amount + self.previous)
                and self.policy == p.gt_policy and self.threshold == p.gt_threshold
                and self.transaction_id == op.transaction_id and self.invoice_id == op.invoice_id
                and self.partner_id == op.partner_id and self.currency_id == op.currency_id
                and self.company_id == op.company_id, 'Payment, policy or availability changed.')
        amount(self.currency_id, self.amount, self.available)
        if approved:
            require(self.approval_hash == self._hash() and self.approved_at
                    and (not self.approval_required or self.approved_by and self.approved_by != self.requested_by
                         and self.approved_by.active and self.with_user(self.approved_by).env.user.has_group(PREFIX+'manager'))
                    and (self.policy != 'manager' or self.approval_required
                         or self.with_user(self.requested_by).env.user.has_group(PREFIX+'manager')),
                    'Approval no longer valid.')

    def _invalidate(self):
        self._change('invalidated', state='cancelled', invalidation='Payment eligibility, supporting evidence or approval terms could not be revalidated. Verify the original payment before replacing this request.')
        self.original_id._issue('refund_approval_invalid')

    def _review(self, state):
        maker(self)
        (self.invoice_id | self.credit_note_id)._gt_fence()
        self.lock_for_update()
        require(self.state == state and not self.operation_id, 'Refresh the refund request.')
        try:
            self.original_id.sudo()._evidence()
            self._validate_request(state == 'approved')
            return True
        except UserError:
            self.original_id._change('blocked', balance_verified=False)
            self._invalidate()
            return False

    def _approve(self, independent):
        self._change('approved' if independent else 'policy_approved', state='approved',
                     approved_by=self.env.uid if independent else False,
                     approved_at=now(), approval_hash=self._hash())
        self._audit('reserved')
        if self.credit_note_id:
            self._audit('allocated')

    def action_submit(self):
        require(self.requested_by == self.env.user, 'Only the maker may submit.')
        if self._review('draft'):
            self._change('approval_requested', state='submitted')
            if not self.approval_required:
                self._approve(False)

    def action_approve(self):
        access(self, 'manager')
        require(self.requested_by != self.env.user, 'A different manager must approve.')
        if self._review('submitted'):
            self._approve(True)

    def action_execute(self):
        access(self, 'manager')
        if self._review('approved'):
            return self.original_id._queue_reversal(self.reason, self)

    def action_reject(self, reason=None):
        self._guard('manager', ['submitted'])
        if reason is None:
            return dict(type='ir.actions.act_window', name=self.env._('Review reversal'), res_model='gt.authorize.refund.wizard',
                        view_mode='form', target='new', context=dict(default_mode='reject',
                        default_original_id=self.original_id.id, default_request_id=self.id))
        require(reason in ('insufficient_evidence', 'incorrect_amount', 'policy'), 'Choose a rejection reason.')
        self._change('rejected', state='rejected', rejection=reason)

    def action_cancel(self):
        maker(self)
        self.lock_for_update()
        require(self.state in ('draft', 'submitted', 'approved') and not self.operation_id
                and (self.requested_by == self.env.user or self.env.user.has_group(PREFIX+'manager')),
                'Only the requester or manager can cancel before execution.')
        self._change('cancelled', state='cancelled')
        self._audit('released')


class Wizard(models.TransientModel):
    _name = 'gt.authorize.refund.wizard'
    _description = 'Confirm reversal'

    original_id = fields.Many2one(OP, required=True)
    request_id = fields.Many2one(REQUEST)
    mode = fields.Selection(choices('void full remaining partial reject'), required=True)
    reason = fields.Selection(choices('duplicate cancellation billing_error returned_goods'))
    rejection = fields.Selection(choices('insufficient_evidence incorrect_amount policy'))
    evidence = fields.Char()
    credit_note_id = fields.Many2one('account.move')
    amount = fields.Monetary()
    confirmed = fields.Boolean()
    invoice_id = fields.Many2one(related='original_id.invoice_id', compute_sudo=False)
    partner_id = fields.Many2one(related='original_id.partner_id', compute_sudo=False)
    currency_id = fields.Many2one(related='original_id.currency_id', compute_sudo=False)
    processor_reference = fields.Char(related='original_id.processor_reference', compute_sudo=False)
    processor_status = fields.Selection(related='original_id.processor_status', compute_sudo=False)
    masked_card = fields.Char(related='original_id.masked_card', compute_sudo=False)
    environment = fields.Selection(related='original_id.environment', compute_sudo=False)
    scope = fields.Char(related='original_id.scope', compute_sudo=False)
    submitted_at = fields.Datetime(related='original_id.submitted_at', compute_sudo=False)
    settled_at = fields.Datetime(related='original_id.settled_at', compute_sudo=False)
    deadline = fields.Datetime(related='original_id.deadline', compute_sudo=False)
    original_amount = fields.Monetary(string='Original amount', related='original_id.amount', compute_sudo=False)
    confirmed_refunds = fields.Monetary(related='original_id.confirmed_refunds', compute_sudo=False)
    reserved_refunds = fields.Monetary(related='original_id.reserved_refunds', compute_sudo=False)
    available_refund = fields.Monetary(related='original_id.available_refund', compute_sudo=False)
    policy = fields.Selection(selection=lambda self: self.env['payment.provider']._fields['gt_policy']._description_selection(self.env),
                              compute='_policy_values',
                              compute_sudo=False)
    threshold = fields.Float(compute='_policy_values')

    @api.depends('original_id')
    def _policy_values(self):
        # Billing users may review these two settings without provider administration.
        for wizard in self:
            if wizard.original_id:
                access(wizard.original_id, 'operator')
            provider = wizard.original_id.provider_id.sudo()
            wizard.policy = provider.gt_policy
            wizard.threshold = provider.gt_threshold

    @api.constrains('original_id', 'request_id', 'credit_note_id')
    def _check_documents(self):
        for wizard in self:
            access(wizard.original_id, 'operator')
            for document in (wizard.request_id, wizard.credit_note_id):
                if document:
                    access(document)
                    require(document.company_id == wizard.original_id.company_id,
                            'Choose documents from the original company.')

    needs_approval = fields.Boolean(compute='_approval_preview', string='Independent approval required')

    @api.depends('amount', 'policy', 'threshold', 'confirmed_refunds', 'reserved_refunds')
    @api.depends_context('uid')
    def _approval_preview(self):
        for wizard in self:
            exposure = wizard.amount + wizard.confirmed_refunds + wizard.reserved_refunds
            wizard.needs_approval = (wizard.policy == 'always'
                or wizard.policy == 'threshold' and wizard.currency_id.compare_amounts(
                    exposure, wizard.threshold) >= 0
                or wizard.policy == 'manager' and not wizard.env.user.has_group(PREFIX + 'manager'))

    def action_confirm(self):
        self.ensure_one()
        require(self.exists(), 'Already submitted.')
        self.check_access('write')
        self.lock_for_update()
        op = self.original_id
        access(op, 'operator')
        require(self.confirmed, 'Acknowledge this action.')
        if self.mode == 'reject':
            require(self.request_id.original_id == op and self.rejection, 'Select a rejection reason.')
            self.request_id.action_reject(self.rejection)
            result = False
        elif self.mode == 'void':
            access(op, 'manager')
            op.sudo()._evidence()
            require(self.reason in ('duplicate', 'cancellation', 'billing_error')
                    and op.processor_status in ('authorized', 'captured_unsettled')
                    and self.amount == op.amount, 'Only full unsettled voids with a reason are supported.')
            result = op._queue_reversal(self.reason)
        else:
            req = self.env[REQUEST].create(dict(original_id=op.id, credit_note_id=self.credit_note_id.id,
                amount=self.amount, reason=self.reason, mode=self.mode, evidence=self.evidence))
            req.action_submit()
            result = dict(type='ir.actions.act_window', res_model=REQUEST, res_id=req.id, view_mode='form')
        self.unlink()
        return result



