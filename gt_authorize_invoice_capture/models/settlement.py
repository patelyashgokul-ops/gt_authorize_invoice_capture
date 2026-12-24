from uuid import uuid4

from odoo import api, fields, models, SUPERUSER_ID
from odoo.exceptions import UserError

from .records import Protected, clean, link
from ..services.gateway import Gateway, Result, identifier
from ..services.validation import access, require

now = fields.Datetime.now
OP = 'gt.authorize.operation'
BATCH = 'gt.authorize.settlement.batch'
EVENT = 'gt.authorize.verification.event'


class Batch(models.Model):
    _name = BATCH
    _inherit = 'gt.authorize.protected'
    _description = 'Verified processor settlement'
    _order = 'settled_at desc'

    provider_id = link('payment.provider')
    scope = fields.Char(required=True)
    environment = fields.Char(required=True)
    batch_ref = fields.Char(required=True)
    settled_at = fields.Datetime(required=True)
    checked_at = fields.Datetime()
    currency_id = link('res.currency')
    operation_ids = fields.One2many(OP, 'batch_id')
    event_ids = fields.One2many(EVENT, 'batch_id')
    captures = fields.Monetary(compute='_totals')
    refunds = fields.Monetary(compute='_totals')
    net = fields.Monetary(compute='_totals')
    managed_count = fields.Integer(compute='_totals')
    unmatched = fields.Integer(compute='_totals')
    issue_count = fields.Integer(compute='_totals')
    reported_count = fields.Integer()
    statistics_at = fields.Datetime()
    merchant_charges = fields.Monetary()
    merchant_refunds = fields.Monetary()
    coverage = fields.Selection([('partial', 'Incomplete'), ('listed', 'Batch list checked')])
    _identity = models.Constraint('UNIQUE(scope, environment, batch_ref)', 'Batch already tracked.')

    @api.depends('operation_ids.processor_status', 'operation_ids.amount',
                 'operation_ids.exception_ids.state', 'reported_count')
    def _totals(self):
        # Aggregate in PostgreSQL without loading every transaction in the register.
        domain = [('batch_id', 'in', self.ids)]
        totals = {batch.id: [0, 0, 0, 0] for batch in self}
        rows = self.env[OP]._read_group(domain, ['batch_id', 'processor_status'], ['amount:sum', '__count'])
        for batch, status, amount, count in rows:
            values = totals[batch.id]
            if status == 'settled':
                values[0] += amount
            elif status == 'refunded':
                values[1] += amount
            values[2] += count
        issues = self.env['gt.authorize.exception']._read_group(
            [('operation_id.batch_id', 'in', self.ids), ('state', '!=', 'resolved')],
            ['operation_id'], ['__count'])
        for operation, count in issues:
            totals[operation.batch_id.id][3] += count
        for batch in self:
            batch.captures, batch.refunds, batch.managed_count, batch.issue_count = totals[batch.id]
            batch.net = batch.captures - batch.refunds
            batch.unmatched = max(0, batch.reported_count - batch.managed_count)


class Observation(models.Model):
    _name = EVENT
    _inherit = 'gt.authorize.protected'
    _description = 'Processor verification evidence'
    _order = 'id desc'

    operation_id = link(OP, index=True)
    scope = fields.Char(related='operation_id.scope')
    environment = fields.Selection(related='operation_id.environment')
    actor_id = link('res.users')
    observed_at = fields.Datetime(required=True)
    source = fields.Char(required=True)
    status = fields.Char(required=True)
    reference = fields.Char()
    original_reference = fields.Char()
    currency_id = fields.Many2one(related='operation_id.currency_id')
    amount = fields.Monetary()
    batch_id = link(BATCH, False, index=True)


