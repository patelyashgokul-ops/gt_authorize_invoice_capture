import math

from odoo import fields
from odoo.exceptions import AccessError, ValidationError

PREFIX = 'gt_authorize_invoice_capture.'


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def access(record, role=None):
    record.ensure_one()
    if role and not record.env.user.has_group(PREFIX + role):
        raise AccessError('Insufficient payment permissions.')
    record.check_access('read')
    if record.company_id and record.company_id not in record.env.companies:
        raise AccessError('Select the correct company first.')


def amount(currency, value, ceiling):
    require(math.isfinite(value) and value == currency.round(value) and currency.compare_amounts(value, 0) > 0,
            'Enter a positive amount.')
    require(currency.compare_amounts(value, ceiling) <= 0, 'Amount exceeds the available balance.')
    return currency.round(value)


def provider_ready(provider):
    if provider.company_id not in provider.env.companies:
        raise AccessError('Provider company is unavailable.')
    require(provider.active and provider.code == 'authorize' and provider.gt_enabled and provider.gt_scope,
            'Enable backend operations on an active Authorize.Net provider.')
    require(not provider.is_live or provider.gt_production,
            'This provider environment is disabled for backend payments.')
    require(provider.available_currency_ids == provider.env.ref('base.USD')
            and provider.company_id.currency_id == provider.available_currency_ids,
            'Configure exactly USD for both provider and company.')
    require(provider.sudo().authorize_login and provider.sudo().authorize_transaction_key,
            'Complete the native provider setup.')


def validate_consent(c, effective=True):
    access(c)
    p = c.provider_id.sudo()
    provider_ready(p)
    access(c.partner_id)
    access(c.token_id)
    require(c.company_id == p.company_id and c.currency_id == p.available_currency_ids
            and c.partner_id.company_id in (p.company_id, c.env['res.company'])
            and c.scope == p.gt_scope, 'Consent company, currency or merchant has changed.')
    c.token_id._gt_validate(p, c.partner_id)
    today = fields.Date.today()
    require(c.consent_date <= today and c.consent_date <= c.effective_date
            and (not c.expiry_date or c.expiry_date >= c.effective_date), 'Invalid consent dates.')
    if c.limit_amount:
        amount(c.currency_id, c.limit_amount, c.limit_amount)
    if effective:
        require(c.evidence and c.effective_date <= today and
                (not c.expiry_date or today <= c.expiry_date), 'Current consent evidence is required.')


def validate_charge(invoice, consent, value, current=None):
    access(invoice, 'operator')
    invoice._gt_fence()
    validate_consent(consent)
    require(consent.state == 'active', 'Consent is not active.')
    require(invoice.move_type == 'out_invoice' and invoice.state == 'posted',
            'Select a posted customer invoice.')
    require(invoice.partner_id == consent.partner_id and invoice.company_id == consent.company_id
            and invoice.currency_id == consent.currency_id, 'Invoice does not match the consent.')
    currency = invoice.currency_id
    value = amount(currency, value, invoice.amount_residual)
    if consent.limit_amount:
        amount(currency, value, consent.limit_amount)
    invoice.env['gt.authorize.operation'].flush_model(['state'])
    ops = invoice.env['gt.authorize.operation'].sudo().search([('invoice_id', '=', invoice.id)])
    own = (current.original_id or current) if current else None
    other = ops.filtered(lambda o: o._reserved() and o != current and o != own)
    require(not other.filtered(lambda o: o.processor_status != 'authorized' or o.state != 'succeeded'),
            'Resolve outstanding payments first.')
    native = invoice.sudo().transaction_ids - ops.transaction_id
    require(not native.filtered(lambda tx: tx.state in ('draft', 'pending', 'authorized') or
            tx.state == 'done' and not tx.is_post_processed), 'A native payment is outstanding.')
    return amount(currency, value, invoice.amount_residual - sum(other.mapped('amount')))
