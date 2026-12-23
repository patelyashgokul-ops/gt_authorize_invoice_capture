from odoo import fields, models
from odoo.exceptions import ValidationError

from .guards import internal
from .records import clean
from ..services.validation import access, require


class PeriodLocked(ValidationError):
    pass


class Accounting(models.Model):
    _inherit = 'gt.authorize.operation'

    refund_note_id = fields.Many2one(related='request_id.credit_note_id', compute_sudo=False)
    receivable_matched = fields.Boolean(related='payment_id.is_reconciled', compute_sudo=False)
    accounting_date = fields.Date(related='payment_id.date', compute_sudo=False)
    journal_entry_id = fields.Many2one(related='payment_id.move_id', compute_sudo=False)
    bank_line_ids = fields.Many2many(related='payment_id.reconciled_statement_line_ids', compute_sudo=False)

    def _journal(self):
        op = self.sudo().with_company(self.company_id)
        provider = op.provider_id
        journal = provider.journal_id
        require(op.company_id.currency_id == op.currency_id == op.env.ref('base.USD')
                and op.company_id == provider.company_id == journal.company_id
                and provider.gt_scope == op.scope and op.environment == 'sandbox' and not provider.is_live
                and journal.active and journal.type == 'bank'
                and (not journal.currency_id or journal.currency_id == op.currency_id),
                'Select the sandbox merchant and a USD bank journal in the USD company.')
        incoming = journal.inbound_payment_method_line_ids.filtered(lambda l: l.payment_provider_id == provider)
        outgoing = journal.outbound_payment_method_line_ids.filtered(lambda l: l.code == 'manual')
        for method, direction in [(incoming, 'receipts'), (outgoing, 'payments')]:
            account = method.payment_account_id
            require(len(method) == 1 and account and account.active and account.reconcile
                    and account.account_type in ('asset_current', 'liability_current')
                    and op.company_id in account.company_ids and account != journal.default_account_id
                    and (not account.currency_id or account.currency_id == op.currency_id),
                    'Configure one eligible method with a separate outstanding account for ' + direction + '.')
        receivable = op.partner_id.commercial_partner_id.property_account_receivable_id
        require(receivable.active and receivable.reconcile and receivable.account_type == 'asset_receivable'
                and op.invoice_id.line_ids.filtered(lambda l: l.display_type == 'payment_term').account_id == receivable,
                'Review customer and invoice receivable accounts.')
        for model in ('account.payment', 'account.move', 'account.partial.reconcile'):
            self.env[model].check_access('create')
        day = fields.Date.context_today(self)
        lock = op.company_id._get_user_fiscal_lock_date(journal, ignore_exceptions=True)
        if day <= lock or (op.submitted_at and op.submitted_at.date() <= lock):
            raise PeriodLocked('Accounting period locked. Review the original date and company locks.')
        return outgoing if self.kind == 'refund' else incoming

    def action_retry_accounting(self):
        access(self, 'accountant')
        access(self.invoice_id)
        if self.request_id.credit_note_id:
            access(self.request_id.credit_note_id)
        self.env['account.payment'].check_access('create')
        self.env['account.move'].check_access('write')
        self.env['account.partial.reconcile'].check_access('create')
        require(not self.external_hold and (self.processor_status != 'voided' or self.kind == 'void')
                and self.state == 'succeeded' and self.accounting_status in ('pending', 'exception', 'completed'),
                'A confirmed payment, refund or captured void is required.')
        clean(self).sudo().with_company(self.company_id)._account(recheck=True)

    def _payment(self, tx, method, document):
        refund = self.kind == 'refund'
        require(tx.state == 'done' and tx.invoice_ids == document
                and tx.amount == (-self.amount if refund else self.amount)
                and self.processor_status in (('refund_pending', 'refunded') if refund
                                              else ('captured_unsettled', 'settled')),
                'Verify processor and native ownership.')
        if document:
            require(document.state == 'posted' and document.partner_id == self.partner_id
                    and document.company_id == self.company_id and document.currency_id == self.currency_id,
                    'Review the posted document.')
        if refund:
            req = self.request_id
            require(req.operation_id == self and req.amount == self.amount and req.original_id == self.original_id
                    and self.original_id.payment_id.journal_id == method.journal_id
                    and (not document or document.reversed_entry_id == self.invoice_id
                         and document.move_type == 'out_refund' and req.allocation == self.amount),
                    'Review refund allocation.')
        payments = self.env['account.payment'].sudo().search([('payment_transaction_id', '=', tx.id)])
        require(len(payments) <= 1 and (not tx.payment_id or tx.payment_id == payments)
                and (not self.payment_id or self.payment_id == payments), 'Conflicting native payments.')
        before = document.amount_residual
        if not payments:
            require(not tx.is_post_processed and (not document or before >= self.amount),
                    'Check existing posting and available residual.')
            if refund:
                self.request_id._allocation()
            tx._post_process_with_lock()
            payments = tx.payment_id
        pay = payments
        require(pay and pay.payment_transaction_id == tx and pay.move_id.state == 'posted'
                and pay.company_id == self.company_id and pay.currency_id == self.currency_id
                and pay.journal_id == method.journal_id and pay.amount == self.amount
                and pay.partner_id == self.partner_id.commercial_partner_id
                and pay.payment_type == ('outbound' if refund else 'inbound')
                and pay.outstanding_account_id == method.payment_account_id, 'Payment mismatch.')
        lines = pay.move_id.line_ids
        ar = lines.filtered(lambda l: l.account_id.account_type == 'asset_receivable')
        cash = lines.filtered(lambda l: l.account_id == method.payment_account_id)
        require(len(ar) == len(cash) == 1 and ar.balance == -tx.amount and cash.balance == tx.amount
                and ar.account_id == pay.destination_account_id, 'Check posted journal items.')
        if document:
            terms = document.line_ids.filtered(lambda l: l.account_id == ar.account_id)
            require(terms, 'Review the document receivable.')
            if not ar.reconciled:
                require(abs(ar.amount_residual) == self.amount and before >= self.amount,
                        'Conflicting reconciliation.')
                if refund:
                    self.request_id._allocation()
                (ar | terms.filtered(lambda l: not l.reconciled)).reconcile()
            linked = ar.matched_debit_ids.debit_move_id | ar.matched_credit_ids.credit_move_id
            require(ar.reconciled and linked and not (linked - terms)
                    and (before == document.amount_residual or self.currency_id.is_zero(
                        before - document.amount_residual - self.amount)), 'Reconciliation mismatch.')
        if not tx.payment_id:
            tx.payment_id = pay
        if not tx.is_post_processed:
            tx._post_process_with_lock()
        require(tx.payment_id == pay and tx.is_post_processed, 'Native processing incomplete.')
        return pay

    def _correct_void(self, tx):
        parent = self.original_id
        pay = parent.payment_id
        require(parent.processor_status == self.processor_status == 'voided'
                and parent.transaction_id == tx and parent.amount == self.amount
                and pay == tx.payment_id and tx.amount == self.amount, 'Void ownership mismatch.')
        if not pay:
            require(not self.env['account.payment'].sudo().search_count([('payment_transaction_id', '=', tx.id)]),
                    'Review unlinked payment.')
            parent._change('released', accounting_status='not_required', recovery_required=False, error_summary=False)
            parent._resolve_verified({'accounting_failure', 'accounting_configuration_invalid',
                                      'accounting_period_locked', 'accounting_payment_missing'})
        elif tx.state == 'cancel' and pay.move_id.state == 'cancel':
            return pay
        else:
            before = self.invoice_id.amount_residual
            require(pay.move_id.state == 'posted' and pay.payment_transaction_id == tx
                    and pay.payment_type == 'inbound' and pay.amount == self.amount
                    and not pay.is_matched and pay.reconciled_invoice_ids == self.invoice_id,
                    'Review original receipt before cancellation.')
            pay.move_id._check_fiscal_lock_dates()
            pay.action_cancel()
            require(pay.move_id.state == 'cancel' and self.currency_id.is_zero(
                before + self.amount - self.invoice_id.amount_residual), 'Review cancellation.')
        tx._set_canceled(extra_allowed_states=('done',))
        require(tx.state == 'cancel', 'Native cancellation failed.')
        return pay

    def _account(self, recheck=False):
        req = self.request_id
        (self.invoice_id | req.credit_note_id)._gt_fence()
        (self.original_id | self).sorted('id').lock_for_update()
        if self.external_hold or self._active_void() or self.processor_status == 'voided' and self.kind != 'void':
            return
        if self.state != 'succeeded' or (not recheck and self.accounting_status not in ('pending', 'exception')):
            return
        category = 'accounting_configuration_invalid'
        try:
            with self.env.cr.savepoint():
                method = self._journal()
                category = (self.kind + '_' if self.kind in ('refund', 'void') else '') + 'accounting_failure'
                require(self.processor_reference and self.attempt and self.submitted_at, 'Missing evidence.')
                if not self.transaction_id:
                    candidates = self.env['payment.transaction'].search([
                        ('provider_id', '=', self.provider_id.id), ('provider_reference', '=', self.processor_reference)])
                    require(len(candidates) == 1 and (candidates == self.original_id.transaction_id
                            if self.kind in ('capture', 'void') else candidates.reference == self.merchant_ref
                            or self.kind == 'refund' and candidates.source_transaction_id == self.original_id.transaction_id),
                            'No unique native transaction.')
                    self._change('synchronized', transaction_id=candidates.id)
                self._check_owner()
                tx = internal(self.transaction_id)
                tx.lock_for_update()
                if self.kind == 'void':
                    pay = self._correct_void(tx)
                else:
                    pay = self._payment(tx, method, req.credit_note_id if req else self.invoice_id)
                if req:
                    req._change('accounting', state='completed' if self.processor_status == 'refunded'
                                else 'pending_settlement')
                self._change('accounting', payment_id=pay.id, accounting_status='completed',
                             recovery_required=False, error_summary=False)
                self._resolve_verified({'accounting_configuration_invalid', 'accounting_period_locked', 'accounting_payment_missing', category})
                self._audit('released')
        except Exception as error:
            if isinstance(error, PeriodLocked):
                category = 'accounting_period_locked'
            self._change('accounting_failure', accounting_status='exception', recovery_required=True,
                         error_summary='Review journal, posting date and reconciliation. Recover accounting only.')
            if req:
                req._change('accounting_failure', state='exception')
            self._issue(category)

