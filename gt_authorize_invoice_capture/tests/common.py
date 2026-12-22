from ..models.guards import internal
import socket
from unittest.mock import Mock, patch

from odoo import Command
from odoo.tests.common import new_test_user
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from ..services.gateway import Gateway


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

    def settled(self):
        # Test-only synthetic settlement, never call native processing.
        op = self.charge()
        tx = internal(self.env['payment.transaction']).create(dict(
            provider_id=self.provider.id, payment_method_id=self.token.payment_method_id.id,
            token_id=self.token.id, partner_id=self.partner_a.id, currency_id=self.usd.id,
            amount=50, reference='synthetic-sale', provider_reference='fixture-sale',
            invoice_ids=[Command.set(self.invoice.ids)], operation='offline', state='done'))
        op._change('validated', state='succeeded', processor_status='settled',
                   processor_reference='fixture-sale', transaction_id=tx.id)
        return op
