import base64
from datetime import timedelta
from uuid import UUID

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.orm.models import get_public_method
from odoo.tests import tagged

from .common import CaptureCase


@tagged('post_install', '-at_install')
class TestFoundation(CaptureCase):
    def test_import_controlled_fields(self):
        operation = self.charge()
        for record, field, value in (
            (self.active, 'state', 'revoked'),
            (operation, 'state', 'succeeded'),
            (operation, 'processor_reference', '1234'),
            (self.provider, 'gt_production', 'True'),
        ):
            with self.subTest(model=record._name, field=field):
                actor = self.env.ref('base.user_admin') if record == self.provider else self.operator
                target = record.with_user(actor).with_context(import_file=True, gt_internal=True)
                previous = record[field]
                try:
                    result = target.load(['.id', field], [[str(record.id), value]])
                except (AccessError, ValidationError):
                    pass
                else:
                    self.assertTrue(any(m['type'] == 'error' for m in result['messages']))
                self.assertEqual(record[field], previous)
        self.network.assert_not_called()

    def test_install(self):
        for name in ('account', 'payment', 'account_payment', 'payment_authorize', 'mail',
                     'gt_authorize_invoice_capture'):
            self.assertEqual(self.env['ir.module.module'].search([('name', '=', name)]).state, 'installed')
        self.assertFalse(self.provider.gt_production)
        self.assertNotEqual(self.provider.gt_scope, self.second.gt_scope)
        self.assertEqual(self.active.company_id, self.a)
        self.assertEqual(self.provider.support_refund, 'full_only')
        self.assertEqual(self.provider.support_manual_capture, 'full_only')

    def test_consent(self):
        self.assertEqual(self.active.state, 'active')
        self.assertEqual(self.active.approved_by, self.manager)
        self.assertEqual(self.revoked.state, 'revoked')
        with self.assertRaises(ValidationError):
            self.charge(consent=self.revoked)
        with self.assertRaises(ValidationError):
            self.consent(evidence=False).with_user(self.manager).action_activate()
        with self.assertRaises(AccessError):
            self.active.with_user(self.manager).write({'evidence': False})
        with self.assertRaises(AccessError):
            self.consent().action_activate()

    def test_dates(self):
        today = fields.Date.today()
        yesterday = today - timedelta(days=1)
        expired = self.consent(consent_date=yesterday, effective_date=yesterday, expiry_date=yesterday)
        future = self.consent(effective_date=today + timedelta(days=1))
        for record in (expired, future):
            with self.assertRaises(ValidationError):
                record.with_user(self.manager).action_activate()

    def test_ownership(self):
        with self.assertRaises(ValidationError):
            self.consent(partner_id=self.partner_b.id)
        with self.assertRaises(AccessError):
            self.consent(provider_id=self.second.id)
        with self.assertRaises(AccessError):
            self.consent(token_id=self.foreign_token.id)
        with self.assertRaises(ValidationError):
            self.consent(token_id=self.make_token(self.provider, 'ach_direct_debit').id)
        self.provider.write({'authorize_login': 'changed', 'gt_enabled': True})
        with self.assertRaises(ValidationError):
            self.charge()
        with self.assertRaises(ValidationError):
            self.consent()

    def test_invoices(self):
        self.assertTrue(self.usd.is_zero(self.paid.amount_residual))
        self.assertEqual(self.usd.compare_amounts(self.partial.amount_residual, 75), 0)
        eur = self.env.ref('base.EUR')
        eur.active = True
        for inv in (self.draft, self.bill('in_invoice'), self.paid, self.bill(currency=eur),
                    self.bill(partner=self.partner_b)):
            with self.subTest(invoice=inv.id), self.assertRaises(ValidationError):
                self.charge(inv=inv)
        for value in (0, -1, 101, 81):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.charge(value)
        with self.assertRaises(ValidationError):
            self.charge(76, self.partial)
        self.assertEqual(self.charge(75, self.partial).state, 'draft')

    def test_identity(self):
        op = self.charge()
        with self.assertRaises(ValidationError):
            self.charge()
        with self.assertRaises(AccessError):
            op.write({'state': 'succeeded'})
        with self.assertRaises(AccessError):
            op.write({'uuid': 'forged'})
        op.action_cancel()
        other = self.charge()
        self.assertNotEqual(UUID(op.uuid), UUID(other.uuid))
        self.assertNotEqual(op.name, other.name)
        self.assertEqual(self.invoice.with_user(self.operator).action_gt_operations()['domain'],
                         [('invoice_id', '=', self.invoice.id)])
        self.env.cr.execute("SELECT indexdef FROM pg_indexes WHERE tablename='gt_authorize_operation'")
        definitions = [row[0] for row in self.env.cr.fetchall()]
        self.assertTrue(any('UNIQUE' in d and '(uuid)' in d for d in definitions))
        self.assertTrue(any('UNIQUE' in d and '(invoice_id)' in d for d in definitions))

    def test_refund(self):
        op = self.settled()
        vals = dict(original_id=op.id, amount=25, reason='duplicate')
        for value in (0, -1, 51):
            with self.assertRaises(ValidationError):
                self.refunds.create(dict(vals, amount=value))
        req = self.refunds.with_user(self.manager).create(vals)
        req.action_submit()
        with self.assertRaises(AccessError):
            req.with_user(self.accountant).action_approve()
        with self.assertRaises(ValidationError):
            req.action_approve()
        req.action_reject('policy')
        req = self.refunds.create(vals)
        req.action_submit()
        req.with_user(self.manager).action_approve()
        self.assertEqual(req.state, 'approved')
        with self.assertRaises(AccessError):
            req.write({'amount': 26})
        req.action_cancel()
        replacement = self.refunds.create(dict(vals, amount=26))
        self.assertFalse(replacement.approved_by)
        self.assertEqual(replacement.state, 'draft')

    def test_access(self):
        vals = dict(invoice_id=self.invoice.id, amount=25, consent_id=self.active.id, kind='authorize')
        with self.assertRaises(AccessError):
            self.operations.with_user(self.outsider).create(vals)
        with self.assertRaises(AccessError):
            self.operations.create(dict(vals, state='succeeded'))
        op = self.operations.with_context(default_state='succeeded').create(vals)
        self.assertEqual(op.state, 'draft')
        with self.assertRaises(AccessError):
            op.with_user(self.outsider).action_cancel()
        with self.assertRaises(AccessError):
            op.with_user(self.other).with_context(allowed_company_ids=[self.b.id]).read(['amount'])
        with self.assertRaises(AccessError):
            get_public_method(op, '_change')
        with self.assertRaises(AccessError):
            get_public_method(op, 'action_cancel')(op.with_user(self.auditor))
        with self.assertRaises(AccessError):
            op.unlink()

    def test_evidence(self):
        receipt = base64.b64encode(b'SIGNED DOC-SIGNED').decode()
        rec = self.consent(evidence_file=receipt)
        with self.assertRaises(AccessError):
            rec.with_user(self.other).with_context(allowed_company_ids=[self.b.id]).read(['evidence_file'])
        with self.assertRaises(ValidationError):
            self.consent(evidence_file=base64.b64encode(b'unapproved content').decode())
        with self.assertRaises(ValidationError):
            self.consent(evidence='CVV 000')

    def test_audit(self):
        op = self.charge()
        events = op.with_user(self.auditor).audit_ids
        self.assertEqual(set(events.mapped('event')), {'created', 'validated'})
        self.assertEqual(events.actor_id, self.operator)
        self.assertEqual(set(events.mapped('summary')), {'Created', 'Validated'})
        for user in (self.manager, self.auditor, self.accountant, self.operator):
            with self.assertRaises(AccessError):
                events.with_user(user).write({'summary': 'changed'})
            with self.assertRaises(AccessError):
                events.with_user(user).unlink()
        with self.assertRaises(AccessError):
            events.with_user(self.manager).create({'event': 'created'})
        issue = self.env['gt.authorize.exception'].with_user(self.manager)._open(
            op.with_user(self.manager), 'unknown_processor_outcome')
        with self.assertRaises(AccessError):
            issue.with_user(self.manager).write({'state': 'resolved'})

    def test_network(self):
        self.charge()
        self.network.assert_not_called()
        self.assertFalse(self.gateway.mock_calls)

    def test_provider_and_token(self):
        with self.assertRaises(AccessError):
            self.provider.with_user(self.operator).write({'gt_production': True})
        self.token.sudo().active = False
        with self.assertRaises(ValidationError):
            self.charge()
        self.provider.write({'is_live': True})
        self.assertFalse(self.provider.gt_enabled)
        self.assertFalse(self.provider.gt_production)
        with self.assertRaises(ValidationError):
            self.provider.write({'gt_enabled': True})

    def test_native_pending(self):
        self.env['payment.transaction'].sudo().create(dict(
            provider_id=self.provider.id, payment_method_id=self.token.payment_method_id.id,
            token_id=self.token.id, partner_id=self.partner_a.id, currency_id=self.usd.id,
            amount=10, reference='pending-native', invoice_ids=[(6, 0, self.invoice.ids)],
            operation='online_token', state='pending'))
        with self.assertRaises(ValidationError):
            self.charge()

    def test_threshold(self):
        self.provider.write({'gt_policy': 'threshold', 'gt_threshold': 30})
        op = self.settled()
        vals = dict(original_id=op.id, amount=25, reason='duplicate')
        req = self.refunds.create(vals)
        req.action_submit()
        self.assertEqual(req.state, 'approved')
        self.assertFalse(req.approved_by)
        req.action_cancel()
        req = self.refunds.create(dict(vals, amount=30))
        req.action_submit()
        self.assertEqual(req.state, 'submitted')
