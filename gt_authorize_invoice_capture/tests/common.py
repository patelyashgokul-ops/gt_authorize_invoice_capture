from ..models.guards import internal
import socket
from unittest.mock import Mock, patch

from datetime import timedelta
from odoo import Command, fields
from odoo.tests.common import new_test_user
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from ..services.gateway import Gateway, Result


class CaptureCase(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        guard = patch.object(socket.socket, 'connect', side_effect=AssertionError('Network blocked'))
        cls.network = guard.start()
        cls.addClassCleanup(guard.stop)
        cls.gateway = Mock(spec_set=Gateway)
        cls.usd = cls.env.ref('base.USD')
        cls.a = cls.env.company
        cls.b = cls.setup_other_company(currency_id=cls.usd.id)['company']
        cls.env = cls.env(context=dict(cls.env.context, allowed_company_ids=[cls.a.id]))
        for role in ('manager', 'operator', 'accountant', 'auditor', 'outsider', 'other'):
            group = 'base.group_user' if role == 'outsider' else 'gt_authorize_invoice_capture.' + (
                'operator' if role == 'other' else role)
            company = cls.b if role == 'other' else cls.a
            setattr(cls, role, new_test_user(cls.env, login='gt_' + role, groups=group,
                                            company_id=company.id, company_ids=[Command.set(company.ids)]))
        cls.provider, cls.second = [cls.setup_provider(co) for co in (cls.a, cls.b)]
        cls.token = cls.make_token(cls.provider)
        cls.foreign_token = cls.make_token(cls.second)
        cls.invoice = cls.bill()
        cls.draft = cls.bill(post=False)
        cls.paid = cls.bill()
        cls.partial = cls.bill()
        cls._register_payment(cls.paid)
        cls._register_payment(cls.partial, amount=25)
        cls.consents = cls.env['gt.authorize.consent'].with_user(cls.operator)
        cls.operations = cls.env['gt.authorize.operation'].with_user(cls.operator)
        cls.refunds = cls.env['gt.authorize.refund.request'].with_user(cls.accountant)
        cls.active = cls.consent()
        cls.active.with_user(cls.manager).action_activate()
        cls.revoked = cls.consent()
        cls.revoked.with_user(cls.manager).action_activate()
        cls.revoked.action_revoke()

    @classmethod
    def setup_provider(cls, company):
        p = cls.env['payment.provider'].sudo().with_company(company).search([
            ('code', '=', 'authorize'), ('company_id', '=', company.id)], limit=1)
        p.write(dict(authorize_login=f'dummy{company.id}', authorize_transaction_key='dummy',
                     authorize_signature_key='00000000', authorize_client_key='dummy',
                     available_currency_ids=[Command.set(cls.usd.ids)], is_live=False))
        p.gt_enabled = True
        return p

    @classmethod
    def make_token(cls, p, method='card'):
        pm = p.payment_method_ids.filtered(lambda m: m.code == method)
        return cls.env['payment.token'].sudo().create(dict(
            provider_id=p.id, partner_id=cls.partner_a.id, payment_method_id=pm.id,
            provider_ref='12345', authorize_profile='56789', payment_details='4242'))

    @classmethod
    def bill(cls, kind='out_invoice', post=True, **kw):
        return cls.init_invoice(kind, amounts=[100], taxes=[], post=post, **kw)

    @classmethod
    def consent(cls, **kw):
        return cls.consents.create(dict(dict(partner_id=cls.partner_a.id, token_id=cls.token.id,
                                             evidence='DOC-SIGNED', limit_amount=80), **kw))

    def charge(self, value=50, inv=None, consent=None):
        return self.operations.create(dict(invoice_id=(inv or self.invoice).id,
                                           consent_id=(consent or self.active).id,
                                           kind='authorize_capture', amount=value))

    def settled(self, kind='authorize_capture', value=50):
        self.provider.journal_id = self.company_data['default_journal_bank']
        self.line = self.provider.journal_id.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == self.provider)
        self.line.payment_account_id = self.inbound_payment_method_line.payment_account_id
        wizard = self.env['gt.authorize.invoice.payment.wizard'].with_user(self.operator).create(dict(
            invoice_id=self.invoice.id, consent_id=self.active.id, amount=value, kind=kind, confirmed=True))
        op = self.operations.browse(wizard.action_submit()['res_id']).sudo()
        self.assertTrue(op._claim())
        op._apply_result(Result('authorized' if kind == 'authorize' else 'captured_unsettled', '777'))
        op._account()
        self.status = 'authorizedPendingCapture' if kind == 'authorize' else 'settledSuccessfully'
        self.stamp = fields.Datetime.now() - timedelta(days=1)
        self.credits = {}
        self.calls = []
        self.lost = False

        def reply(gateway, method, **kw):
            data = dict(messages=dict(resultCode='Ok'), refId=gateway.ref)
            if method == 'getTransactionDetails':
                key = kw['transId']
                data['transaction'] = self.credits.get(key) or dict(transId='777', transactionStatus=self.status,
                    transactionType='authOnlyTransaction' if kind == 'authorize' else 'authCaptureTransaction',
                    responseCode=1, authAmount=value, settleAmount=value, order=dict(invoiceNumber=op.merchant_ref),
                    profile=dict(customerProfileId='56789', customerPaymentProfileId='12345'),
                    batch=dict(batchId='1', settlementState='settledSuccessfully', settlementTimeUTC=self.stamp.isoformat()+'Z'))
            elif method == 'getSettledBatchList':
                data['batchList'] = [dict(batchId='1')]
            elif method in ('getTransactionList', 'getUnsettledTransactionList'):
                rows = [dict(transId='777', transactionStatus=self.status)] if 'Unsettled' not in method else []
                rows.extend(v for v in self.credits.values() if ('Unsettled' in method)
                            == (v['transactionStatus'] == 'refundPendingSettlement'))
                data.update(transactions=rows, totalNumInResultSet=len(rows))
            elif method == 'createTransaction':
                request = kw['transactionRequest']
                self.calls.append(request)
                key = '777'
                if request['transactionType'] == 'refundTransaction':
                    key = str(800 + len(self.credits))
                    self.credits[key] = dict(transId=key, refTransId='777', responseCode=1,
                        transactionType='refundTransaction', transactionStatus='refundPendingSettlement',
                        settleAmount=request['amount'], order=request['order'])
                else:
                    self.status = 'voided'
                if self.lost:
                    raise TimeoutError()
                data.update(transactionResponse=dict(transId=key, responseCode='1', refTransID='777', messages=[{}]))
            else:
                raise AssertionError(method)
            return data
        mock = patch.object(Gateway, '_post', reply)
        mock.start()
        self.addCleanup(mock.stop)
        return op

