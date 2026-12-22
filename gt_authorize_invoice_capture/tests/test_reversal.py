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
        req = self.request(op, 50, note)
        req.action_execute()
        child = req.operation_id.sudo()
        self.dispatch(child)
        self.assertEqual(child.accounting_status, 'completed')
        self.assertEqual(note.amount_residual, 50)
        self.assertEqual(self.invoice.amount_residual, 50)
        self.assertEqual(child.transaction_id.invoice_ids, note)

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
        self.line.payment_account_id = False
        self.dispatch(child)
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

