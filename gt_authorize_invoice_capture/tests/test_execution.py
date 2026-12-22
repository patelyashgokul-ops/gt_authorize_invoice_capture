from datetime import timedelta
from unittest.mock import patch

from odoo import fields, Command
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import CaptureCase
from ..services.gateway import Gateway, Result, normalize


@tagged('post_install', '-at_install')
class TestExecution(CaptureCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider.journal_id = cls.company_data['default_journal_bank']
        cls.line = cls.provider.journal_id.inbound_payment_method_line_ids.filtered(
            lambda line: line.payment_provider_id == cls.provider)
        cls.line.payment_account_id = cls.inbound_payment_method_line.payment_account_id

    def wizard(self, kind='authorize_capture', amount=40):
        return self.env['gt.authorize.invoice.payment.wizard'].with_user(self.operator).create(dict(
            invoice_id=self.invoice.id, consent_id=self.active.id, amount=amount, kind=kind, confirmed=True))

    def queue(self, kind='authorize_capture', amount=40):
        w = self.wizard(kind, amount)
        action = w.action_submit()
        self.assertEqual(action['res_id'], w.action_submit()['res_id'])
        return self.operations.browse(action['res_id']).sudo()

    def process(self, op, number='777', code='1', report='authorizedPendingCapture'):
        self.assertTrue(op._claim())
        self.assertFalse(op._claim())
        def reply(method, **kw):
            if method == 'getTransactionDetails':
                return self.details(op, report)
            self.assertEqual(method, 'createTransaction')
            request = kw['transactionRequest']
            if op.original_id:
                self.assertEqual(request['refTransId'], number)
                self.assertEqual(request['amount'], '40.00')
            else:
                self.assertEqual(request['order']['invoiceNumber'], op.merchant_ref)
            return dict(messages=dict(resultCode='Ok'), refId=op.merchant_ref,
                        transactionResponse=dict(transId=number, responseCode=code, messages=[{}]))
        with patch.object(Gateway, '_post', side_effect=reply) as send:
            task = op._prepare_dispatch()
            if task:
                res = task.submit() if isinstance(task, Gateway) else task
                op._apply_result(res)
                op._apply_result(res)
            op._account()
            return send.call_count

    def details(self, op, status, number='777'):
        return dict(messages=dict(resultCode='Ok'), transaction=dict(
            transId=number, transactionStatus=status, authAmount=op.amount, settleAmount=op.amount,
            transactionType='authOnlyTransaction' if op.kind != 'authorize_capture' else 'authCaptureTransaction',
            profile=dict(customerProfileId='56789', customerPaymentProfileId='12345'),
            order=dict(invoiceNumber=(op.original_id or op).merchant_ref)))

    def test_partial(self):
        self.assertEqual(self.invoice.with_user(self.operator).action_gt_payment()['context']['default_amount'], 100)
        op = self.queue()
        self.process(op)
        self.assertEqual(op.processor_status, 'captured_unsettled')
        self.assertEqual(op.accounting_status, 'completed')
        self.assertEqual(self.invoice.amount_residual, 60)
        self.assertEqual(self.invoice.with_user(self.operator).gt_available, 60)
        self.assertEqual(op.payment_id.payment_transaction_id, op.transaction_id)
        self.assertFalse(op.payment_id.is_matched)
        op._account()
        op.transaction_id._post_process_with_lock()
        self.assertEqual(self.env['account.payment'].search_count([('payment_transaction_id','=',op.transaction_id.id)]), 1)
        with self.assertRaises(ValidationError):
            self.queue(amount=61)
        second = self.queue(amount=35)
        self.process(second, '778')
        self.assertEqual(self.invoice.amount_residual, 25)

    def test_authorize_capture(self):
        op = self.queue('authorize')
        self.process(op)
        self.assertEqual(op.transaction_id.state, 'authorized')
        self.assertFalse(op.payment_id)
        self.assertEqual(self.invoice.amount_residual, 100)
        self.assertEqual(self.invoice.with_user(self.operator).gt_available, 60)
        mgr = op.with_user(self.manager)
        child = self.operations.sudo().browse(mgr.action_capture_authorized()['res_id'])
        self.assertEqual(child.id, mgr.action_capture_authorized()['res_id'])
        self.assertEqual(self.invoice.with_user(self.operator).gt_reserved, 40)
        self.assertEqual(self.process(child), 2)
        self.assertEqual(child.transaction_id, op.transaction_id)
        self.assertEqual(child.transaction_id.state, 'done')
        self.assertEqual(self.invoice.amount_residual, 60)
        self.assertEqual(self.invoice.with_user(self.operator).gt_available, 60)

    def test_timeout(self):
        op = self.queue()
        op._claim()
        with patch.object(Gateway, '_post', side_effect=TimeoutError):
            op._apply_result(op._prepare_dispatch().submit())
        self.assertEqual(op.state, 'unknown')
        self.assertTrue(op.exception_ids)
        self.assertFalse(op._claim())
        with self.assertRaises(ValidationError):
            self.charge(1)
        with patch.object(Gateway, '_post', return_value={}):
            op.with_user(self.manager).action_verify_processor()
        self.assertEqual(op.state, 'unknown')

    def test_permissions(self):
        op = self.queue()
        for role in (self.operator, self.outsider):
            with self.assertRaises(AccessError):
                op.with_user(role).action_verify_processor()
            with self.assertRaises(AccessError):
                op.with_user(role).action_capture_authorized()
        with self.assertRaises(AccessError):
            op.with_user(self.manager).write(dict(processor_reference='99'))
        with self.assertRaises(ValidationError):
            op.transaction_id.with_context(payment_safe_write=True, gt_internal=True).write({'state':'done'})
        with self.assertRaises(ValidationError):
            op.transaction_id._capture()
        with self.assertRaises(ValidationError):
            self.provider.write({'is_live':True})

    def test_reporting(self):
        op = self.queue()
        op._claim()
        op._apply_result(Result())
        mgr = op.with_user(self.manager)
        def report(method, **kwargs):
            if method == 'getTransactionDetails':
                return self.details(op, 'capturedPendingSettlement')
            if method == 'getSettledBatchList':
                return dict(messages=dict(resultCode='Ok'), batchList=[dict(batchId='1')])
            return dict(messages=dict(resultCode='Ok'), totalNumInResultSet=len(rows), transactions=rows)
        rows = []
        with patch.object(Gateway, '_post', side_effect=report):
            mgr.action_verify_processor()
            self.assertEqual(op.state, 'unknown')
            rows.extend(dict(invoiceNumber=op.merchant_ref, transId=n) for n in ('777','778'))
            mgr.action_verify_processor()
            self.assertFalse(op.processor_reference)
            rows.pop()
            mgr.action_verify_processor()
            self.assertEqual(op.processor_reference, '777')
            self.assertEqual(op.accounting_status, 'pending')
            op._account()
            self.assertEqual(self.invoice.amount_residual, 60)
            self.assertTrue(op.audit_ids.filtered(lambda a: a.event == 'verified'))

    def test_recovery(self):
        op = self.queue()
        op._claim()
        op._apply_result(Result('captured_unsettled', '777', 'approved'))
        account = self.line.payment_account_id
        self.line.payment_account_id = False
        op._account()
        self.assertEqual(op.accounting_status, 'exception')
        self.assertEqual(op.transaction_id.state, 'done')
        self.assertTrue(op._reserved())
        self.assertTrue(op.exception_ids)
        self.line.payment_account_id = account
        with patch.object(Gateway, '_post') as send:
            op.with_user(self.manager).action_retry_accounting()
            send.assert_not_called()
        self.assertEqual(op.accounting_status, 'completed')

    def test_capture_preflight(self):
        op = self.queue('authorize')
        self.process(op)
        mgr = op.with_user(self.manager)
        for status in ('voided','expired','capturedPendingSettlement'):
            with self.subTest(status=status):
                with self.env.cr.savepoint() as sp:
                    child = self.operations.sudo().browse(mgr.action_capture_authorized()['res_id'])
                    self.assertEqual(self.process(child, report=status), 1)
                    self.assertNotEqual(child.processor_status, 'authorized')
                    sp.rollback()
        self.active.action_revoke()
        mgr.action_capture_authorized()
        self.assertTrue(op.exception_ids)
        self.assertFalse(op.child_ids)

    def test_reduced_balance(self):
        op = self.queue('authorize')
        self.process(op)
        self._register_payment(self.invoice, amount=70)
        op.with_user(self.manager).action_capture_authorized()
        self.assertTrue(op.exception_ids)
        self.assertFalse(op.child_ids)

    def test_native_guards(self):
        op = self.queue()
        values = dict(provider_id=self.provider.id, payment_method_id=self.token.payment_method_id.id,
                      token_id=self.token.id, partner_id=self.partner_a.id, currency_id=self.usd.id,
                      amount=10, reference='native', invoice_ids=[Command.set(self.invoice.ids)])
        for flow in ('online_token','offline','online_direct'):
            with self.assertRaises(ValidationError):
                self.env['payment.transaction'].sudo().create(dict(values, operation=flow))
        tx = self.env['payment.transaction'].sudo().create(dict(values, operation='offline',
            invoice_ids=[Command.set(self.partial.ids)]))
        self.assertTrue(tx)
        with self.assertRaises(ValidationError):
            op.transaction_id._charge_with_token()
        op.transaction_id._record({'response': {'x_response_code':'1'}})
        self.assertEqual(op.transaction_id.state, 'draft')

    def test_rounding_and_revocation(self):
        with self.assertRaises(ValidationError):
            self.charge(10.001)
        op = self.queue()
        self.active.action_revoke()
        self.assertEqual(self.process(op), 0)
        self.assertEqual(op.state, 'failed')
        self.assertFalse(op._reserved())

    def test_held(self):
        op = self.queue()
        self.process(op, code='4')
        self.assertEqual(op.processor_status, 'held')
        self.assertTrue(op._reserved())
        self.assertFalse(op.payment_id)
        self.assertEqual(op.processor_reference, '777')

    def test_decline(self):
        op = self.queue()
        self.process(op, code='2')
        self.assertEqual(op.state, 'declined')
        self.assertFalse(op._reserved())

    def test_normalization(self):
        def classify(code='1', number='777', api='Ok', ref='x', **kw):
            return normalize(dict(messages=dict(resultCode=api), refId=ref,
                transactionResponse=dict(responseCode=code, transId=number, messages=[{}], **kw)),
                'x', 'authorize_capture', '')
        self.assertEqual(classify().status, 'captured_unsettled')
        self.assertEqual(classify('2').status, 'declined')
        self.assertEqual(classify('3').reason, 'transaction_error')
        self.assertEqual(classify('3', errors=[dict(errorCode='11')]).reason, 'duplicate')
        self.assertEqual(classify('4').status, 'held')
        self.assertEqual(classify(api='Error').reason, 'api_error')
        self.assertEqual(classify(number='0').status, 'unknown')
        self.assertEqual(classify(ref='other').status, 'unknown')
        self.assertEqual(classify(errors=[{}]).status, 'unknown')
