import json
from pathlib import Path
import tempfile
import time
import unittest

from workbench_store import Store
from workbench_supply import Acquisition, ResourceError


class SupplyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name) / 'data')
        self.store.create_batch('fixture-request', 'create', 1, {})
        self.task = self.store.claim()['id']
        self.elapsed = 0
        self.calls = []

    def clock(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds

    def acquisition(self, fn):
        def call(_settings, **request):
            self.calls.append(request)
            return fn(request)
        return Acquisition(self.store, self.task, {}, call, clock=self.clock, sleep=self.sleep)

    def selection(self, country):
        return {'provider': 'otpgmail', 'service': 'apple-phone', 'id': country, 'iso': country}

    def offer(self, country, cost):
        return {'provider': 'otpgmail', 'service': 'apple-phone', 'country': country, 'price': cost, 'currency': 'VND', 'key': 'tier'}

    def phone(self, country='PT', cost=200, status='waiting'):
        return {'id': 'original-order', 'service': {'code': 'apple-phone'}, 'country': {'iso': country},
                'priceVnd': cost, 'status': status, 'codes': [], 'phoneNational': '5550100', 'expiresAt': time.time()+600}

    def test_country_order_precedes_global_price_and_tiers_are_ascending(self):
        def provider(r):
            if r['action'] == 'phoneOffers':
                return [self.offer(r['country'], 500), self.offer(r['country'], 200)] if r['country'] == 'PT' else [self.offer('US', 100)]
            if r['offer']['price'] == 200:
                raise ResourceError('OUT_OF_STOCK', refunded=True)
            return self.phone(cost=500)
        self.acquisition(provider).acquire_phone([self.selection('PT'), self.selection('US')])
        self.assertEqual([200, 500], [r['offer']['price'] for r in self.calls if r['action'] == 'buyPhone'])
        self.assertFalse(any(r.get('country') == 'US' for r in self.calls))

    def test_no_stock_polls_for_only_three_minutes(self):
        acquisition = self.acquisition(lambda r: [])
        with self.assertRaisesRegex(ResourceError, 'number_unavailable_after_180_seconds'):
            acquisition.acquire_phone([self.selection('PT')])
        self.assertEqual(180, self.elapsed)
        self.assertEqual(36, len(self.calls))
        self.assertEqual([], self.store.orders(self.task))

    def test_unknown_purchase_never_falls_through_to_next_country(self):
        def provider(r):
            if r['action'] == 'phoneOffers':
                return [self.offer(r['country'], 200)]
            raise ResourceError('provider_transport_unknown')
        acquisition = self.acquisition(provider)
        with self.assertRaisesRegex(ResourceError, 'purchase_requires_readback'):
            acquisition.acquire_phone([self.selection('PT'), self.selection('US')])
        self.assertEqual(2, len(self.calls))
        self.assertEqual('unknown', self.store.orders(self.task)[0]['state'])

    def test_pending_order_is_read_back_without_repurchase(self):
        calls = 0
        def provider(r):
            nonlocal calls
            if r['action'] == 'phoneOffers': return [self.offer('PT', 200)]
            calls += 1
            return self.phone(status='pending' if calls == 1 else 'waiting')
        acquisition = self.acquisition(provider)
        with self.assertRaisesRegex(ResourceError, 'phone_order_pending'):
            acquisition.acquire_phone([self.selection('PT')])
        result = acquisition.acquire_phone([self.selection('US')])
        self.assertEqual('original-order', result['order_id'])
        self.assertEqual(['phoneOffers', 'buyPhone', 'readPhone'], [r['action'] for r in self.calls])
        self.assertEqual(1, len(self.store.orders(self.task)))

    def test_replacement_round_keeps_old_order_and_reads_its_own_pending_order(self):
        purchases = 0
        def provider(r):
            nonlocal purchases
            if r['action'] == 'phoneOffers': return [self.offer('PT', 200)]
            if r['action'] == 'buyPhone':
                purchases += 1
                self.assertNotIn('replacement', r)
                return {**self.phone(status='waiting' if purchases == 1 else 'pending'),
                        'id': 'order-' + str(purchases), 'phoneNational': '555010' + str(purchases)}
            return {**self.phone(), 'id': 'order-2', 'phoneNational': '5550102'}
        acquisition = self.acquisition(provider)
        original = acquisition.acquire_phone([self.selection('PT')])
        with self.assertRaisesRegex(ResourceError, 'phone_order_pending'):
            acquisition.acquire_phone([self.selection('PT')], replacement=1)
        with self.assertRaisesRegex(ValueError, 'existing_order_requires_readback'):
            acquisition.acquire_phone([self.selection('PT')], replacement=2)
        self.assertEqual(2, purchases)
        replacement = acquisition.acquire_phone([self.selection('PT')], replacement=1)
        self.assertEqual('order-1', original['order_id'])
        self.assertEqual('order-2', replacement['order_id'])
        self.assertEqual(2, purchases)
        self.assertEqual(2, len(self.store.orders(self.task)))
        self.assertEqual('readPhone', self.calls[-1]['action'])

    def test_replacement_cannot_skip_round_or_change_country_or_exceed_limit(self):
        acquisition = self.acquisition(lambda r: [self.offer(r['country'],200)] if r['action']=='phoneOffers' else self.phone())
        acquisition.acquire_phone([self.selection('PT')])
        for index,country in [(2,'PT'),(1,'US')]:
            with self.assertRaisesRegex(ValueError,'existing_order_requires_readback'):
                acquisition.acquire_phone([self.selection(country)], replacement=index)
        with self.assertRaisesRegex(ResourceError,'replacement_limit'):
            acquisition.acquire_phone([self.selection('PT')], replacement=4)
        self.assertEqual(1, sum(r['action']=='buyPhone' for r in self.calls))

    def test_unknown_otpgmail_recovery_reuses_identical_intent(self):
        first = True
        def provider(r):
            nonlocal first
            if r['action'] == 'phoneOffers': return [self.offer('PT', 200)]
            if first:
                first = False
                raise ResourceError('provider_transport_unknown')
            return self.phone()
        acquisition = self.acquisition(provider)
        with self.assertRaises(ResourceError): acquisition.acquire_phone([self.selection('PT')])
        acquisition.acquire_phone([self.selection('PT')])
        paid = [r for r in self.calls if r['action'] == 'buyPhone']
        self.assertEqual(paid[0]['intent'], paid[1]['intent'])
        self.assertEqual(paid[0]['offer'], paid[1]['offer'])

    def test_mailbox_selects_lowest_available_selected_warehouse(self):
        def provider(r):
            if r['action'] == 'mailboxOffers':
                return {'offers': [{'warehouse': 1, 'priceVnd': 900, 'stock': 0},
                                   {'warehouse': 2, 'priceVnd': 1200, 'stock': 1},
                                   {'warehouse': 4, 'priceVnd': 1500, 'stock': 1}]}
            return [{'orderId': 'mail-order', 'email': 'fixture@gmail.com', 'domain': 'gmail.com',
                     'service': 'wx', 'warehouse': 2, 'price': 1200, 'status': 'waiting_code', 'otp': []}]
        result = self.acquisition(provider).acquire_mail([1, 2, 4])
        self.assertEqual(2, result['receipt']['warehouse'])
        self.assertEqual(1200, self.store.orders(self.task)[0]['amount_minor'])

    def test_mismatched_receipt_preserves_provider_order_id(self):
        def provider(r):
            return [self.offer('PT', 200)] if r['action'] == 'phoneOffers' else self.phone(country='US')
        with self.assertRaisesRegex(ResourceError, 'phone_receipt_mismatch'):
            self.acquisition(provider).acquire_phone([self.selection('PT')])
        row = self.store.orders(self.task)[0]
        self.assertEqual('needs_review', row['state'])
        self.assertEqual('original-order', row['provider_order_id'])


if __name__ == '__main__':
    unittest.main()
