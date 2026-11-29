"""Ordered resource acquisition; all purchase intents are durable before I/O."""
import datetime as dt
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import time
import uuid

from workbench_store import CURRENCY_SCALE


class ResourceError(Exception):
    def __init__(self, code, *, refunded=False):
        super().__init__(code)
        self.code, self.refunded = code, refunded


def provider_call(settings, **request):
    script = Path(__file__).resolve().parents[1] / 'capture' / 'workbench-providers.cjs'
    timeout = max(0.1, min(70, request.pop('timeout_seconds', 70)))
    try:
        result = subprocess.run(['node', str(script)], input=json.dumps({'settings': settings, 'timeoutMs': int(timeout*1000), **request}),
                                capture_output=True, text=True, encoding='utf-8', timeout=timeout,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        value = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ResourceError('provider_transport_unknown') from None
    if value.get('ok') is not True:
        raise ResourceError(value.get('code', 'provider_result_unknown'), refunded=value.get('refunded') is True)
    return value['data']


class Acquisition:
    def __init__(self, store, task, settings, call=provider_call, *, clock=time.monotonic, sleep=time.sleep):
        self.store, self.task, self.settings, self.call = store, task, settings, call
        self.clock, self.sleep = clock, sleep
        self.deadline = None

    def request(self, **request):
        if self.deadline is not None:
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                raise ResourceError('number_unavailable_after_180_seconds')
            request['timeout_seconds'] = remaining
        return self.call(self.settings, **request)

    def existing(self, kind, replacement=0):
        rows = [row for row in self.store.orders(self.task, kind) if row['state'] not in ('unavailable', 'cancelled', 'discarded')
                and json.loads(row['receipt']).get('request', {}).get('replacement', 0) == replacement]
        if len(rows) > 1:
            raise ResourceError('multiple_resource_orders_require_review')
        return rows[0] if rows else None

    def intent(self, kind, provider, currency, request):
        return self.store.order_intent(self.task, provider, kind, str(uuid.uuid4()), currency, request)

    def acquire_mail(self, warehouses=None):
        row = self.existing('mail')
        if row:
            return self.resolve(row)
        inventory = self.request(action='mailboxOffers')
        offers = [o for o in inventory['offers'] if o['stock'] > 0 and (not warehouses or o['warehouse'] in warehouses)]
        if not offers:
            raise ResourceError('mailbox_stock_unavailable')
        offer = min(offers, key=lambda o: o['priceVnd'])
        row = self.intent('mail', 'otpgmail', 'VND', {'action': 'buyMailbox', 'warehouse': offer['warehouse']})
        return self.resolve(row)

    def acquire_phone(self, selections, *, replacement=0, deadline=None):
        if type(replacement) is not int or not 0 <= replacement <= 3:
            raise ResourceError('replacement_limit')
        row = self.existing('phone', replacement)
        if row:
            self.deadline = deadline
            return self.resolve(row)
        if not selections or len(selections) > 250:
            raise ResourceError('phone_countries_required')
        deadline = deadline if deadline is not None else self.clock() + 180
        self.deadline = deadline
        while self.clock() < deadline:
            # Selection order is user-owned; never globally sort countries.
            for selection in selections:
                if self.clock() >= deadline:
                    break
                offers = self.request(action='phoneOffers', provider=selection['provider'],
                                      service=selection['service'], country=selection['id'])
                for offer in sorted(offers, key=lambda item: Decimal(str(item['price']))):
                    if self.clock() >= deadline:
                        break
                    row = self.intent('phone', selection['provider'], offer['currency'],
                                      {'action': 'buyPhone', 'offer': offer, 'iso': selection['iso'],
                                       **({'replacement': replacement} if replacement else {})})
                    try:
                        return self.resolve(row)
                    except ResourceError as error:
                        if error.code not in ('OUT_OF_STOCK', 'PHONE_PRICE_CHANGED', 'PHONE_PROVIDER_UNAVAILABLE'):
                            raise
                        # resolve only emits these after recording confirmed non-purchase.
            remaining = deadline - self.clock()
            if remaining > 0:
                self.sleep(min(5, remaining))
        raise ResourceError('number_unavailable_after_180_seconds')

    def resolve(self, row):
        saved = json.loads(row['receipt'])
        request = saved['request']
        if row['state'] in ('needs_review', 'completed'):
            raise ResourceError('resource_order_requires_review')
        if row['provider_order_id']:
            action = 'readMailbox' if row['kind'] == 'mail' else 'readPhone'
            receipt = self.request(action=action, provider=row['provider'], id=row['provider_order_id'])
            if row['provider'] == 'hero':
                # Hero status is not a replacement purchase receipt. Keep identity
                # and expiry from the bound original; never infer ownership by time.
                original = saved.get('response')
                if not isinstance(receipt, dict) or not original:
                    raise ResourceError('resource_order_requires_review')
                receipt = original
        else:
            age = time.time() - saved['started_at']
            if row['state'] != 'intent' and (row['provider'] != 'otpgmail' or not 0 <= age < 23*3600):
                raise ResourceError('purchase_requires_readback')
            # Even an initial intent may have been transmitted before a crash.
            # Hero offers no idempotency token: persist unknown before the request.
            self.store.record_order(row['intent_key'], 'unknown', saved.get('response', {}))
            try:
                receipt = self.request(**{k: v for k, v in request.items() if k not in ('iso', 'replacement')}, intent=row['intent_key'])
            except ResourceError as error:
                no_purchase = error.code in ('PHONE_PRICE_CHANGED', 'PHONE_PROVIDER_UNAVAILABLE', 'INSUFFICIENT_BALANCE') or (
                    error.code == 'OUT_OF_STOCK' and (row['provider'] == 'hero' or error.refunded))
                if no_purchase:
                    self.store.record_order(row['intent_key'], 'unavailable', {'code': error.code})
                    raise
                raise ResourceError('purchase_requires_readback') from None
        if row['kind'] == 'mail' and isinstance(receipt, list):
            receipt = receipt[0] if len(receipt) == 1 else None
        if not isinstance(receipt, dict):
            raise ResourceError('resource_receipt_invalid')
        order_id = str(receipt.get('orderId' if row['kind'] == 'mail' else 'activationId' if row['provider'] == 'hero' else 'id') or '')
        if not order_id:
            raise ResourceError('resource_receipt_invalid')
        # Keep identifiable evidence before validating the rest of the response.
        self.store.record_order(row['intent_key'], 'needs_review', receipt, provider_order_id=order_id)
        if row['kind'] == 'mail':
            if receipt.get('service') != 'wx' or receipt.get('domain') != 'gmail.com' or receipt.get('warehouse') != request['warehouse']:
                raise ResourceError('mailbox_receipt_mismatch')
            cost = receipt.get('price')
            state = receipt.get('status')
            if state == 'queued':
                self.store.record_order(row['intent_key'], 'pending', receipt)
                raise ResourceError('mailbox_order_pending')
            if state != 'waiting_code' or receipt.get('otp') or not str(receipt.get('email', '')).endswith('@gmail.com'):
                raise ResourceError('mailbox_order_requires_review')
        elif row['provider'] == 'otpgmail':
            offer = request['offer']
            if receipt.get('service', {}).get('code') != offer['service'] or receipt.get('country', {}).get('iso') != offer['country']:
                raise ResourceError('phone_receipt_mismatch')
            cost = receipt.get('priceVnd')
            if receipt.get('status') == 'pending':
                self.store.record_order(row['intent_key'], 'pending', receipt)
                raise ResourceError('phone_order_pending')
            if receipt.get('status') != 'waiting' or receipt.get('codes') or not receipt.get('phoneNational'):
                raise ResourceError('phone_order_requires_review')
            if not isinstance(receipt.get('expiresAt'), (int, float)) or receipt['expiresAt'] <= time.time():
                raise ResourceError('phone_order_expired')
        else:
            cost = receipt.get('activationCost')
            offer = request['offer']
            if str(receipt.get('countryCode')) != str(offer['country']) or str(receipt.get('currency')) not in ('840', 'USD'):
                raise ResourceError('phone_receipt_mismatch')
            expiry = dt.datetime.fromisoformat(receipt.get('activationEndTime', '').replace('Z', '+00:00')).timestamp()
            if expiry <= time.time() or not receipt.get('canGetAnotherSms'):
                raise ResourceError('phone_order_cannot_receive_followup')
        try:
            amount = Decimal(str(cost)) * CURRENCY_SCALE[row['currency']]
            if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
                raise ValueError()
            if row['kind'] == 'phone' and Decimal(str(cost)) > Decimal(str(request['offer']['price'])):
                raise ValueError()
        except (ValueError, ArithmeticError):
            raise ResourceError('resource_price_requires_review') from None
        value = str(receipt.get('email', '')).lower() if row['kind'] == 'mail' else str(
            receipt.get('phoneNumber') if row['provider'] == 'hero' else receipt.get('phone') or
            receipt.get('country', {}).get('iso', '') + ':' + receipt.get('phoneNational', '')).lstrip('+')
        self.store.bind_resource(row['id'], row['kind'], value)
        self.store.record_order(row['intent_key'], 'ready', receipt, amount_minor=int(amount))
        return {'provider': row['provider'], 'order_id': order_id, 'receipt': receipt, 'request': request}
