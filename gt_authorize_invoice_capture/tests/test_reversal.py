from datetime import timedelta
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import CaptureCase
from ..services.gateway import Gateway, Result


@tagged('post_install', '-at_install')
class TestReversal(CaptureCase):
    def request(self, op, value, note=None):
        req = self.refunds.with_user(self.operator).create(dict(original_id=op.id, amount=value,
            reason='returned_goods' if note else 'duplicate', credit_note_id=note.id if note else False))
        req.action_submit()
        req = req.with_user(self.manager)
        if req.state == 'submitted':
            req.action_approve()
        self.assertEqual(req.state, 'approved')
        self.assertEqual(op.reserved_refunds, value)
        return req

    def dispatch(self, op):
        op = op.sudo()
        self.assertTrue(op._claim())
        self.assertFalse(op._claim())
        gateway = op._prepare_dispatch()
        self.assertIsInstance(gateway, Gateway, op.error_summary)
        result = gateway.submit()
        op._apply_result(result)
        op._apply_result(result)
        op._account()
        op._account()

    def void(self, op, value=50):
        wizard = self.env['gt.authorize.refund.wizard'].with_user(self.manager).create(dict(
            original_id=op.id, mode='void', amount=value, confirmed=True, reason='duplicate'))
        return self.operations.browse(wizard.action_confirm()['res_id']).sudo()

    def test_authorization_void(self):
        op = self.settled('authorize')
        with self.assertRaises(ValidationError):
            self.void(op, 20)
        with self.assertRaises(ValidationError):
            self.request(op, 5)
        child = self.void(op)
        with self.assertRaises(ValidationError):
            op.with_user(self.manager).action_capture_authorized()
        self.dispatch(child)
        self.assertEqual(self.calls, [dict(transactionType='voidTransaction', refTransId='777')])
        self.assertFalse(op._reserved())
        self.assertFalse(op.transaction_id.payment_id)
        self.assertEqual(op.transaction_id.state, 'cancel')
        with self.assertRaises(ValidationError):
            self.void(op)

    def test_captured_void(self):
        op = self.settled()
        self.status = 'capturedPendingSettlement'
        child = self.void(op)
        self.dispatch(child)
        self.assertEqual(child.accounting_status, 'completed')
        self.assertEqual(op.transaction_id.state, 'cancel')
        self.assertEqual(self.invoice.amount_residual, 100)
        self.assertEqual(op.payment_id.move_id.state, 'cancel')

    def test_settlement_race(self):
        op = self.settled()
        self.status = 'capturedPendingSettlement'
        child = self.void(op)
        self.status = 'settledSuccessfully'
        child._claim()
        self.assertFalse(child._prepare_dispatch())
        self.assertFalse(self.calls)
        with self.assertRaises(ValidationError):
            self.void(op)

    def test_unknown_void(self):
        op = self.settled('authorize')
        self.lost = True
        child = self.void(op)
        self.dispatch(child)
        self.assertTrue(child._reserved())
        child.with_user(self.manager).action_verify_processor()
        self.assertEqual(child.processor_status, 'voided')
        self.assertEqual(len(self.calls), 1)

    def test_multiple(self):
        op = self.settled()
        self.active.action_revoke()
        for value, remaining in [(10, 40), (15, 25), (25, 0)]:
            req = self.request(op, value)
            self.assertEqual(req.mode, 'partial' if remaining else 'remaining')
            req.action_execute()
            child = req.operation_id.sudo()
            self.dispatch(child)
            self.assertEqual(child.processor_status, 'refund_pending')
            self.assertEqual(child.accounting_status, 'completed')
            self.assertEqual(child.transaction_id.amount, -value)
            self.assertEqual(child.payment_id.payment_type, 'outbound')
            self.assertFalse(child.payment_id.is_matched)
            self.assertEqual(op.available_refund, remaining)
            self.assertEqual(op.reserved_refunds, 0)
            self.credits[child.processor_reference]['transactionStatus'] = 'refundSettledSuccessfully'
            req.operation_id.action_verify_processor()
            self.assertEqual(req.state, 'completed')
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(op.amount, 50)
        self.assertEqual(op.payment_id.move_id.state, 'posted')
        with self.assertRaises(ValidationError):
            self.request(op, 1)

    def test_credit_note(self):
        op = self.settled()
        note = self.invoice._reverse_moves()
        if note.state == 'draft':
            note.action_post()
        open_note = note.amount_residual
        open_invoice = self.invoice.amount_residual
        self.assertGreaterEqual(open_note, 50)
        req = self.request(op, 50, note)
        req.action_execute()
        child = req.operation_id.sudo()
        self.dispatch(child)
        self.assertEqual(child.accounting_status, 'completed')
        self.assertEqual(note.amount_residual, open_note - 50)
        self.assertEqual(self.invoice.amount_residual, open_invoice)
        self.assertEqual(child.transaction_id.invoice_ids, note)
        lines = child.payment_id.move_id.line_ids
        self.assertEqual(sum(lines.mapped('debit')), 50)
        self.assertEqual(sum(lines.mapped('credit')), 50)
        self.assertEqual(lines.filtered(lambda l: l.account_id.account_type == 'asset_receivable').balance, 50)

    def test_refund_timeout(self):
        op = self.settled()
        req = self.request(op, 20)
        req.action_execute()
        self.lost = True
        child = req.operation_id
        self.dispatch(child)
        self.assertEqual(child.state, 'unknown')
        self.assertEqual(op.available_refund, 30)
        self.assertFalse(child.sudo()._claim())
        with self.assertRaises(ValidationError):
            req.action_execute()
        credits = self.credits
        self.credits = {}
        child.action_verify_processor()
        self.assertEqual(child.state, 'unknown')
        self.credits = credits
        child.action_verify_processor()
        self.assertEqual(child.processor_reference, '800')
        self.assertEqual(op.available_refund, 30)
        self.assertEqual(len(self.calls), 1)

    def test_account_retry(self):
        op = self.settled()
        req = self.request(op, 50)
        req.action_execute()
        child = req.operation_id
        self.assertTrue(child.sudo()._claim())
        result = child.sudo()._prepare_dispatch().submit()
        child.sudo()._apply_result(result)
        self.line.payment_account_id = False
        child.sudo()._account()
        self.assertEqual(child.accounting_status, 'exception')
        self.line.payment_account_id = self.inbound_payment_method_line.payment_account_id
        child.with_user(self.accountant).action_retry_accounting()
        self.assertEqual(child.accounting_status, 'completed')
        self.assertEqual(len(self.calls), 1)

    def test_policy(self):
        op = self.settled()
        self.provider.write(dict(gt_policy='threshold', gt_threshold=30))
        req = self.request(op, 20)
        self.assertFalse(req.approved_by)
        req.action_execute()
        self.dispatch(req.operation_id)
        req = self.request(op, 10)
        self.assertEqual(req.approved_by, self.manager)
        with self.assertRaises(AccessError):
            req.with_user(self.operator).action_execute()
        self.provider.gt_threshold = 25
        req.action_execute()
        self.assertEqual(req.state, 'cancelled')
        self.assertTrue(req.invalidation)

    def test_external(self):
        op = self.settled()
        self.credits['802'] = dict(transId='802', refTransId='777', responseCode=1,
            transactionType='refundTransaction', transactionStatus='refundPendingSettlement', settleAmount='5.25')
        op.with_user(self.manager).action_refresh_balance()
        self.assertEqual(op.available_refund, 44.75)
        req = self.request(op, 44.75)
        req.action_execute()
        self.credits['802']['settleAmount'] = '6.25'
        child = req.operation_id.sudo()
        child._claim()
        self.assertFalse(child._prepare_dispatch())
        self.assertTrue(req.invalidation)
        self.assertFalse(self.calls)

    def test_ineligible(self):
        op = self.settled()
        for self.status in ('voided', 'declined', 'expired', 'capturedPendingSettlement', 'underReview'):
            with self.assertRaises(ValidationError):
                self.request(op, 1)
        self.status = 'settledSuccessfully'
        self.stamp -= timedelta(days=181)
        with self.assertRaises(ValidationError):
            self.request(op, 1)
        self.assertFalse(self.calls)


    def test_maker_and_replay(self):
        op = self.settled()
        self.provider.gt_policy = 'manager'
        manager = op.with_user(self.manager)
        action = manager.action_reversal('full')
        wizard = manager.env[action['res_model']].with_context(action['context']).create(dict(
            confirmed=True, reason='duplicate', evidence='RMA-521'))
        req = self.refunds.browse(wizard.action_confirm()['res_id']).with_user(self.manager)
        self.assertEqual(req.state, 'approved')
        self.assertFalse(req.approved_by)
        self.assertFalse(wizard.exists())
        with self.assertRaises(ValidationError):
            wizard.action_confirm()
        with self.assertRaises(AccessError):
            req.with_context(gt_internal=True).write(dict(approved_by=self.manager.id))
        with self.assertRaises(AccessError):
            req.with_user(self.auditor).action_execute()
        with self.assertRaises(AccessError):
            req.with_user(self.other).action_execute()
        with self.assertRaises(AccessError):
            op.with_user(self.operator).action_reversal('void')
        with self.assertRaises(ValidationError):
            op.transaction_id._refund(10)
        self.assertFalse(self.calls)

    def test_incomplete_report(self):
        op = self.settled()
        original = Gateway._post

        def truncated(gateway, method, **kw):
            data = original(gateway, method, **kw)
            if method == 'getTransactionList':
                data['totalNumInResultSet'] += 1
            return data

        with patch.object(Gateway, '_post', truncated):
            for _ in range(2):
                op.with_user(self.manager).action_refresh_balance()
        self.assertFalse(op.balance_verified)
        self.assertEqual(len(op.exception_ids), 1)
        self.assertFalse(self.calls)

    def test_ambiguous(self):
        op = self.settled()
        req = self.request(op, 10)
        req.action_execute()
        self.lost = True
        self.dispatch(req.operation_id)
        self.credits['801'] = dict(self.credits['800'], transId='801')
        req.operation_id.action_verify_processor()
        self.assertEqual(req.operation_id.state, 'unknown')
        self.assertEqual(op.reserved_refunds, 10)
        self.assertEqual(len(self.calls), 1)

    def test_token_archived(self):
        op = self.settled()
        self.token.active = False
        with self.assertRaises(ValidationError):
            self.request(op, 1)
        self.assertFalse(self.calls)

    def test_note_limit(self):
        op = self.settled()
        note = self.invoice._reverse_moves()
        if note.state == 'draft':
            note.action_post()
        self._register_payment(note, amount=80)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.request(op, 25, note)

    def test_refund_decline(self):
        op = self.settled()
        req = self.request(op, 10)
        req.action_execute()
        child = req.operation_id.sudo()
        child._claim()
        child._apply_result(Result('declined', '910', 'declined'))
        self.assertEqual(op.reserved_refunds, 0)
        self.assertEqual(req.state, 'cancelled')
        self.assertFalse(child.payment_id)


    def test_gateway_contract(self):
        from ..services.gateway import normalize
        op = self.settled()
        req = self.request(op, 12.34)
        req.action_execute()
        child = req.operation_id.sudo()
        self.dispatch(child)
        self.assertEqual(self.calls, [dict(transactionType='refundTransaction', amount='12.34',
            profile=dict(customerProfileId='56789', paymentProfile=dict(paymentProfileId='12345')),
            refTransId='777', order=dict(invoiceNumber=child.merchant_ref))])
        for code, status in [('1', 'refund_pending'), ('2', 'declined'), ('3', 'unknown'), ('4', 'held')]:
            envelope = dict(messages=dict(resultCode='Ok'), refId='r', transactionResponse=dict(
                transId='800', responseCode=code, refTransID='777', messages=[{}]))
            self.assertEqual(normalize(envelope, 'r', 'refund', '777').status, status)
            self.assertEqual(normalize(envelope, 'r', 'refund', '999').status, 'unknown')
        envelope['transactionResponse'].update(responseCode='3', errors=[dict(errorCode='11')])
        self.assertEqual(normalize(envelope, 'r', 'refund', '777').reason, 'duplicate')
        child.transaction_id._record({'response': {'x_response_code': '1'}})
        child.transaction_id._post_process_with_lock()
        self.assertEqual(self.env['account.payment'].sudo().search_count([
            ('payment_transaction_id', '=', child.transaction_id.id)]), 1)

    def test_request_integrity(self):
        op = self.settled()
        vals = dict(original_id=op.id, amount=5, reason='duplicate')
        with self.assertRaises(ValidationError):
            self.refunds.create(dict(amount=5, reason='duplicate'))
        for field, value in [('approved_by', self.manager.id), ('state', 'approved'),
                             ('original_reference', '999'), ('transaction_id', op.transaction_id.id),
                             ('partner_id', self.partner_b.id), ('currency_id', self.env.ref('base.EUR').id),
                             ('company_id', self.b.id), ('approval_hash', 'forged')]:
            with self.assertRaises(AccessError):
                self.refunds.create(dict(vals, **{field: value}))
        with self.assertRaises(ValidationError):
            self.refunds.create(dict(vals, amount=1.001))
        with self.assertRaises(ValidationError):
            self.refunds.create(dict(vals, evidence='4111111111111111'))
        with self.assertRaises(AccessError):
            self.refunds.with_user(self.other).create(vals)
        with self.assertRaises(ValidationError):
            self.refunds.create(dict(vals, mode='full'))
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.refunds.create(dict(vals, reason='returned_goods'))
        req = self.request(op, 5)
        for field in ('amount', 'credit_note_id', 'evidence'):
            with self.assertRaises(AccessError):
                req.with_context(gt_internal=True).write({field: False})
        with self.assertRaises(AccessError):
            req.audit_ids.unlink()
        req.action_cancel()
        with self.assertRaises(ValidationError):
            req.action_execute()
        self.assertFalse(self.calls)

    def test_dispatch_binding(self):
        op = self.settled()
        req = self.request(op, 25)
        req.action_execute()
        child = req.operation_id.sudo()
        child._claim()
        self.provider.gt_enabled = False
        self.assertFalse(child._prepare_dispatch())
        self.assertEqual(child.state, 'failed')
        self.assertEqual(req.state, 'cancelled')
        self.assertTrue(req.invalidation)
        self.assertFalse(self.calls)

    def test_missing_or_conflicting_evidence(self):
        op = self.settled()
        original = Gateway._post
        for key, value in [('batch', {}), ('profile', {}), ('currencyCode', 'EUR'), ('transId', '888'),
                           ('transactionType', 'refundTransaction'), ('settleAmount', 55)]:
            def mismatch(gateway, method, **kw):
                data = original(gateway, method, **kw)
                if method == 'getTransactionDetails':
                    data['transaction'][key] = value
                return data
            with patch.object(Gateway, '_post', mismatch), self.assertRaises(ValidationError):
                self.request(op, 5)
        self.assertFalse(self.calls)

    def test_rejection(self):
        op = self.settled()
        req = self.refunds.create(dict(original_id=op.id, amount=10, reason='duplicate'))
        req.action_submit()
        manager = req.with_user(self.manager)
        with self.assertRaises(ValidationError):
            manager.action_reject('')
        manager.action_reject('insufficient_evidence')
        with self.assertRaises(ValidationError):
            manager.action_execute()
        self.assertEqual(op.reserved_refunds, 0)
        self.assertFalse(self.calls)

    def test_pagination(self):
        op = self.settled()
        original = Gateway._post
        pages = []

        def paged(gateway, method, **kw):
            data = original(gateway, method, **kw)
            if method == 'getTransactionList':
                page = kw['paging']['offset']
                pages.append(page)
                if page == 1:
                    data['transactions'] = [dict(transId=str(3000+i), transactionStatus='settledSuccessfully')
                                            for i in range(100)]
                data['totalNumInResultSet'] = 101
            return data

        with patch.object(Gateway, '_post', paged):
            op.with_user(self.operator).action_refresh_balance()
        self.assertEqual(pages, [1, 2])
        self.assertEqual(op.available_refund, 50)