class Review(models.Model):
    _inherit = 'gt.authorize.exception'

    processor_reference = fields.Char(related='operation_id.processor_reference', compute_sudo=False)
    processor_status = fields.Selection(related='operation_id.processor_status', compute_sudo=False)
    accounting_status = fields.Selection(related='operation_id.accounting_status', compute_sudo=False)
    occurrences = fields.Integer(default=1)
    activity_id = fields.Many2one('mail.activity', ondelete='set null')
    partner_id = fields.Many2one(related='operation_id.partner_id')
    provider_id = fields.Many2one(related='operation_id.provider_id')
    scope = fields.Char(related='operation_id.scope')
    environment = fields.Selection(related='operation_id.environment')
    payment_id = fields.Many2one(related='operation_id.payment_id')
    transaction_id = fields.Many2one(related='operation_id.transaction_id')
    batch_id = fields.Many2one(related='operation_id.batch_id')
    credit_note_id = fields.Many2one(related='operation_id.request_id.credit_note_id')
    currency_id = fields.Many2one(related='operation_id.currency_id')
    amount = fields.Monetary(related='operation_id.amount')
    _active_problem = models.UniqueIndex("(operation_id, category) WHERE state != 'resolved'",
                                         'Issue is already open.')

    def _update_review(self, **values):
        super(Protected, clean(self).sudo()).write(values)

    def action_acknowledge(self):
        self._guard('accountant', ['open'])
        self._update_review(state='under_review', responsible_id=self.env.uid)
        self.operation_id._audit('reviewed')

    def action_verify(self):
        access(self, 'manager')
        return self.operation_id.action_verify_processor()

    def action_recover(self):
        access(self, 'accountant')
        return self.operation_id.action_retry_accounting()


