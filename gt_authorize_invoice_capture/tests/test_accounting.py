from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from .common import CaptureCase
from ..services.gateway import Gateway, Result


@tagged('post_install', '-at_install')
class TestAccounting(CaptureCase):
    def setUp(self):
        super().setUp()
        self.provider.journal_id = self.company_data['default_journal_bank']
        self.line = self.provider.journal_id.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == self.provider)
        self.line.payment_account_id = self.inbound_payment_method_line.payment_account_id

    def accepted(self, amount=40, reference='770'):
        wizard = self.env['gt.authorize.invoice.payment.wizard'].with_user(self.operator).create(dict(
            invoice_id=self.invoice.id, consent_id=self.active.id, amount=amount,
            kind='authorize_capture', confirmed=True))
        op = self.operations.browse(wizard.action_submit()['res_id']).sudo()
        self.assertTrue(op._claim())
        op._apply_result(Result('captured_unsettled', reference, 'approved'))
        return op

    def test_multiple_receipts(self):
        self.invoice = self.init_invoice('out_invoice', amounts=[5000], taxes=[], post=True)
        self.active = self.consent(limit_amount=5000)
        self.active.with_user(self.manager).action_activate()
        first = self.accepted(2000)
        first._account()
        second = self.accepted(1500, '771')
        second._account()
        self.assertEqual(self.invoice.amount_residual, 1500)
        self.assertEqual(len((first | second).payment_id), 2)
        for op in first | second:
            self.assertEqual(op.payment_id.payment_transaction_id, op.transaction_id)
            self.assertEqual(op.payment_id.partner_id, self.partner_a)
            self.assertEqual(op.payment_id.company_id, self.a)
            self.assertEqual(op.payment_id.move_id.state, 'posted')
            self.assertFalse(op.bank_line_ids)
            self.assertEqual(op.payment_id.move_id.line_ids.filtered(
                lambda l: l.account_id == self.line.payment_account_id).balance, op.amount)

    def test_reconcile_only(self):
        op = self.accepted()
        op._account()
        payment = op.payment_id
        payment.move_id.line_ids.remove_move_reconcile()
        self.assertEqual(self.invoice.amount_residual, 100)
        op._change('blocked', payment_id=False, accounting_status='exception')
        with patch.object(Gateway, '_post') as post:
            for _ in range(2):
                op.with_user(self.accountant).action_retry_accounting()
            post.assert_not_called()
        self.assertEqual(op.payment_id, payment)
        self.assertEqual(self.invoice.amount_residual, 60)
        self.assertEqual(self.env['account.payment'].search_count([
            ('payment_transaction_id', '=', op.transaction_id.id)]), 1)

    def test_missing_transaction(self):
        op = self.accepted()
        tx = op.transaction_id
        op._change('blocked', transaction_id=False)
        op.with_user(self.accountant).action_retry_accounting()
        self.assertEqual(op.transaction_id, tx)
        self.assertEqual(self.invoice.amount_residual, 60)

    def test_residual_change(self):
        op = self.accepted()
        self._register_payment(self.invoice, amount=80)
        op._account()
        self.assertEqual(op.accounting_status, 'exception')
        self.assertFalse(op.payment_id)
        self.assertEqual(self.invoice.amount_residual, 20)
        self.assertEqual(op.processor_status, 'captured_unsettled')

    def test_outgoing_required(self):
        self.outbound_payment_method_line.payment_account_id = False
        with self.assertRaises(ValidationError):
            self.accepted()

    def test_locked_recovery(self):
        op = self.accepted()
        self.a.sudo().fiscalyear_lock_date = fields.Date.today()
        op.with_user(self.accountant).action_retry_accounting()
        self.assertFalse(op.payment_id)
        self.assertEqual(op.exception_ids.category, 'accounting_period_locked')
        self.assertEqual(self.invoice.amount_residual, 100)

    def test_activity_resolution(self):
        op = self.accepted()
        original = self.line.payment_account_id
        self.line.payment_account_id = False
        op._account()
        op._account()
        issue = op.exception_ids
        self.assertEqual(issue.occurrences, 2)
        self.assertTrue(issue.activity_id)
        self.assertIn(self.a, issue.responsible_id.company_ids)
        issue.with_user(self.accountant).action_acknowledge()
        self.assertTrue(op._reserved())
        for user in (self.operator, self.auditor, self.other):
            with self.assertRaises(AccessError):
                issue.with_user(user).action_recover()
        with self.assertRaises(AccessError):
            issue.with_user(self.manager).write({'state': 'resolved'})
        self.line.payment_account_id = original
        issue.with_user(self.accountant).action_recover()
        self.assertEqual(issue.state, 'resolved')
        self.assertFalse(issue.activity_id)
        self.assertEqual(issue.resolved_by, self.accountant)
        self.assertEqual(self.invoice.amount_residual, 60)

    def test_batch_and_external(self):
        op = self.settled()
        self.credits['900'] = dict(transId='900', refTransId='777', transactionType='refundTransaction',
                                   transactionStatus='refundPendingSettlement', settleAmount='20', responseCode=1)
        for _ in range(2):
            op.with_user(self.manager).action_verify_processor()
        self.assertEqual(op.available_refund, 30)
        self.assertEqual(op.batch_id.net, 50)
        self.assertEqual(op.batch_id.managed_count, 1)
        self.assertFalse(op.bank_line_ids)
        self.assertFalse(op.requests)
        self.assertIn('external_refund_detected', op.exception_ids.mapped('category'))
        self.assertTrue(op.verification_ids)
        for rec in [op.batch_id, op.verification_ids]:
            with self.assertRaises(AccessError):
                rec.with_user(self.manager).write({'name': 'forged'})
            with self.assertRaises(AccessError):
                rec.with_user(self.other).with_context(allowed_company_ids=self.b.ids).read(['name'])
        self.assertFalse(self.calls)

    def test_external_capture(self):
        op = self.settled('authorize')
        self.status = 'capturedPendingSettlement'
        op.with_user(self.manager).action_verify_processor()
        self.assertTrue(op.external_hold)
        self.assertEqual(op.exception_ids.category, 'external_capture_detected')
        self.assertFalse(op.payment_id)
        self.assertTrue(op._reserved())

    def test_external_void(self):
        op = self.settled()
        self.status = 'voided'
        op.with_user(self.manager).action_verify_processor()
        self.assertTrue(op.external_hold)
        self.assertEqual(op.payment_id.move_id.state, 'posted')
        self.assertEqual(op.exception_ids.category, 'external_void_detected')

    def test_read_limit_retry(self):
        op = self.accepted()
        gate = Gateway(op)
        with patch.object(Gateway, '_post', side_effect=[TimeoutError(), dict(
                messages=dict(resultCode='Ok'), totalNumInResultSet=1000, transactions=[])]) as post:
            with self.assertRaises(ValueError):
                list(gate.pages('getUnsettledTransactionList'))
            self.assertEqual(post.call_count, 2)
        with patch.object(Gateway, '_post') as post:
            with self.assertRaises(ValueError):
                gate._report('createTransaction')
            post.assert_not_called()


    def test_managed_control_totals(self):
        self.active = self.consent(limit_amount=5000)
        self.active.with_user(self.manager).action_activate()
        charges = {}
        stamp = fields.Datetime.now()
        batch = dict(batchId='123', settlementState='settledSuccessfully',
                     settlementTimeUTC=stamp.isoformat()+'Z')
        for key in ('701','702'):
            self.invoice = self.init_invoice('out_invoice', amounts=[5000], taxes=[], post=True)
            op = self.accepted(5000, key)
            op._account()
            self.assertEqual(self.invoice.amount_residual, 0)
            charges[key] = dict(transId=key, transactionType='authCaptureTransaction', responseCode=1,
                                transactionStatus='settledSuccessfully', authAmount=5000, settleAmount=5000,
                                batch=batch, order=dict(invoiceNumber=op.merchant_ref),
                                profile=dict(customerProfileId='56789', customerPaymentProfileId='12345'))
        def report(gate, method, **kw):
            data = dict(messages=dict(resultCode='Ok'))
            if method == 'getTransactionDetails':
                data['transaction'] = charges[kw['transId']]
            elif method == 'getSettledBatchList':
                self.assertTrue(kw['includeStatistics'])
                data['batchList'] = [dict(batch, statistics=[
                    dict(accountType='Visa', chargeAmount='10000.00',
                         refundAmount='750.00' if '703' in charges else '0.00'),
                    dict(accountType='MasterCard', chargeAmount='50.00', refundAmount='0.00')])]
            elif method in ('getTransactionList', 'getUnsettledTransactionList'):
                rows = [] if 'Unsettled' in method else list(charges.values()) + [
                    dict(transId='888', transactionStatus='settledSuccessfully')]
                data.update(totalNumInResultSet=len(rows), transactions=rows)
            elif method == 'createTransaction':
                request = kw['transactionRequest']
                self.assertEqual(request['transactionType'], 'refundTransaction')
                charges['703'] = dict(transId='703', refTransId='702', transactionType='refundTransaction',
                    transactionStatus='refundSettledSuccessfully', settleAmount='750', responseCode=1,
                    order=request['order'], batch=batch)
                data.update(refId=gate.ref, transactionResponse=dict(transId='703', refTransID='702',
                            responseCode=1, messages=[{}]))
            else:
                raise AssertionError(method)
            return data
        with patch.object(Gateway, '_post', report):
            for rec in self.operations.search([('processor_reference','in',list(charges))]):
                rec.with_user(self.manager).action_verify_processor()
            note = self.invoice._reverse_moves()
            self.assertEqual(note.state, 'draft')
            note.invoice_line_ids.price_unit = 750
            note.action_post()
            self.assertEqual(note.amount_residual, 750)
            before = note.amount_residual
            req = self.refunds.with_user(self.operator).create(dict(original_id=op.id, amount=750,
                credit_note_id=note.id, reason='returned_goods'))
            req.action_submit()
            req = req.with_user(self.manager)
            req.action_approve()
            req.action_execute()
            refund = req.operation_id.sudo()
            self.assertTrue(refund._claim())
            refund._apply_result(refund._prepare_dispatch().submit())
            refund._account()
            req.operation_id.action_verify_processor()
            self.assertEqual(refund.payment_id.payment_type, 'outbound')
            self.assertEqual(note.amount_residual, before-750)
            self.assertEqual(op.payment_id.amount, 5000)
            self.assertEqual(op.batch_id, refund.batch_id)
            self.assertEqual(op.batch_id.captures, 10000)
            self.assertEqual(op.batch_id.refunds, 750)
            self.assertEqual(op.batch_id.net, 9250)
            self.assertEqual(op.batch_id.unmatched, 1)
            self.assertEqual(op.batch_id.merchant_charges, 10050)
            self.assertEqual(op.batch_id.merchant_refunds, 750)
            self.assertEqual(sum(op.batch_id.operation_ids.mapped('managed_net')), 9250)

    def test_payment_rebinding(self):
        op = self.accepted()
        op._account()
        self.assertTrue(op.payment_id)
        self.assertFalse(op.payment_id.payment_token_id)
        with self.assertRaises(ValidationError):
            op.payment_id.with_user(self.manager).write({'payment_transaction_id': False})
        with self.assertRaises(ValidationError):
            self.paid.matched_payment_ids.with_user(self.manager).write({
                'payment_transaction_id': op.transaction_id.id})

    def test_failure_and_older_status(self):
        op = self.settled()
        mgr = op.with_user(self.manager)
        mgr.action_verify_processor()
        self.assertEqual(op.processor_status, 'settled')
        batch = op.batch_id
        for status in ('capturedPendingSettlement', 'settlementError'):
            self.status = status
            mgr.action_verify_processor()
            self.assertEqual(op.processor_status, 'settled')
            self.assertEqual(op.batch_id, batch)
        self.assertIn('settlement_failed', op.exception_ids.mapped('category'))
        self.assertIn('settlement_mismatch', op.exception_ids.mapped('category'))
        self.assertEqual(batch.net, 50)

    def test_method_preflight(self):
        op = self.accepted()
        op._journal()
        journal = self.provider.journal_id
        # Native inverse rejects removal from an installed provider.
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.provider.journal_id = False
        self.assertEqual(self.provider.journal_id, journal)
        self.line.payment_account_id = False
        with self.assertRaises(ValidationError):
            op._journal()

    def test_unknown_recovery_no_post(self):
        op = self.accepted()
        op._change('blocked', accounting_status='exception', recovery_required=True)
        data = dict(messages=dict(resultCode='Ok'), transaction=dict(transId='770',
                    transactionType='authCaptureTransaction', transactionStatus='capturedPendingSettlement',
                    order=dict(invoiceNumber=op.merchant_ref), authAmount=40, settleAmount=40))
        with patch.object(Gateway, '_post', return_value=data) as post:
            op.with_user(self.manager).action_verify_processor()
            self.assertEqual(post.call_args.args[0], 'getTransactionDetails')
            self.assertEqual(op.accounting_status, 'exception')
            self.assertFalse(op.payment_id)
            self.assertTrue(op.recovery_required)

    def test_void_accounting_repair(self):
        receipt = self.settled()
        self.status = 'capturedPendingSettlement'
        wizard = self.env['gt.authorize.refund.wizard'].with_user(self.manager).create(dict(
            original_id=receipt.id, mode='void', amount=50, confirmed=True, reason='duplicate'))
        void = self.operations.browse(wizard.action_confirm()['res_id']).sudo()
        self.assertTrue(void._claim())
        void._apply_result(void._prepare_dispatch().submit())
        self.assertEqual(len(self.calls), 1)
        account = self.line.payment_account_id
        self.line.payment_account_id = False
        void._account()
        self.assertEqual(void.processor_status, 'voided')
        self.assertEqual(void.accounting_status, 'exception')
        self.assertTrue(void._reserved())
        self.assertEqual(receipt.payment_id.move_id.state, 'posted')
        self.line.payment_account_id = account
        with patch.object(Gateway, '_post') as post:
            for _ in range(2):
                void.with_user(self.accountant).action_retry_accounting()
            post.assert_not_called()
        self.assertEqual(void.accounting_status, 'completed')
        self.assertEqual(receipt.payment_id.move_id.state, 'cancel')
        self.assertEqual(self.invoice.amount_residual, 100)

    def test_unknown_authorization(self):
        wizard = self.env['gt.authorize.invoice.payment.wizard'].with_user(self.operator).create(dict(
            invoice_id=self.invoice.id, consent_id=self.active.id, amount=40, kind='authorize', confirmed=True))
        op = self.operations.browse(wizard.action_submit()['res_id']).sudo()
        self.assertTrue(op._claim())
        op._apply_result(Result('unknown', '720', 'timeout'))
        detail = dict(messages=dict(resultCode='Ok'), transaction=dict(transId='720', authAmount=40,
            transactionType='authOnlyTransaction', transactionStatus='authorizedPendingCapture',
            responseCode=1, order=dict(invoiceNumber=op.merchant_ref)))
        with patch.object(Gateway, '_post', return_value=detail) as report:
            op.with_user(self.manager).action_verify_processor()
            report.assert_called_once_with('getTransactionDetails', transId='720')
        self.assertEqual(op.transaction_id.state, 'authorized')
        self.assertEqual(op.exception_ids.state, 'resolved')
        self.assertTrue(op._reserved())
        self.assertFalse(op.payment_id)
        self.assertEqual(self.invoice.amount_residual, 100)

    def test_report_scope_and_statistics(self):
        op = self.accepted()
        gate = Gateway(op)
        data = dict(messages=dict(resultCode='Ok'), batch=dict(batchId='33', statistics=[dict(chargeCount=2)]))
        with patch.object(Gateway, '_post', return_value=data) as report:
            self.assertEqual(gate.statistics('33'), [dict(chargeCount=2)])
            report.assert_called_once_with('getBatchStatistics', batchId='33')
            with self.assertRaises(ValueError):
                gate.statistics('34')
        with self.env.cr.savepoint() as sp:
            op._change('blocked', scope='unverified')
            with self.assertRaises(ValidationError):
                Gateway(op)
            sp.rollback()

    def test_payment_recovery_without_mutation(self):
        self.invoice = self.init_invoice('out_invoice', amounts=[1000], taxes=[], post=True)
        self.active = self.consent(limit_amount=1000)
        self.active.with_user(self.manager).action_activate()
        receipt = self.accepted(1000)
        account = self.line.payment_account_id
        self.line.payment_account_id = False
        receipt._account()
        self.assertFalse(receipt.payment_id)
        self.line.payment_account_id = account
        with patch.object(Gateway, '_post') as send:
            receipt.with_user(self.accountant).action_retry_accounting()
            send.assert_not_called()
        self.assertEqual(receipt.payment_id.amount, 1000)
        self.assertEqual(receipt.payment_id.move_id.state, 'posted')
        self.assertEqual(self.invoice.amount_residual, 0)

    def test_credit_note_ownership(self):
        op = self.settled()
        other = self.invoice.sudo().with_company(self.b).create(dict(
            move_type='out_refund', company_id=self.b.id, partner_id=self.partner_a.id))
        wrong_partner = self.bill(kind='out_refund', partner=self.partner_b)
        for note in (other, wrong_partner):
            with self.assertRaises((AccessError, ValidationError)), self.env.cr.savepoint():
                self.refunds.with_user(self.operator).create(dict(original_id=op.id, amount=5,
                    reason='returned_goods', credit_note_id=note.id))
        self.assertFalse(op.requests)
        self.assertFalse(self.calls)

    def test_cross_company_journal(self):
        op = self.accepted()
        foreign = self.env['account.journal'].sudo().with_company(self.b).search([
            ('company_id', '=', self.b.id), ('type', '=', 'bank')], limit=1)
        self.assertTrue(foreign)
        with self.assertRaises(UserError), self.env.cr.savepoint():
            self.provider.journal_id = foreign
            op._journal()

    def test_lost_refund_accounting(self):
        self.invoice = self.init_invoice('out_invoice', amounts=[1000], taxes=[], post=True)
        self.active = self.consent(limit_amount=1000)
        self.active.with_user(self.manager).action_activate()
        op = self.settled(value=1000)
        req = self.refunds.with_user(self.operator).create(dict(original_id=op.id, amount=250,
            reason='duplicate'))
        req.action_submit()
        req = req.with_user(self.manager)
        req.action_approve()
        req.action_execute()
        self.lost = True
        child = req.operation_id.sudo()
        self.assertTrue(child._claim())
        child._apply_result(child._prepare_dispatch().submit())
        self.assertEqual(child.state, 'unknown')
        self.assertEqual(op.reserved_refunds, 250)
        req.operation_id.action_verify_processor()
        self.assertEqual(child.processor_reference, '800')
        self.assertTrue(child.recovery_required)
        self.assertFalse(child.payment_id)
        child.with_user(self.accountant).action_retry_accounting()
        self.assertEqual(child.payment_id.payment_type, 'outbound')
        self.assertEqual(child.payment_id.amount, 250)
        self.assertEqual(op.available_refund, 750)
        self.assertEqual(len(self.calls), 1)

    def test_portal_refund_balance(self):
        self.invoice = self.init_invoice('out_invoice', amounts=[1000], taxes=[], post=True)
        self.active = self.consent(limit_amount=1000)
        self.active.with_user(self.manager).action_activate()
        op = self.settled(value=1000)
        self.credits['901'] = dict(transId='901', refTransId='777', transactionType='refundTransaction',
                                   transactionStatus='refundSettledSuccessfully', settleAmount='200', responseCode=1)
        op.with_user(self.manager).action_verify_processor()
        self.assertEqual(op.available_refund, 800)
        self.assertEqual(op.exception_ids.category, 'external_refund_detected')
        self.assertFalse(op.requests)
        self.assertEqual(op.verification_ids.filtered(lambda e: e.source == 'external refund').amount, 200)

    def test_void_before_posting(self):
        receipt = self.accepted()
        def reply(gateway, method, **kw):
            data = dict(messages=dict(resultCode='Ok'), refId=gateway.ref)
            if method == 'getTransactionDetails':
                data['transaction'] = dict(transId='770', transactionType='authCaptureTransaction',
                    transactionStatus='capturedPendingSettlement', responseCode=1, authAmount=40,
                    settleAmount=40, order=dict(invoiceNumber=receipt.merchant_ref),
                    profile=dict(customerProfileId='56789', customerPaymentProfileId='12345'))
            else:
                self.assertEqual(kw['transactionRequest']['transactionType'], 'voidTransaction')
                data['transactionResponse'] = dict(responseCode=1, transId='770', messages=[{}])
            return data
        with patch.object(Gateway, '_post', reply):
            wizard = self.env['gt.authorize.refund.wizard'].with_user(self.manager).create(dict(
                original_id=receipt.id, mode='void', amount=40, confirmed=True, reason='duplicate'))
            void = self.operations.browse(wizard.action_confirm()['res_id']).sudo()
            receipt._account()
            self.assertFalse(receipt.payment_id)
            self.assertTrue(void._claim())
            void._apply_result(void._prepare_dispatch().submit())
            void._account()
            receipt._account()
        self.assertEqual(void.accounting_status, 'completed')
        self.assertEqual(receipt.accounting_status, 'not_required')
        self.assertFalse(receipt.transaction_id.payment_id)
        self.assertEqual(self.invoice.amount_residual, 100)


