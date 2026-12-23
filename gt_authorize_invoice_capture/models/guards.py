from odoo import api, models

from ..services.validation import require

# Identity comparison prevents an RPC caller from forging a capability.
_INTERNAL = object()


def internal(tx):
    return tx.sudo().with_context(gt_internal=_INTERNAL, payment_safe_write=True)


class Move(models.Model):
    _inherit = 'account.move'

    def _gt_fence(self):
        # Force a new tuple version. Under repeatable read a waiting writer
        # with an obsolete snapshot must abort before proceeding.
        for invoice in self.sorted('id'):
            self.env.cr.execute('UPDATE account_move SET write_date=write_date WHERE id=%s', [invoice.id])
            require(self.env.cr.rowcount, 'Invoice unavailable.')

    def _gt_free(self):
        self._gt_fence()
        require(not any(o._reserved() for o in self.sudo().gt_operation_ids),
                'This invoice has a reserved payment.')

    def write(self, vals):
        if 'transaction_ids' in vals:
            self._gt_free()
        return super().write(vals)


class Transaction(models.Model):
    _inherit = 'payment.transaction'

    @api.model_create_multi
    def create(self, vals_list):
        txs = super().create(vals_list)
        if self.env.context.get('gt_internal') is not _INTERNAL:
            txs.sudo().source_transaction_id._gt_unmanaged()
            txs.sudo().invoice_ids._gt_free()
        return txs

    def _gt_unmanaged(self):
        require(not self.sudo().gt_operation_ids, 'Use the managed payment operation.')

    def write(self, vals):
        if self.env.context.get('gt_internal') is not _INTERNAL:
            self._gt_unmanaged()
            if 'invoice_ids' in vals:
                self.sudo().invoice_ids._gt_free()
                result = super().write(vals)
                self.sudo().invoice_ids._gt_free()
                return result
        return super().write(vals)

    def _gt_before_send(self):
        self._gt_unmanaged()
        for tx in self.sudo().filtered('provider_reference'):
            require(not self.env['gt.authorize.operation'].sudo().search_count([
                ('provider_id', '=', tx.provider_id.id),
                ('processor_reference', '=', tx.provider_reference)]), 'Managed processor reference.')
        (self.sudo().invoice_ids | self.sudo().payment_id.invoice_ids)._gt_free()

    def _charge_with_token(self):
        self._gt_before_send()
        return super()._charge_with_token()

    def _authorize_create_transaction_request(self, opaque_data):
        self._gt_before_send()
        return super()._authorize_create_transaction_request(opaque_data)

    def _capture(self, amount_to_capture=None):
        self._gt_before_send()
        return super()._capture(amount_to_capture)

    def _void(self, amount_to_void=None):
        self._gt_before_send()
        return super()._void(amount_to_void)

    def _refund(self, amount_to_refund=None):
        self._gt_before_send()
        return super()._refund(amount_to_refund)

    def _record(self, payment_data):
        if not self.sudo().gt_operation_ids:
            return super()._record(payment_data)

    def _post_process_with_lock(self):
        if self.env.context.get('gt_internal') is _INTERNAL:
            return super()._post_process_with_lock()
        other = self.filtered(lambda tx: not tx.sudo().gt_operation_ids)
        return super(Transaction, other)._post_process_with_lock()

    def _create_payment(self, **extra_create_values):
        if self.sudo().gt_operation_ids:
            require(self.env.context.get('gt_internal') is _INTERNAL and self.state == 'done'
                    and self.provider_reference, 'Managed payment requires confirmed processor evidence.')
            # The transaction already owns the token. Do not arm a new token charge on the payment.
            extra_create_values['payment_token_id'] = False
            if self.operation == 'refund':
                method = self.provider_id.journal_id.outbound_payment_method_line_ids.filtered(
                    lambda line: line.code == 'manual')
                method.ensure_one()
                extra_create_values['payment_method_line_id'] = method.id
        return super()._create_payment(**extra_create_values)


class Payment(models.Model):
    _inherit = 'account.payment'

    @api.model_create_multi
    def create(self, vals_list):
        payments = super().create(vals_list)
        if self.env.context.get('gt_internal') is not _INTERNAL:
            payments.sudo().payment_transaction_id._gt_unmanaged()
        return payments

    def write(self, vals):
        if self.env.context.get('gt_internal') is not _INTERNAL:
            if 'payment_transaction_id' in vals and vals['payment_transaction_id']:
                self.env['payment.transaction'].sudo().browse(vals['payment_transaction_id'])._gt_unmanaged()
            if {'payment_transaction_id', 'payment_token_id'} & vals.keys():
                self.sudo().payment_transaction_id._gt_unmanaged()
        return super().write(vals)