class Monitoring(models.Model):
    _inherit = OP

    batch_id = link(BATCH, False, index=True)
    verification_ids = fields.One2many(EVENT, 'operation_id')
    last_poll = fields.Datetime(index=True)
    last_success = fields.Datetime()
    poll_failures = fields.Integer()
    external_hold = fields.Boolean()

    def _observe(self, source, status, reference='', amount=0, batch=None):
        super(Protected, clean(self.env[EVENT]).sudo()).create(dict(
            name='OBS-' + uuid4().hex, company_id=self.company_id.id, operation_id=self.id,
            actor_id=self.env.uid, observed_at=now(), source=source, status=status,
            reference=identifier(reference), amount=amount, batch_id=batch.id if batch else False,
            original_reference=self.original_reference or self.processor_reference))

    def _resolve_verified(self, categories):
        for issue in self.sudo().exception_ids.filtered(lambda i: i.state != 'resolved' and i.category in categories):
            issue.lock_for_update()
            if issue.activity_id:
                issue.activity_id.unlink()
            issue._update_review(state='resolved', resolved_at=now(), resolved_by=self.env.uid,
                                 resolution_note='Verified ' + self.processor_status + ' / ' + self.accounting_status)
            self._audit('resolved')

    def _batch(self, gateway, reference, stamp):
        require(identifier(reference) and stamp <= now() and (not self.settled_at or self.settled_at == stamp),
                'Check settlement identity and timestamp.')
        self.env.cr.execute('UPDATE payment_provider SET write_date=write_date WHERE id=%s', [self.provider_id.id])
        batches = self.env[BATCH].sudo()
        batch = batches.search([('scope', '=', self.scope), ('environment', '=', self.environment),
                                ('batch_ref', '=', reference)])
        if not batch:
            batch = super(Protected, clean(batches)).create(dict(
                name=self.scope + '/' + self.environment + '/' + reference, company_id=self.company_id.id,
                provider_id=self.provider_id.id, scope=self.scope, environment=self.environment,
                batch_ref=reference, settled_at=stamp, currency_id=self.currency_id.id))
        require(batch.settled_at == stamp and batch.company_id == self.company_id
                and (not self.batch_id or batch == self.batch_id), 'Settlement conflict.')
        self._change('verified', batch_id=batch.id, settled_at=stamp)
        values = dict(checked_at=now(), coverage='partial')
        try:
            numbers = getattr(gateway, 'batch_numbers', {}).get(reference)
            if numbers is None:
                numbers = {identifier(row['transId']) for row in gateway.pages('getTransactionList', batchId=reference)}
            if set(batch.operation_ids.mapped('processor_reference')) <= numbers:
                totals = gateway.merchant_totals(reference, stamp)
                if totals:
                    values.update(merchant_charges=totals[0], merchant_refunds=totals[1], statistics_at=now())
                values.update(coverage='listed', reported_count=len(numbers))
        except (ValueError, KeyError, TypeError, OSError, ArithmeticError):
            pass
        super(Protected, batch).write(values)
        self._observe('batch', values['coverage'], self.processor_reference, self.amount, batch)
        if values['coverage'] == 'partial':
            self._issue('reporting_coverage_incomplete')

    def _bind_batch(self, gateway, detail):
        try:
            reference = identifier(detail['batch']['batchId'])
            stamp = gateway.settlement(detail).replace(tzinfo=None)
            self._batch(gateway, reference, stamp)
        except (KeyError, TypeError, ValueError, UserError):
            self._issue('settlement_status_unknown')

    def _verify_charge(self):
        gateway = Gateway(self)
        result = gateway.verify()
        status = result.status
        self._observe('detail', status if status != 'unknown' else result.reason,
                      result.reference, self.amount if result.reference else 0)
        if status == 'unknown':
            self._issue({'settlement_error': 'settlement_failed', 'detail_mismatch': 'settlement_mismatch',
                         'no_unique_match': 'processor_reference_missing'}.get(
                             result.reason, 'reporting_coverage_incomplete'))
            return False
        if (self.kind == 'authorize' and status in ('settled', 'captured_unsettled')
                or status == 'voided' and self.processor_status in ('authorized', 'captured_unsettled', 'settled')):
            self._change('blocked', external_hold=True, recovery_required=True, balance_verified=False)
            self._issue('external_void_detected' if status == 'voided' else 'external_capture_detected')
            return False
        if self.processor_status == 'settled' and status != 'settled':
            self._issue('settlement_mismatch')
            return False
        if status == 'settled' and self.settled_at:
            try:
                require(gateway.settlement().replace(tzinfo=None) == self.settled_at
                        and (not self.batch_id or self.batch_id.batch_ref == identifier(
                            gateway.detail['batch'].get('batchId'))), 'Settlement changed.')
            except (KeyError, TypeError, ValueError, UserError):
                self._issue('settlement_mismatch')
                return False
        if self.external_hold:
            return False
        self._apply_result(result, verification=True)
        if status == 'settled' and self.processor_status == status:
            if self.accounting_status == 'completed':
                try:
                    self._evidence(verified=(gateway, result))
                except UserError:
                    self._change('blocked', balance_verified=False)
                    self._issue('reporting_coverage_incomplete')
                    return False
            else:
                self._bind_batch(gateway, gateway.detail)
        if self.accounting_status == 'completed' and (
                not self.payment_id or self.payment_id.move_id.state != 'posted'
                or self.payment_id.payment_transaction_id != self.transaction_id
                or self.payment_id.reconciled_invoice_ids != self.invoice_id):
            self._change('blocked', accounting_status='exception', recovery_required=True)
            self._issue('accounting_failure')
        return self.processor_status == status

    def action_verify_processor(self):
        access(self, 'manager')
        access(self.invoice_id)
        return clean(self).sudo()._poll()

    def _poll(self):
        self.invoice_id._gt_fence()
        (self.original_id | self).sorted('id').lock_for_update()
        self.provider_id.lock_for_update()
        self._check_owner()
        require(self.scope == self.provider_id.gt_scope == self.token_id.gt_scope
                and self.provider_id.company_id == self.company_id
                and self.environment == self.provider_id._gt_environment(),
                'Review the merchant and environment.')
        unknown = self.state == 'unknown'
        success = False
        if self.kind in ('refund', 'void'):
            success = self._verify_reversal() and self.state == 'succeeded'
            self._observe('refund history' if self.kind == 'refund' else 'detail',
                          self.processor_status if success else 'incomplete',
                          self.processor_reference, self.amount if success else 0)
        else:
            require((unknown or self.state == 'succeeded') and not self._capture_child()
                    and not self._active_void() and self.processor_status not in ('voided', 'expired'),
                    'Check latest operation.')
            self._audit('verified')
            success = self._verify_charge()
        if success and self.state != 'unknown':
            self._resolve_verified({'unknown_processor_outcome', 'refund_processor_unknown',
                                    'void_processor_unknown', 'processor_reference_missing'})
            if self.accounting_status == 'pending' and (unknown or self.recovery_required or self.env.uid == SUPERUSER_ID):
                self._change('blocked', recovery_required=True)
                self._issue('accounting_payment_missing')
        if self.processor_status in ('settled', 'refunded'):
            success = success and self.batch_id.coverage == 'listed'
        self._change('verified', last_poll=now(), last_success=now() if success else self.last_success,
                     poll_failures=0 if success else self.poll_failures + 1)

    @api.model
    def _cron_verify(self):
        # One operation per transaction. Failed scans never advance a merchant cursor.
        self.env.cr.execute("""SELECT id FROM gt_authorize_operation
            WHERE state='unknown' OR (processor_status='refunded' AND batch_id IS NULL)
            OR (state='succeeded' AND processor_status IN
            ('authorized','captured_unsettled','refund_pending','settled')
            AND (processor_status != 'settled' OR settled_at IS NULL OR settled_at > NOW()-interval '180 days'))
            ORDER BY last_poll NULLS FIRST, (state='unknown') DESC, id LIMIT 4""")
        for key, in self.env.cr.fetchall():
            with self.env.registry.cursor() as cr:
                cr.execute("SELECT pg_try_advisory_xact_lock(154, %s)", [key])
                if not cr.fetchone()[0]:
                    continue
                op = api.Environment(cr, SUPERUSER_ID, {})[OP].browse(key)
                op = op.with_company(op.company_id)
                try:
                    with cr.savepoint():
                        op._poll()
                except UserError:
                    op._change('blocked', last_poll=now(), poll_failures=op.poll_failures + 1)
                    mismatch = (op.scope != op.provider_id.gt_scope or op.environment != op.provider_id._gt_environment()
                                or op.company_id != op.provider_id.company_id)
                    op._issue('merchant_scope_mismatch' if mismatch else 'reporting_coverage_incomplete')


    authorized_amount = fields.Monetary(compute='_measures', store=True)
    pending_capture = fields.Monetary(compute='_measures', store=True)
    pending_refund = fields.Monetary(compute='_measures', store=True)
    settled_capture = fields.Monetary(compute='_measures', store=True)
    settled_refund = fields.Monetary(compute='_measures', store=True)
    managed_net = fields.Monetary(compute='_measures', store=True)
    unknown_amount = fields.Monetary(compute='_measures', store=True)
    posted_amount = fields.Monetary(compute='_measures', store=True)
    pending_amount = fields.Monetary(compute='_measures', store=True)
    exception_amount = fields.Monetary(compute='_measures', store=True)

    @api.depends('processor_status', 'state', 'accounting_status', 'amount', 'kind')
    def _measures(self):
        for op in self:
            status = op.processor_status
            amount = op.amount
            op.authorized_amount = amount if status == 'authorized' else 0
            op.pending_capture = amount if status == 'captured_unsettled' else 0
            op.pending_refund = amount if status == 'refund_pending' else 0
            op.settled_capture = amount if status == 'settled' else 0
            op.settled_refund = amount if status == 'refunded' else 0
            op.managed_net = op.settled_capture - op.settled_refund
            op.unknown_amount = amount if op.state == 'unknown' else 0
            signed = -amount if op.kind == 'refund' else amount
            op.posted_amount = signed if op.accounting_status == 'completed' and status != 'voided' else 0
            op.pending_amount = amount if op.accounting_status == 'pending' else 0
            op.exception_amount = amount if op.accounting_status == 'exception' else 0
