"""Local USD reporting. All queries and drill-downs run as the caller."""
from datetime import date, datetime, time, timedelta

import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from ..services.validation import PREFIX

ACCOUNTING = ('accounting_failure', 'refund_accounting_failure', 'void_accounting_failure',
              'accounting_configuration_invalid', 'accounting_period_locked',
              'accounting_payment_missing', 'credit_note_allocation_conflict')


class Operations(models.Model):
    _inherit = 'gt.authorize.operation'

    captured_at = fields.Datetime('First confirmed capture', readonly=True, copy=False)

    @api.model
    def dashboard(self, company, environment, start, end, provider=0, scope=''):
        tr = self.env._
        denied = tr('Select an accessible company and merchant.')
        if (not self.env.user.has_group(PREFIX + 'reader') or type(company) is not int
                or company not in self.env.companies.ids or type(provider) is not int
                or not isinstance(scope, str) or environment not in ('sandbox', 'production')):
            raise AccessError(denied)
        zone = pytz.timezone(self.env.user.tz or 'UTC')
        ops = self.with_context(dict(allowed_company_ids=[company], tz=zone.zone, lang=self.env.lang))
        ops.check_access('read')
        usd = ops.env.ref('base.USD')
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            if not (2000 <= first.year <= last.year <= 2100 and 0 <= (last-first).days <= 365):
                raise ValueError()
        except (TypeError, ValueError):
            raise ValidationError(tr('Choose a reporting period of 1 to 366 days.')) from None

        def midnight(day):
            local = zone.localize(datetime.combine(day, time.min))
            return fields.Datetime.to_string(local.astimezone(pytz.utc).replace(tzinfo=None))

        def period(field):
            return [(field, '>=', midnight(first)), (field, '<', midnight(last + timedelta(days=1)))]

        base = [('company_id', '=', company), ('currency_id', '=', usd.id),
                ('environment', '=', environment)]
        # Merchant generations come only from operations visible to this reader.
        choices = [(p.id, s) for p, s in ops._read_group(base, ['provider_id', 'scope'])]
        if provider or scope:
            if (provider, scope) not in choices:
                raise AccessError(denied)
            base += [('provider_id', '=', provider), ('scope', '=', scope)]
        now = fields.Datetime.now()
        count, sync = ops._read_group(base, aggregates=['__count', 'last_success:max'])[0]
        cards = []
        work = []

        def card(key, title, model, domain, measure=None, historical=False):
            aggregates = ['__count'] + ([measure + ':sum'] if measure else [])
            totals = model._read_group(domain, aggregates=aggregates)[0]
            cards.append(dict(key=key, title=title, count=totals[0], historical=historical,
                              amount=usd.round(totals[1] or 0) if measure else None,
                              action=dict(type='ir.actions.act_window', name=title, res_model=model._name,
                                          views=[(False, 'list'), (False, 'form')], domain=domain,
                                          context={'create': False})))

        def queue(model, domain, label, order='id', limit=4):
            records = model.search(domain, order=order, limit=limit)
            states = dict(model._fields['state']._description_selection(model.env))
            for rec in records:
                issue = model == issues
                user = rec.responsible_id if issue else rec.requested_by
                work.append(dict(model=model._name, id=rec.id, invoice=rec.invoice_id.display_name,
                                 partner=rec.partner_id.display_name, amount=rec.amount,
                                 label=(unknown_labels[rec.kind] if model == ops and rec.state == 'unknown'
                                        else label or categories[rec.category]), owner=user.name or '',
                                 state=states[rec.state],
                                 since=rec.create_date))

        captures = base + [('kind', 'in', ['capture', 'authorize_capture'])]
        settled = base + period('settled_at') + [('processor_status', 'in', ['settled', 'refunded'])]
        card('captured', tr('Captured payments'), ops, captures + period('captured_at'), 'amount', True)
        card('refunds', tr('Settled refunds'), ops, settled + [('kind', '=', 'refund')], 'settled_refund', True)
        card('net', tr('Net settled amount'), ops, settled, 'managed_net', True)
        active = base + [('kind', '=', 'authorize'), ('state', '=', 'succeeded'),
                         ('processor_status', '=', 'authorized'), ('external_hold', '=', False),
                         ('expires_at', '>', fields.Datetime.to_string(now)),
                         ('child_ids', 'not any', [('state', 'not in', ['failed', 'cancelled', 'declined'])])]
        card('authorized', tr('Awaiting capture'), ops, active, 'amount')
        card('pending', tr('Awaiting settlement'), ops,
             captures + [('processor_status', '=', 'captured_unsettled')], 'amount')
        unknown = base + [('state', '=', 'unknown')]
        card('unknown', tr('Unknown outcomes'), ops, unknown, 'amount')
        requests = ops.env['gt.authorize.refund.request']
        issues = ops.env['gt.authorize.exception']
        categories = dict(issues._fields['category']._description_selection(ops.env))
        approvals = [('original_id', 'any', base), ('state', '=', 'submitted')]
        unresolved = [('operation_id', 'any', base), ('state', '!=', 'resolved')]
        problems = unresolved + [('category', 'in', ACCOUNTING)]
        card('approval', tr('Refunds awaiting approval'), requests, approvals)
        card('accounting', tr('Accounting exceptions'), issues, problems)
        unknown_labels = dict.fromkeys(('authorize', 'capture', 'authorize_capture'),
                                       tr('Unknown payment · verify before collecting'))
        unknown_labels.update(refund=tr('Unknown refund · verify before refunding'),
                              void=tr('Unknown void · verify original payment'))
        queue(ops, unknown, None)
        queue(issues, problems, None)
        queue(issues, unresolved + [('category', 'not in', ACCOUNTING),
                                    ('operation_id.state', '!=', 'unknown')], None, 'severity, id')
        queue(requests, approvals, tr('Independent approval pending'))
        queue(ops, active + [('expires_at', '<=', fields.Datetime.to_string(now + timedelta(days=3)))],
              tr('Authorization window closing'), 'expires_at')
        unit = 'day' if (last-first).days < 46 else 'month'
        groups = ops._read_group(settled, ['settled_at:' + unit],
                                 ['settled_capture:sum', 'settled_refund:sum'])
        chart = [dict(day=day.strftime('%Y-%m-%d'), captures=usd.round(c or 0),
                      refunds=usd.round(r or 0)) for day, c, r in sorted(groups)]
        return dict(currency=usd.id, choices=sorted(choices), count=count, refreshed=now,
                    sync=sync or False, stale=not sync or sync < now - timedelta(hours=1),
                    cards=cards, work=work, chart=chart, unit=unit, zone=zone.zone)