@tagged('post_install', '-at_install')
class TestFinancialEdges(CaptureCase):
    def test_disconnected_methods(self):
        op = self.settled()
        journal = op.provider_id.journal_id
        outgoing = journal.outbound_payment_method_line_ids.filtered(lambda line: line.code == 'manual')
        for line in (self.line, outgoing):
            line.ensure_one()
            with self.env.cr.savepoint() as sp:
                # Simulate incomplete configuration without deleting a native method.
                self.env.cr.execute('UPDATE account_payment_method_line SET journal_id=NULL WHERE id=%s',
                                    [line.id])
                self.env.invalidate_all()
                with self.assertRaises(ValidationError):
                    op._journal()
                sp.rollback()
        op._journal()
        self.assertFalse(self.calls)

    def test_unknown_manual_capture(self):
        auth = self.settled('authorize')
        child = self.operations.sudo().browse(
            auth.with_user(self.manager).action_capture_authorized()['res_id'])
        self.assertTrue(child._claim())
        child._apply_result(Result(reason='transport_or_format'))
        self.assertEqual(child.state, 'unknown')
        self.assertTrue(child._reserved())
        self.assertFalse(child._claim())
        self.status = 'capturedPendingSettlement'
        child.with_user(self.manager).action_verify_processor()
        self.assertEqual(child.transaction_id, auth.transaction_id)
        self.assertEqual(auth.processor_status, 'captured_by_child')
        self.assertTrue(child.recovery_required)
        self.assertFalse(child.payment_id)
        child.with_user(self.accountant).action_retry_accounting()
        self.assertEqual(child.payment_id.amount, 50)
        self.assertEqual(self.invoice.amount_residual, 50)
        self.assertEqual(auth.posted_amount, 0)
        self.assertEqual(child.posted_amount, 50)
        self.assertFalse(self.calls)

    def test_shared_credit_note(self):
        self.invoice = self.init_invoice('out_invoice', amounts=[50], taxes=[], post=True)
        op = self.settled()
        self.assertEqual(self.invoice.amount_residual, 0)
        note = self.invoice._reverse_moves()
        note.invoice_line_ids.price_unit = 50
        note.action_post()
        self.assertEqual(note.amount_residual, 50)
        for value, residual in ((20, 30), (30, 0)):
            req = self.refunds.with_user(self.operator).create(dict(original_id=op.id,
                credit_note_id=note.id, reason='returned_goods', amount=value))
            req.action_submit()
            req = req.with_user(self.manager)
            req.action_approve()
            req.action_execute()
            child = req.operation_id.sudo()
            self.assertTrue(child._claim())
            child._apply_result(child._prepare_dispatch().submit())
            child._account()
            self.assertEqual(child.payment_id.payment_type, 'outbound')
            self.assertEqual(child.transaction_id.invoice_ids, note)
            self.assertEqual(note.amount_residual, residual)
            self.assertEqual(op.available_refund, residual)
        self.assertEqual(len(op.requests.operation_id.payment_id), 2)
        self.assertEqual(len(self.calls), 2)
