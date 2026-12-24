"""No payloads or network exceptions cross this boundary."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from time import monotonic
import json
import re

import requests

from .validation import require

URL = 'https://apitest.authorize.net/xml/v1/request.api'
LIVE_URL = 'https://api.authorize.net/xml/v1/request.api'


def authenticate(provider):
    try:
        auth = dict(name=provider.authorize_login, transactionKey=provider.authorize_transaction_key)
        reply = post(LIVE_URL, {'authenticateTestRequest': {'merchantAuthentication': auth}})
        return reply['messages']['resultCode'] == 'Ok'
    except Exception:
        return False


def post(url, body):
    with requests.Session() as session:
        session.trust_env = False
        with session.post(url, json=body, timeout=(4, 15), verify=True, stream=True,
                          headers={'Accept-Encoding': 'identity'}, allow_redirects=False) as response:
            if response.status_code != 200 or response.headers.get('Content-Encoding', 'identity') != 'identity':
                raise ValueError()
            raw = response.raw.read(1048577)
            if len(raw) > 1048576:
                raise ValueError()
            return json.loads(raw.decode('utf-8-sig'), parse_float=Decimal)



TYPES = dict(authorize='authOnlyTransaction', authorize_capture='authCaptureTransaction',
             capture='priorAuthCaptureTransaction', void='voidTransaction', refund='refundTransaction')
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
    if data.get('refId') != ref or original and kind != 'refund' and original != number:
        return Result(reason='reference_mismatch')
    if kind == 'refund' and (number == original or str(tx.get('refTransID')) != original):
        return Result(reason='reference_mismatch')
    if code == '3':
        duplicate = any(str(e.get('errorCode')) == '11' for e in tx.get('errors', []))
        return Result(reason='duplicate' if duplicate else 'transaction_error')
    if code == '4':
        return Result('held', number, 'review')
    if data.get('messages', {}).get('resultCode') != 'Ok':
        return Result(reason='api_error')
    if code == '2' and (not original or kind == 'refund'):
        return Result('declined', number, 'declined')
    if code == '1' and number and not tx.get('errors') and tx.get('messages'):
        if kind in ('void', 'refund'):
            return Result('voided' if kind == 'void' else 'refund_pending', number, 'approved')
        return Result('authorized' if kind == 'authorize' else 'captured_unsettled', number, 'approved')
    return Result(reason='incomplete')


class Gateway:
    def __init__(self, op):
        p = op.provider_id.sudo()
        require(p.code == 'authorize' and op.environment == p._gt_environment()
                and p.gt_scope == op.scope == op.token_id.gt_scope and p.company_id == op.company_id
                and p.available_currency_ids == op.currency_id == op.env.ref('base.USD')
                and p.authorize_login and p.authorize_transaction_key, 'Check merchant binding.')
        self.url = LIVE_URL if p.is_live else URL
        self.enabled = p.gt_enabled and (not p.is_live or p.gt_production)
        self.stop = monotonic() + 35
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
        return post(self.url, body)

    def submit(self):
        require(self.enabled, 'Managed dispatch is suspended.')
        request = dict(transactionType=TYPES[self.kind], amount=self.amount)
        if self.kind == 'void':
            request = dict(transactionType=TYPES['void'], refTransId=self.original)
        elif self.kind == 'refund':
            request.update(profile=dict(customerProfileId=self.customer,
                                        paymentProfile=dict(paymentProfileId=self.payment)),
                           refTransId=self.original, order=dict(invoiceNumber=self.ref))
        elif self.kind == 'capture':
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
        if monotonic() >= self.stop or method not in ('getTransactionDetails', 'getTransactionList', 'getTransactionListForCustomer',
                          'getSettledBatchList', 'getUnsettledTransactionList', 'getBatchStatistics'):
            raise ValueError()
        try:
            data = self._post(method, **values)
        except (requests.Timeout, TimeoutError):
            data = self._post(method, **values)
        if data['messages']['resultCode'] != 'Ok' or data.get('refId', self.ref) != self.ref:
            raise ValueError()
        return data

    def _locate(self):
        # Incomplete sets cannot establish a unique match.
        matches = set()

        def collect(method, **values):
            for row in self.pages(method, **values):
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
            self.detail = tx
            if tx['transactionStatus'] == 'settlementError':
                return Result(reason='settlement_error')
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

    def settlement(self, detail=None):
        batch = (detail or self.detail)['batch']
        if batch['settlementState'] != 'settledSuccessfully':
            raise ValueError()
        stamp = datetime.fromisoformat(batch['settlementTimeUTC'].replace('Z', '+00:00'))
        return stamp.replace(tzinfo=timezone.utc) if not stamp.tzinfo else stamp.astimezone(timezone.utc)

    def history(self, start, end):
        """Return linked credits by processor ID. Any incomplete page fails closed."""
        calls = 0

        def report(method, **args):
            nonlocal calls
            calls += 1
            if calls > 64:
                raise ValueError()
            return self._report(method, **args)

        def rows():
            cursor = start - timedelta(seconds=1)
            while cursor < end:
                stop = min(end, cursor + timedelta(days=30))
                batches = report('getSettledBatchList', includeStatistics=True,
                                 firstSettlementDate=cursor.strftime('%Y-%m-%dT%H:%M:%SZ'),
                                 lastSettlementDate=stop.strftime('%Y-%m-%dT%H:%M:%SZ'))
                for batch in batches.get('batchList') or []:
                    key = identifier(batch['batchId'])
                    if not key:
                        raise ValueError()
                    records = list(self.pages('getTransactionList', report, batchId=key))
                    self.batch_details[key] = batch
                    self.batch_numbers[key] = {identifier(row['transId']) for row in records}
                    yield from records
                cursor = stop
            yield from self.pages('getUnsettledTransactionList', report)

        self.batch_numbers = {}
        self.batch_details = {}
        self.credit_details = {}
        credits = {}
        seen = set()
        for row in rows():
            number = str(row['transId'])
            if number in seen:
                raise ValueError()
            seen.add(number)
            if row['transactionStatus'] in ('settledSuccessfully', 'authorizedPendingCapture',
                                             'capturedPendingSettlement', 'voided', 'declined', 'expired'):
                continue
            tx = report('getTransactionDetails', transId=number)['transaction']
            if identifier(tx['transId']) != number or tx['transactionStatus'] != row['transactionStatus']:
                raise ValueError()
            if tx['transactionType'] != TYPES['refund']:
                if row['transactionStatus'].startswith('refund'):
                    raise ValueError()
                continue
            if not identifier(tx.get('refTransId')):
                raise ValueError()
            if str(tx['refTransId']) != self.number:
                continue
            status = {'refundPendingSettlement': 'refund_pending',
                      'refundSettledSuccessfully': 'refunded'}[tx['transactionStatus']]
            value = abs(Decimal(str(tx['settleAmount'])))
            if (not value or not value.is_finite() or value != value.quantize(Decimal('.01'))
                    or str(tx['responseCode']) != '1' or tx.get('currencyCode', 'USD') != 'USD'):
                raise ValueError()
            self.credit_details[number] = tx
            credits[number] = (float(value), status, (tx.get('order') or {}).get('invoiceNumber'))
        if self.number not in seen:
            raise ValueError()
        return credits

    def pages(self, method, report=None, **args):
        report = report or self._report
        ids = set()
        total = None
        for page in range(1, 11):
            data = report(method, **args, paging=dict(limit=100, offset=page))
            count = int(data['totalNumInResultSet'])
            if count < 0 or method == 'getUnsettledTransactionList' and count >= 1000:
                raise ValueError()
            rows = data.get('transactions') or []
            if total not in (None, count) or len(rows) != min(100, count - len(ids)):
                raise ValueError()
            total = count
            for row in rows:
                key = identifier(row['transId'])
                if not key or key in ids:
                    raise ValueError()
                ids.add(key)
                yield row
            if len(ids) == count:
                return
        raise ValueError()


    def merchant_totals(self, reference, stamp):
        batch = getattr(self, 'batch_details', {}).get(reference)
        if not batch or not batch.get('statistics'):
            return None
        if self.settlement({'batch': batch}).replace(tzinfo=None) != stamp:
            raise ValueError()
        seen = set()
        totals = [Decimal(0), Decimal(0)]
        for row in batch['statistics']:
            account = row['accountType']
            if not account or account in seen:
                raise ValueError()
            seen.add(account)
            for index, field in enumerate(('chargeAmount', 'refundAmount')):
                value = Decimal(str(row[field]))
                if not value.is_finite() or value < 0 or value != value.quantize(Decimal('.01')):
                    raise ValueError()
                totals[index] += value
        return tuple(map(float, totals))

    def statistics(self, batch):
        if not identifier(batch):
            raise ValueError()
        data = self._report('getBatchStatistics', batchId=batch)['batch']
        if identifier(data['batchId']) != str(batch):
            raise ValueError()
        return data['statistics']
