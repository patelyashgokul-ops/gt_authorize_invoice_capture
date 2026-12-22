import hashlib
import secrets
from datetime import timedelta
from uuid import uuid4

from odoo import api, fields, models, Command, SUPERUSER_ID
from odoo.exceptions import UserError

from .guards import internal
from .records import Protected, clean
from ..services.gateway import Gateway, Result, identifier
from ..services.validation import access, require, validate_charge

now = fields.Datetime.now
CAPTURED = ('captured_unsettled', 'settled')


class Execution(models.Model):
    _inherit = 'gt.authorize.operation'

    merchant_ref = fields.Char(copy=False)
    fingerprint = fields.Char(copy=False)
    submission = fields.Char(copy=False)
    attempt = fields.Char(copy=False)
    authorized_at = fields.Datetime()
    expires_at = fields.Datetime()
    capture_link = fields.Boolean(compute='_compute_capture_link')
    masked_card = fields.Char(compute='_compute_capture_link')

    @api.depends('child_ids.state', 'token_id.payment_details')
    def _compute_capture_link(self):
        for op in self:
            op.capture_link = bool(op._capture_child())
            suffix = (op.token_id.sudo().payment_details or '')[-4:]
            op.masked_card = 'Card **** ' + (suffix if suffix.isdigit() else '')

    exception_ids = fields.One2many('gt.authorize.exception', 'operation_id')
    _merchant = models.Constraint('UNIQUE(merchant_ref)', 'Payment reference collision.')
    _attempt = models.Constraint('UNIQUE(attempt)', 'Attempt already claimed.')
    _submission = models.Constraint('UNIQUE(submission)', 'Already submitted.')
    _one_capture = models.UniqueIndex(
        "(original_id) WHERE kind='capture' AND state NOT IN ('failed','cancelled')",
        'Capture already requested.')
    _queue = models.Index('(state, submitted_at)')

    def _capture_child(self):
        return self.sudo().child_ids.filtered(lambda o: o.kind == 'capture'
                                              and o.state not in ('failed', 'cancelled'))

    def _reserved(self):
        return (self.state in ('draft', 'awaiting_approval', 'ready', 'processing', 'unknown')
                or self.accounting_status in ('pending', 'exception')
                or self.processor_status == 'authorized' and not self._capture_child() and not self._active_void())

    def _digest(self):
        values = (self.uuid, self.kind, self.invoice_id.id, self.partner_id.id, self.company_id.id,
                  self.currency_id.id, f'{self.amount:.2f}', self.scope, self.environment,
                  self.provider_id.id, self.consent_id.id, self.consent_id.approved_at,
                  self.token_id.id, self.requested_by.id, self.original_id.id, self.original_reference)
        return hashlib.sha256(repr(values).encode()).hexdigest()

    def _journal(self):
        journal = self.provider_id.sudo().journal_id
        lines = journal.inbound_payment_method_line_ids.filtered(
            lambda line: line.payment_provider_id == self.provider_id)
        require(journal.active and journal.type == 'bank' and journal.company_id == self.company_id
                and (not journal.currency_id or journal.currency_id == self.currency_id)
                and len(lines) == 1 and lines.payment_account_id
                and lines.payment_account_id != journal.default_account_id,
                'Configure the USD bank journal and a separate outstanding receipts account.')

    def _validate(self):
        actor = clean(self.with_user(self.requested_by))
        require(actor.env.user.active, 'Inactive operator.')
        access(actor, 'operator')
        validate_charge(actor.invoice_id, actor.consent_id, actor.amount, actor)
        actor._journal()
        provider = actor.provider_id.sudo()
        require(not provider.with_context(active_test=False).search_count([
            ('id', '!=', provider.id), ('code', '=', 'authorize'), ('is_live', '=', False),
            ('authorize_login', '=ilike', provider.authorize_login)]),
            'Resolve duplicate sandbox merchant configurations.')
        if actor.original_id:
            access(actor, 'manager')
        require(actor.environment == 'sandbox' and actor.scope == actor.token_id.gt_scope
                and identifier(actor.token_id.authorize_profile) and identifier(actor.token_id.provider_ref)
                and actor.consent_id.authorization_scope == 'staff_invoice_payments'
                and actor.consent_id.approved_by and actor._digest() == actor.fingerprint,
                'Check sandbox token identifiers and consent revision.')
        require(actor.invoice_id.partner_id == actor.partner_id and actor.consent_id.token_id == actor.token_id
                and actor.consent_id.provider_id == actor.provider_id, 'Payment ownership mismatch.')
        if self.original_id:
            parent = self.original_id
            require(parent.processor_status == 'authorized' and parent.expires_at > now()
                    and parent.amount == self.amount and parent.consent_id == self.consent_id
                    and parent.transaction_id.state == 'authorized', 'Authorization unavailable.')
        self._check_owner()
        tx = self.transaction_id
        if tx:
            require(tx.amount == self.amount and tx.invoice_ids == self.invoice_id and not tx.payment_id
                    and tx.state == ('authorized' if self.original_id else 'draft'),
                    'Native transaction is no longer eligible.')

    def _queue_payment(self, submission):
        self.env.cr.execute('UPDATE payment_provider SET write_date=write_date WHERE id=%s',
                            [self.provider_id.id])
        self._change('reserved', state='ready', submission=submission, fingerprint=self._digest(),
                     merchant_ref=secrets.token_hex(10))
        self._validate()
        self._audit('validated')
        if not self.original_id:
            tx = internal(clean(self.env['payment.transaction'])).create(dict(
                provider_id=self.provider_id.id, partner_id=self.partner_id.id,
                currency_id=self.currency_id.id, token_id=self.token_id.id, amount=self.amount,
                payment_method_id=self.token_id.payment_method_id.id, operation='offline',
                invoice_ids=[Command.set(self.invoice_id.ids)], reference=self.merchant_ref))
            self._change('synchronized', transaction_id=tx.id)
        return self._open_operation()

    def _open_operation(self):
        return dict(type='ir.actions.act_window', res_model=self._name, res_id=self.id, view_mode='form')

    def action_capture_authorized(self):
        access(self, 'manager')
        access(self.invoice_id, 'operator')
        self.invoice_id._gt_fence()
        self._guard('manager', ['succeeded'])
        require(self.kind == 'authorize' and self.processor_status == 'authorized',
                'Only open authorizations can be captured.')
        require(not self.sudo()._active_void(), 'Void already requested.')
        if self._capture_child():
            self._audit('duplicate')
            return self._capture_child()._open_operation()
        try:
            with self.env.cr.savepoint():
                data = {k: self[k].id for k in ('invoice_id', 'partner_id', 'token_id', 'currency_id',
                        'provider_id', 'company_id', 'transaction_id', 'consent_id')}
                op = super(Protected, clean(self).sudo()).create(dict(data,
                    kind='capture', name='CAP-' + uuid4().hex, uuid=str(uuid4()),
                    scope=self.scope, environment=self.environment, original_id=self.id,
                    original_reference=self.processor_reference, processor_reference=self.processor_reference,
                    amount=self.amount, residual=self.invoice_id.amount_residual, requested_by=self.env.uid))
                op._audit('created')
                return op.sudo(False)._queue_payment(uuid4().hex)
        except UserError:
            self._issue('authorization_expired' if self.expires_at <= now() else
                        'consent_invalid' if self.consent_id.state != 'active' else 'amount_mismatch')
            return self._open_operation()

    def _issue(self, category):
        op = self.with_user(SUPERUSER_ID)
        op.env['gt.authorize.exception']._open(op, category)
        self._audit('blocked')

    def _claim(self):
        self.invoice_id._gt_fence()
        self.lock_for_update()
        if self.state != 'ready' or self.attempt:
            return
        require(self.submission and self.fingerprint and self.merchant_ref and self.transaction_id,
                'Missing dispatch identity.')
        self._change('claimed', state='processing', attempt=uuid4().hex, submitted_at=now())
        return self.attempt

    def _prepare_dispatch(self):
        if self.original_id:
            try:
                evidence = Gateway(self).verify()
            except UserError:
                return Result(reason='scope_unavailable')
            if evidence.status != 'authorized':
                return evidence if evidence.status in CAPTURED + ('voided', 'expired') else Result()
        try:
            self._validate()
            gateway = Gateway(self)
        except UserError:
            self._change('blocked', state='failed', error_summary='Preflight rejected. Check consent, journal and balance.')
            self._issue('authorization_expired' if self.original_id and self.original_id.expires_at <= now()
                        else 'consent_invalid' if self.consent_id.state != 'active' else 'amount_mismatch')
            if not self.original_id:
                internal(self.transaction_id)._set_canceled()
                self._audit('released')
            return
        self._audit('capture_request' if self.kind == 'capture' else 'authorization_request')
        return gateway

    def _apply_result(self, result, verification=False):
        self.invoice_id._gt_fence()
        self.lock_for_update()
        if not verification and self.state != 'processing':
            return
        status = result.status
        tx = internal(self.transaction_id)
        number = result.reference or self.processor_reference
        if (self.processor_reference and number != self.processor_reference
                or number and self.env['payment.transaction'].sudo().search_count([
                    ('provider_id', '=', self.provider_id.id), ('provider_reference', '=', number),
                    ('id', '!=', tx.id)])):
            status, number = 'unknown', self.processor_reference
        if self.processor_status in CAPTURED and status not in CAPTURED:
            self._issue('settlement_mismatch')
            return
        if status == 'authorized' and self.kind != 'authorize':
            status = 'unknown'
        if self.original_id and status in ('authorized', 'declined'):
            status = 'unknown'
        if self.processor_status == 'authorized' and status == 'declined':
            status = 'unknown'
        values = dict(processor_reference=number or False, processor_status=status,
                      error_code=result.reason, responded_at=self.responded_at or now(),
                      verified_at=now() if verification else self.verified_at,
                      recovery_required=False, error_summary=False)
        if number and not tx.provider_reference:
            tx.write({'provider_reference': number})
        if status in ('unknown', 'held'):
            values.update(state='unknown', recovery_required=True,
                          error_summary='Do not submit another payment. Verify the processor outcome.')
            self._change(status, **values)
            self._issue('duplicate_reference_conflict' if result.reason == 'duplicate'
                        else 'unknown_processor_outcome')
            return
        if status in ('voided', 'expired', 'declined'):
            tx._set_canceled()
            if self.original_id:
                self.original_id._change('released', processor_status=status)
            self._change('declined' if status == 'declined' else 'released',
                         state='declined' if status == 'declined' else 'cancelled', **values)
            self._audit('released')
            return
        if status == 'authorized':
            if tx.state != 'authorized':
                tx._set_authorized()
            values.update(authorized_at=self.submitted_at, expires_at=self.submitted_at + timedelta(days=30))
        else:
            require(status in CAPTURED and number, 'Invalid capture.')
            if tx.state != 'done':
                tx._set_done()
            values.update(accounting_status='pending' if not self.payment_id else 'completed')
        require(tx.state == ('authorized' if status == 'authorized' else 'done'),
                'Native state conflict.')
        if status in CAPTURED and self.original_id:
            self.original_id._change('synchronized', processor_status='captured_by_child')
        self._change('confirmed', state='succeeded', **values)
        self._audit('synchronized')

    def _account(self):
        inv = self.invoice_id
        inv._gt_fence()
        self.lock_for_update()
        if self.accounting_status not in ('pending', 'exception'):
            return
        try:
            with self.env.cr.savepoint():
                self._journal()
                self._check_owner()
                tx = internal(self.transaction_id)
                before = inv.amount_residual
                require(tx.state == 'done' and tx.invoice_ids == inv and inv.state == 'posted'
                        and inv.partner_id == self.partner_id and before >= self.amount
                        and not tx.payment_id and not tx.is_post_processed
                        and not self.env['account.payment'].sudo().search_count([
                            ('payment_transaction_id', '=', tx.id)]), 'Check accounting links.')
                tx._post_process_with_lock()
                payment = tx.payment_id
                require(payment and payment.payment_transaction_id == tx and payment.move_id.state == 'posted'
                        and self.currency_id.is_zero(before - self.amount - inv.amount_residual),
                        'Reconciliation incomplete.')
                self._change('accounting', payment_id=payment.id, accounting_status='completed',
                             recovery_required=False, error_summary=False)
                self._audit('released')
        except Exception:
            self._change('accounting_failure', accounting_status='exception', recovery_required=True,
                         error_summary='Check journal and reconciliation. Retry accounting only.')
            self._issue('accounting_failure')

    def action_retry_accounting(self):
        access(self, 'manager')
        access(self.invoice_id)
        clean(self).sudo()._account()

    def action_verify_processor(self):
        access(self, 'manager')
        access(self.invoice_id)
        require(self.state in ('unknown', 'succeeded') and not self._capture_child() and not self.sudo()._active_void()
                and self.processor_status not in ('settled', 'voided', 'expired'), 'Check the latest operation.')
        result = Gateway(clean(self).sudo()).verify()
        self._audit('verified')
        clean(self).sudo()._apply_result(result, verification=True)

    @api.model
    def _cron_dispatch(self):
        registry = self.env.registry

        def operation(cr, key):
            op = api.Environment(cr, SUPERUSER_ID, {})[self._name].browse(key)
            return op.with_company(op.company_id)

        cutoff = now() - timedelta(minutes=5)
        candidates = self.search(['|', '|', ('state', '=', 'ready'), ('accounting_status', '=', 'pending'),
                                  '&', ('state', '=', 'processing'), ('submitted_at', '<', cutoff)],
                                 order='id', limit=5)
        for key in candidates.ids:
            with registry.cursor() as cr:
                op = operation(cr, key)
                if op.state == 'processing' and op.submitted_at < cutoff:
                    op._audit('stale')
                    op._apply_result(Result(reason='stale'))
                    continue
                if op.accounting_status == 'pending':
                    op._account()
                    continue
                attempt = op._claim()
            if not attempt:
                continue
            with registry.cursor() as cr:
                op = operation(cr, key)
                if op.attempt != attempt or op.state != 'processing':
                    continue
                task = op._prepare_dispatch()
            if not task:
                continue
            result = task.submit() if isinstance(task, Gateway) else task
            with registry.cursor() as cr:
                op = operation(cr, key)
                if op.attempt == attempt:
                    op._apply_result(result)
            with registry.cursor() as cr:
                operation(cr, key)._account()
