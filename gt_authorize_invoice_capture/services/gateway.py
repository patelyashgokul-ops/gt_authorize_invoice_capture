"""Sandbox only. No payloads or network exceptions cross this boundary."""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
import json
import re

import requests

from .validation import require

URL = 'https://apitest.authorize.net/xml/v1/request.api'
TYPES = dict(authorize='authOnlyTransaction', authorize_capture='authCaptureTransaction',
             capture='priorAuthCaptureTransaction')
STATUSES = dict(authorizedPendingCapture='authorized', capturedPendingSettlement='captured_unsettled',
                settledSuccessfully='settled', expired='expired', voided='voided',
                declined='declined', underReview='held', FDSPendingReview='held',
                FDSAuthorizedPendingReview='held')


@dataclass(frozen=True)
class Result:
    status: str = 'unknown'
    reference: str = ''
    reason: str = 'unconfirmed'


def identifier(value):
    return str(value) if re.fullmatch('[1-9][0-9]{0,19}', str(value)) else ''


def normalize(data, ref, kind, original):
    tx = data.get('transactionResponse') or {}
    number = identifier(tx.get('transId'))
    code = str(tx.get('responseCode'))
    if data.get('refId') != ref or original and original != number:
        return Result(reason='reference_mismatch')
    if code == '3':
        duplicate = any(str(e.get('errorCode')) == '11' for e in tx.get('errors', []))
        return Result(reason='duplicate' if duplicate else 'transaction_error')
    if code == '4':
        return Result('held', number, 'review')
    if data.get('messages', {}).get('resultCode') != 'Ok':
        return Result(reason='api_error')
    if code == '2' and not original:
        return Result('declined', number, 'declined')
    if code == '1' and number and not tx.get('errors') and tx.get('messages'):
        return Result('authorized' if kind == 'authorize' else 'captured_unsettled', number, 'approved')
    return Result(reason='incomplete')


class Gateway:
    def __init__(self, op):
        p = op.provider_id.sudo()
        require(p.code == 'authorize' and not p.is_live and op.environment == 'sandbox'
                and p.gt_scope == op.scope == op.token_id.gt_scope and p.company_id == op.company_id
                and p.available_currency_ids == op.currency_id == op.env.ref('base.USD')
                and p.authorize_login and p.authorize_transaction_key, 'Check sandbox merchant binding.')
        self.auth = dict(name=p.authorize_login, transactionKey=p.authorize_transaction_key)
        self.customer = op.token_id.authorize_profile
        self.payment = op.token_id.provider_ref
        self.kind = op.kind
        self.ref = op.merchant_ref
        self.order = (op.original_id or op).merchant_ref
        self.original = op.original_reference or ''
        self.number = op.processor_reference
        self.amount = f'{op.amount:.2f}'
        self.start = (op.original_id or op).submitted_at

    def _post(self, method, **values):
        body = {method + 'Request': dict(merchantAuthentication=self.auth, refId=self.ref, **values)}
        with requests.Session() as session:
            session.trust_env = False
            with session.post(URL, json=body, timeout=(4, 15), verify=True, stream=True,
                              headers={'Accept-Encoding': 'identity'}, allow_redirects=False) as response:
                if response.status_code != 200 or response.headers.get('Content-Encoding', 'identity') != 'identity':
                    raise ValueError()
                raw = response.raw.read(1048577)
                if len(raw) > 1048576:
                    raise ValueError()
                return json.loads(raw.decode('utf-8-sig'), parse_float=Decimal)

    def submit(self):
        request = dict(transactionType=TYPES[self.kind], amount=self.amount)
        if self.kind == 'capture':
            request.update(refTransId=self.original)
        else:
            request.update(profile=dict(customerProfileId=self.customer,
                                        paymentProfile=dict(paymentProfileId=self.payment)),
                           order=dict(invoiceNumber=self.order))
        try:
            data = self._post('createTransaction', transactionRequest=request)
            return normalize(data, self.ref, self.kind, self.original)
        except Exception:
            return Result(reason='transport_or_format')

    def _report(self, method, **values):
        data = self._post(method, **values)
        if data['messages']['resultCode'] != 'Ok' or data.get('refId', self.ref) != self.ref:
            raise ValueError()
        return data

    def _locate(self):
        # Incomplete sets cannot establish a unique match.
        matches = set()

        def collect(method, **values):
            data = self._report(method, **values, paging=dict(limit=100, offset=1))
            rows = data.get('transactions') or []
            if len(rows) != int(data['totalNumInResultSet']) or len(rows) >= 100:
                raise ValueError()
            for row in rows:
                if row.get('invoiceNumber') == self.order:
                    matches.add(identifier(row['transId']))

        collect('getUnsettledTransactionList')
        collect('getTransactionListForCustomer', customerProfileId=self.customer,
                customerPaymentProfileId=self.payment)
        batches = self._report('getSettledBatchList',
            firstSettlementDate=(self.start - timedelta(hours=1)).isoformat() + 'Z',
            lastSettlementDate=(self.start + timedelta(days=3)).isoformat() + 'Z')
        rows = batches.get('batchList') or []
        if len(rows) > 6:
            raise ValueError()
        for row in rows:
            collect('getTransactionList', batchId=row['batchId'])
        return matches.pop() if len(matches) == 1 else ''

    def verify(self):
        try:
            number = self.number or self._locate()
            if not identifier(number):
                return Result(reason='no_unique_match')
            tx = self._report('getTransactionDetails', transId=number)['transaction']
            status = STATUSES[tx['transactionStatus']]
            profile = tx.get('profile') or {}
            types = {TYPES[self.kind]}
            if self.kind in ('authorize', 'capture'):
                types.add(TYPES['authorize'])
                if status != 'authorized':
                    types.add(TYPES['capture'])
            if (status == 'authorized' and tx['transactionType'] != TYPES['authorize']
                    or status in ('authorized', 'captured_unsettled', 'settled')
                    and str(tx.get('responseCode', '1')) != '1'
                    or identifier(tx['transId']) != number or tx['transactionType'] not in types
                    or tx['order']['invoiceNumber'] != self.order
                    or Decimal(str(tx['authAmount'])) != Decimal(self.amount)
                    or tx.get('currencyCode', 'USD') != 'USD'
                    or str(profile.get('customerProfileId', self.customer)) != self.customer
                    or str(profile.get('customerPaymentProfileId', self.payment)) != self.payment
                    or not self.number and not {'customerProfileId', 'customerPaymentProfileId'} <= profile.keys()
                    or status in ('settled', 'captured_unsettled')
                    and Decimal(str(tx['settleAmount'])) != Decimal(self.amount)):
                return Result(reason='detail_mismatch')
            return Result(status, number, 'verified')
        except Exception:
            return Result(reason='report_incomplete')
