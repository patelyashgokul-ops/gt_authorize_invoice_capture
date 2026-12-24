from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from .common import CaptureCase
from ..services.gateway import Gateway, Result


@tagged('post_install', '-at_install')
class TestDashboard(CaptureCase):
    def read_board(self, user=None, **kw):
        today = fields.Date.today()
        args = dict(company=self.a.id, environment='sandbox',
                    start=str(today - timedelta(days=3)), end=str(today + timedelta(days=1)))
        model = self.operations.with_user(user or self.operator)
        with patch.object(Gateway, '_post', side_effect=AssertionError('Unexpected gateway read')):
            result = model.dashboard(**(args | kw))
        for card in result['cards']:
            action = card['action']
            rows = model.env[action['res_model']].search(action['domain'])
            self.assertEqual(len(rows), card['count'], card['key'])
            if card['amount'] is not None:
                field = 'managed_net' if card['key'] == 'net' else 'amount'
                self.assertEqual(self.usd.round(sum(rows.mapped(field))), card['amount'])
        self.board = result
        return {item['key']: item for item in result['cards']}

    def test_scopes_and_roles(self):
        self.read_board()
        self.assertFalse(self.board['count'])
        op = self.settled(value=42.17)
        for user in (self.operator, self.manager, self.auditor, self.accountant):
            cards = self.read_board(user, provider=self.provider.id, scope=op.scope)
            self.assertEqual(cards['captured']['amount'], 42.17)
            self.assertEqual(cards['pending']['amount'], 42.17)
            for secret in ('authorize_login', 'dummy', '56789', '12345', 'transaction_key', 'fingerprint'):
                self.assertNotIn(secret, str(self.board))
        self.assertTrue(self.board['stale'])
        self.read_board(environment='production')
        self.assertFalse(self.board['count'])
        for user, kw in [(self.other, {}), (self.outsider, {}), (self.operator, dict(company=self.b.id)),
                         (self.operator, dict(provider=self.second.id, scope=op.scope)),
                         (self.operator, dict(provider=self.provider.id, scope='invalid')),
                         (self.operator, dict(environment='both'))]:
            with self.assertRaises(AccessError):
                self.read_board(user, **kw)
        with self.assertRaises(ValidationError):
            self.read_board(start='2000-01-01')
        with self.assertRaises(ValidationError):
            self.read_board(end='invalid')

    def test_history(self):
        auth = self.settled('authorize')
        old = dict(start='2020-01-01', end='2020-01-31')
        cards = self.read_board(**old)
        self.assertEqual(cards['authorized']['amount'], 50)
        self.assertEqual(cards['captured']['amount'], 0)
        child = self.operations.browse(auth.with_user(self.manager).action_capture_authorized()['res_id']).sudo()
        self.assertTrue(child._claim())
        child._apply_result(Result('unknown'))
        self.assertEqual(self.read_board(**old)['unknown']['amount'], 50)
        self.assertEqual(self.read_board()['authorized']['amount'], 0)
        child._apply_result(Result('captured_unsettled', '777'), verification=True)
        self.assertEqual(self.read_board()['captured']['amount'], 50)
        self.assertEqual(self.read_board(**old)['pending']['amount'], 50)
        self.assertEqual(self.read_board(**old)['captured']['amount'], 0)
        self.operator.sudo().tz = 'America/New_York'
        child._change('verified', captured_at=fields.Datetime.to_datetime('2020-02-01 04:59:59'))
        self.assertEqual(self.read_board(**old)['captured']['amount'], 50)
        child._change('verified', captured_at=fields.Datetime.to_datetime('2020-02-01 05:00:00'))
        self.assertEqual(self.read_board(**old)['captured']['amount'], 0)

    def test_settlement(self):
        op = self.settled()
        op.with_user(self.manager).action_verify_processor()
        req = self.refunds.create(dict(original_id=op.id, amount=15, reason='duplicate'))
        req.action_submit()
        self.assertEqual(self.read_board()['approval']['count'], 1)
        req = req.with_user(self.manager)
        req.action_approve()
        req.action_execute()
        refund = req.operation_id.sudo()
        self.assertTrue(refund._claim())
        refund._apply_result(refund._prepare_dispatch().submit())
        refund._account()
        self.assertEqual(self.read_board()['refunds']['amount'], 0)
        self.credits['800'].update(transactionStatus='refundSettledSuccessfully',
            batch=dict(batchId='1', settlementState='settledSuccessfully', settlementTimeUTC=self.stamp.isoformat()+'Z'))
        req.operation_id.action_verify_processor()
        cards = self.read_board()
        self.assertEqual(cards['net']['amount'], 35)
        self.assertEqual(cards['refunds']['amount'], 15)
        self.assertEqual(cards['approval']['count'], 0)
        self.assertFalse(self.board['stale'])
        self.assertEqual(sum(p['captures']-p['refunds'] for p in self.board['chart']), 35)
        self.assertEqual(len(self.calls), 1)

    def test_exceptions(self):
        op = self.settled()
        op._issue('accounting_failure')
        op._issue('accounting_failure')
        self.assertEqual(self.read_board()['accounting']['count'], 1)
        self.assertEqual(self.board['work'][0]['id'], op.exception_ids.id)
        op.exception_ids.with_user(self.accountant).action_recover()
        self.assertEqual(self.read_board()['accounting']['count'], 0)

    def test_wizard_isolation(self):
        op = self.settled()
        preview = self.env['gt.authorize.refund.wizard'].with_user(self.operator).create(
            dict(original_id=op.id, mode='partial', amount=10))
        self.assertEqual(preview.policy, 'always')
        self.assertTrue(preview.needs_approval)
        other = self.env(user=self.other, context={'allowed_company_ids': [self.b.id]})
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            other['gt.authorize.invoice.payment.wizard'].create(dict(
                invoice_id=self.invoice.id, consent_id=self.active.id, amount=10, kind='authorize'))
        with self.assertRaises(AccessError), self.env.cr.savepoint():
            other['gt.authorize.refund.wizard'].create(dict(original_id=op.id, mode='partial', amount=10))

    def test_currency_and_staleness(self):
        op = self.settled()
        op.with_user(self.manager).action_verify_processor()
        self.read_board()
        self.assertFalse(self.board['stale'])
        op._change('verified', last_success=fields.Datetime.now() - timedelta(hours=2))
        self.read_board()
        self.assertTrue(self.board['stale'])
        # Deliberately inconsistent imported history must stay out of USD reporting.
        self.env.cr.execute('UPDATE gt_authorize_operation SET currency_id=%s WHERE id=%s',
                            [self.env.ref('base.EUR').id, op.id])
        op.invalidate_recordset(['currency_id'])
        self.read_board()
        self.assertFalse(self.board['count'])
