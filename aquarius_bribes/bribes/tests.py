from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings, tag
from django.utils import timezone

from rest_framework.test import APIClient

import requests
from constance import config
from stellar_sdk import Account, Asset, Claimant, ClaimPredicate, Keypair, Server, TextMemo, TransactionBuilder

from aquarius_bribes.bribes.loader import BribesLoader
from aquarius_bribes.bribes.models import AggregatedByAssetBribe, Bribe, MarketKey
from aquarius_bribes.bribes.tasks import task_aggregate_bribes, task_claim_bribes, task_return_bribes

random_asset_issuer = Keypair.random()
bribe_wallet = Keypair.random()


@override_settings(
    REWARD_ASSET_CODE='ZZZ', REWARD_ASSET_ISSUER=random_asset_issuer.public_key,
    BRIBE_WALLET_ADDRESS=bribe_wallet.public_key, BRIBE_WALLET_SIGNER=bribe_wallet.secret,
)
@tag('stellar_testnet')
class BribesTests(TestCase):
    def _create_account(self, account):
        # Fund new wallet
        response = requests.get('https://friendbot.stellar.org/?addr={}'.format(account))
        return response

    def _get_builder(self, source):
        account_info = self._load_or_create_account(source.public_key)
        base_fee = settings.BASE_FEE
        builder = TransactionBuilder(
            source_account=account_info,
            network_passphrase=settings.STELLAR_PASSPHRASE,
            base_fee=base_fee,
        )
        return builder

    def _trust_asset(self, account, asset, builder=None):
        if builder is None:
            builder = self._get_builder(account)

        builder.append_change_trust_op(
            asset=asset, source=account.public_key,
        )

        return builder

    def _payment(self, source, destination, asset, amount, builder=None):
        if builder is None:
            builder = self._get_builder(source)

        builder.append_payment_op(
            destination=destination.public_key,
            asset=asset,
            source=source.public_key,
            amount=Decimal(amount),
        )

        return builder

    def _send_claim(self, source, claimants, asset, amount, builder=None):
        if builder is None:
            builder = self._get_builder(source)

        builder.append_create_claimable_balance_op(
            claimants=claimants,
            asset=asset,
            source=source.public_key,
            amount=Decimal(amount),
        )

        return builder

    def _prepare_orderbook(self, amount, price):
        builder = self._get_builder(random_asset_issuer)

        selling = Asset(code=settings.REWARD_ASSET_CODE, issuer=settings.REWARD_ASSET_ISSUER)
        builder.append_manage_buy_offer_op(
            selling=selling,
            buying=self.asset_xxx,
            amount=amount,
            price=price,
        )
        transaction_envelope = builder.build()
        transaction_envelope.sign(random_asset_issuer.secret)
        return self.server.submit_transaction(transaction_envelope)

    def _load_or_create_account(self, account):
        try:
            account_info = self.server.load_account(account)
        except Exception:
            self._create_account(account)
            account_info = self._load_or_create_account(account)

        return account_info

    def setUp(self):
        self.server = Server(settings.HORIZON_URL)
        self.bribe_wallet = Keypair.random()
        wallet_settings = override_settings(
            BRIBE_WALLET_ADDRESS=self.bribe_wallet.public_key,
            BRIBE_WALLET_SIGNER=self.bribe_wallet.secret,
        )
        wallet_settings.enable()
        self.addCleanup(wallet_settings.disable)
        self.account_1 = Keypair.random()
        self.default_market_key = Keypair.random()
        self.asset_xxx_issuer = Keypair.random()
        self.reward_asset = Asset(code=settings.REWARD_ASSET_CODE, issuer=settings.REWARD_ASSET_ISSUER)

        self.asset_xxx = Asset(code='XXX', issuer=self.asset_xxx_issuer.public_key)
        self._load_or_create_account(self.asset_xxx_issuer.public_key)
        self._load_or_create_account(random_asset_issuer.public_key)

        self._load_or_create_account(self.bribe_wallet.public_key)
        self._load_or_create_account(self.account_1.public_key)

        builder = self._get_builder(self.asset_xxx_issuer)
        builder = self._trust_asset(self.account_1, self.asset_xxx, builder=builder)
        builder = self._trust_asset(self.bribe_wallet, self.reward_asset, builder=builder)
        builder = self._trust_asset(random_asset_issuer, self.asset_xxx, builder=builder)
        builder = self._payment(self.asset_xxx_issuer, self.account_1, self.asset_xxx, amount=1000, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.asset_xxx_issuer.secret)
        transaction_envelope.sign(self.account_1.secret)
        transaction_envelope.sign(self.bribe_wallet.secret)
        transaction_envelope.sign(random_asset_issuer.secret)

        self.server.submit_transaction(transaction_envelope)

    def test_bribe_claim_without_path(self):
        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        builder = self._get_builder(self.account_1)

        claim_after = timezone.now() + timedelta(seconds=1)
        claim_after_timestamp = int(claim_after.strftime("%s"))
        claimants = [
            Claimant(
                destination=self.bribe_wallet.public_key,
                predicate=ClaimPredicate.predicate_not(
                    ClaimPredicate.predicate_before_absolute_time(claim_after_timestamp)
                ),
            ),
            Claimant(
                destination=self.default_market_key.public_key,
                predicate=ClaimPredicate.predicate_not(ClaimPredicate.predicate_unconditional()),
            )
        ]
        builder = self._send_claim(self.account_1, claimants, self.asset_xxx, amount=100, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.account_1.secret)
        self.server.submit_transaction(transaction_envelope)

        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        self.assertEqual(Bribe.objects.count(), 1)
        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_PENDING)
        start_at = timezone.now()
        start_at = claim_after + timedelta(days=8 - claim_after.isoweekday())
        start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(Bribe.objects.first().start_at, start_at)

        task_claim_bribes()

        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_NO_PATH_FOR_CONVERSION)

    def test_bribe_claim_without_path_and_return(self):
        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        builder = self._get_builder(self.account_1)

        claim_after = timezone.now() + timedelta(seconds=1)
        claim_after_timestamp = int(claim_after.strftime("%s"))
        claimants = [
            Claimant(
                destination=self.bribe_wallet.public_key,
                predicate=ClaimPredicate.predicate_not(
                    ClaimPredicate.predicate_before_absolute_time(claim_after_timestamp)
                ),
            ),
            Claimant(
                destination=self.default_market_key.public_key,
                predicate=ClaimPredicate.predicate_not(ClaimPredicate.predicate_unconditional()),
            )
        ]
        builder = self._send_claim(self.account_1, claimants, self.asset_xxx, amount=100, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.account_1.secret)
        response = self.server.submit_transaction(transaction_envelope)
        self.assertEqual(response['successful'], True)

        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        self.assertEqual(Bribe.objects.count(), 1)
        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_PENDING)
        start_at = timezone.now()
        start_at = claim_after + timedelta(days=8 - claim_after.isoweekday())
        start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(Bribe.objects.first().start_at, start_at)

        task_claim_bribes()

        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_NO_PATH_FOR_CONVERSION)

        task_return_bribes()

        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_RETURNED)

        claims = self.server.claimable_balances().for_claimant(
            self.bribe_wallet.public_key,
        ).for_sponsor(self.account_1.public_key).limit(100).order(
            desc=False,
        ).call()['_embedded']['records']

        self.assertEqual(len(claims), 0)

    def test_correct_bribe_parsing(self):
        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        builder = self._get_builder(self.account_1)

        claim_after = timezone.now() + timedelta(days=7)
        # claim_after = timezone.now() + timedelta(minutes=1)
        claim_after_timestamp = int(claim_after.strftime("%s"))
        claimants = [
            Claimant(
                destination=self.bribe_wallet.public_key,
                predicate=ClaimPredicate.predicate_not(
                    ClaimPredicate.predicate_before_absolute_time(claim_after_timestamp)
                ),
            ),
            Claimant(
                destination=self.default_market_key.public_key,
                predicate=ClaimPredicate.predicate_not(ClaimPredicate.predicate_unconditional()),
            )
        ]
        builder = self._send_claim(self.account_1, claimants, self.asset_xxx, amount=100, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.account_1.secret)
        response = self.server.submit_transaction(transaction_envelope)
        self.assertEqual(response['successful'], True)

        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        self.assertEqual(Bribe.objects.count(), 1)
        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_PENDING)
        start_at = timezone.now()
        start_at = claim_after + timedelta(days=8 - claim_after.isoweekday())
        start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(Bribe.objects.first().start_at, start_at)

    def test_bribe_claim_with_path(self):
        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        builder = self._get_builder(self.account_1)

        claim_after = timezone.now() + timedelta(microseconds=1)
        claim_after_timestamp = int(claim_after.strftime("%s"))
        claimants = [
            Claimant(
                destination=self.bribe_wallet.public_key,
                predicate=ClaimPredicate.predicate_not(
                    ClaimPredicate.predicate_before_absolute_time(claim_after_timestamp)
                ),
            ),
            Claimant(
                destination=self.default_market_key.public_key,
                predicate=ClaimPredicate.predicate_not(ClaimPredicate.predicate_unconditional()),
            )
        ]
        builder = self._send_claim(self.account_1, claimants, self.asset_xxx, amount=100, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.account_1.secret)
        response = self.server.submit_transaction(transaction_envelope)
        self.assertEqual(response['successful'], True)

        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        self.assertEqual(Bribe.objects.count(), 1)
        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_PENDING)
        start_at = timezone.now()
        start_at = claim_after + timedelta(days=8 - claim_after.isoweekday())
        start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(Bribe.objects.first().start_at, start_at)

        config.CONVERTATION_AMOUNT = Decimal(1)
        self._prepare_orderbook(Decimal('100'), Decimal('0.33'))

        task_claim_bribes()

        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_ACTIVE)
        self.assertEqual(Bribe.objects.first().amount_for_bribes, Decimal('96.9696969'))
        self.assertEqual(Bribe.objects.first().amount_aqua, config.CONVERTATION_AMOUNT)

    def test_bribe_aggregation(self):
        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        builder = self._get_builder(self.account_1)

        claim_after = timezone.now() + timedelta(microseconds=1)
        claim_after_timestamp = int(claim_after.strftime("%s"))
        claimants = [
            Claimant(
                destination=self.bribe_wallet.public_key,
                predicate=ClaimPredicate.predicate_not(
                    ClaimPredicate.predicate_before_absolute_time(claim_after_timestamp)
                ),
            ),
            Claimant(
                destination=self.default_market_key.public_key,
                predicate=ClaimPredicate.predicate_not(ClaimPredicate.predicate_unconditional()),
            )
        ]
        builder = self._send_claim(self.account_1, claimants, self.asset_xxx, amount=100, builder=builder)
        builder = self._send_claim(self.account_1, claimants, self.asset_xxx, amount=100, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.account_1.secret)
        response = self.server.submit_transaction(transaction_envelope)
        self.assertEqual(response['successful'], True)

        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        self.assertEqual(Bribe.objects.count(), 2)
        self.assertEqual(list(Bribe.objects.values_list('status', flat=True).distinct()), [Bribe.STATUS_PENDING, ])
        start_at = timezone.now()
        start_at = claim_after + timedelta(days=8 - claim_after.isoweekday())
        start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(Bribe.objects.first().start_at, start_at)

        config.CONVERTATION_AMOUNT = Decimal(1)
        self._prepare_orderbook(Decimal('100'), Decimal('0.33'))

        task_claim_bribes()

        self.assertEqual(list(Bribe.objects.values_list('status', flat=True).distinct()), [Bribe.STATUS_ACTIVE, ])
        self.assertEqual(
            list(Bribe.objects.values_list('amount_for_bribes', flat=True).distinct()),
            [Decimal('96.9696969'), ],
        )
        self.assertEqual(
            list(Bribe.objects.values_list('amount_aqua', flat=True).distinct()),
            [config.CONVERTATION_AMOUNT, ],
        )

        task_aggregate_bribes()

        self.assertEqual(AggregatedByAssetBribe.objects.count(), 2)
        self.assertEqual(
            AggregatedByAssetBribe.objects.filter(
                asset_code=self.asset_xxx.code
            ).first().total_reward_amount, Decimal('96.9696969') * 2,
        )
        self.assertEqual(
            AggregatedByAssetBribe.objects.filter(
                asset_code=self.reward_asset.code
            ).first().total_reward_amount, config.CONVERTATION_AMOUNT * 2,
        )

    def test_bribe_with_reward_asset_claim_with_path(self):
        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        builder = self._get_builder(self.account_1)

        claim_after = timezone.now() + timedelta(microseconds=1)
        claim_after_timestamp = int(claim_after.strftime("%s"))
        claimants = [
            Claimant(
                destination=self.bribe_wallet.public_key,
                predicate=ClaimPredicate.predicate_not(
                    ClaimPredicate.predicate_before_absolute_time(claim_after_timestamp)
                ),
            ),
            Claimant(
                destination=self.default_market_key.public_key,
                predicate=ClaimPredicate.predicate_not(ClaimPredicate.predicate_unconditional()),
            )
        ]
        builder = self._trust_asset(self.account_1, self.reward_asset, builder=builder)
        builder = self._payment(random_asset_issuer, self.account_1, self.reward_asset, amount=10000, builder=builder)
        builder = self._send_claim(self.account_1, claimants, self.reward_asset, amount=100, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.account_1.secret)
        transaction_envelope.sign(random_asset_issuer.secret)
        response = self.server.submit_transaction(transaction_envelope)
        self.assertEqual(response['successful'], True)

        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        self.assertEqual(Bribe.objects.count(), 1)
        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_PENDING)
        start_at = timezone.now()
        start_at = claim_after + timedelta(days=8 - claim_after.isoweekday())
        start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(Bribe.objects.first().start_at, start_at)

        config.CONVERTATION_AMOUNT = Decimal(1)
        self._prepare_orderbook(Decimal('100'), Decimal('0.33'))

        task_claim_bribes()

        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_ACTIVE)
        self.assertEqual(Bribe.objects.first().amount_for_bribes, Decimal('99'))
        self.assertEqual(Bribe.objects.first().amount_aqua, config.CONVERTATION_AMOUNT)

    def test_bribe_with_native_asset_claim_with_path(self):
        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        builder = self._get_builder(self.account_1)

        claim_after = timezone.now() + timedelta(microseconds=1)
        claim_after_timestamp = int(claim_after.strftime("%s"))
        claimants = [
            Claimant(
                destination=self.bribe_wallet.public_key,
                predicate=ClaimPredicate.predicate_not(
                    ClaimPredicate.predicate_before_absolute_time(claim_after_timestamp)
                ),
            ),
            Claimant(
                destination=self.default_market_key.public_key,
                predicate=ClaimPredicate.predicate_not(ClaimPredicate.predicate_unconditional()),
            )
        ]
        self.asset_xxx = Asset.native()
        builder = self._send_claim(self.account_1, claimants, self.asset_xxx, amount=100, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.account_1.secret)
        response = self.server.submit_transaction(transaction_envelope)
        self.assertEqual(response['successful'], True)

        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        self.assertEqual(Bribe.objects.count(), 1)
        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_PENDING)
        self.assertEqual(Bribe.objects.first().asset, self.asset_xxx)
        start_at = timezone.now()
        start_at = claim_after + timedelta(days=8 - claim_after.isoweekday())
        start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(Bribe.objects.first().start_at, start_at)

        config.CONVERTATION_AMOUNT = Decimal(1)
        self._prepare_orderbook(Decimal('100'), Decimal('0.33'))

        task_claim_bribes()

        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_ACTIVE)
        self.assertEqual(Bribe.objects.first().amount_for_bribes, Decimal('96.9696969'))
        self.assertEqual(Bribe.objects.first().amount_aqua, config.CONVERTATION_AMOUNT)

    def _test_bribe_claim_bad_seq(self):
        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        builder = self._get_builder(self.account_1)

        claim_after = timezone.now() + timedelta(microseconds=1)
        claim_after_timestamp = int(claim_after.strftime("%s"))
        claimants = [
            Claimant(
                destination=self.bribe_wallet.public_key,
                predicate=ClaimPredicate.predicate_not(
                    ClaimPredicate.predicate_before_absolute_time(claim_after_timestamp)
                ),
            ),
            Claimant(
                destination=self.default_market_key.public_key,
                predicate=ClaimPredicate.predicate_not(ClaimPredicate.predicate_unconditional()),
            )
        ]
        builder = self._trust_asset(self.account_1, self.reward_asset, builder=builder)
        builder = self._payment(random_asset_issuer, self.account_1, self.reward_asset, amount=10000, builder=builder)
        builder = self._send_claim(self.account_1, claimants, self.reward_asset, amount=100, builder=builder)
        transaction_envelope = builder.build()
        transaction_envelope.sign(self.account_1.secret)
        transaction_envelope.sign(random_asset_issuer.secret)
        response = self.server.submit_transaction(transaction_envelope)
        self.assertEqual(response['successful'], True)

        loader = BribesLoader(self.bribe_wallet.public_key, self.bribe_wallet.secret)
        loader.load_bribes()

        self.assertEqual(Bribe.objects.count(), 1)
        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_PENDING)
        start_at = timezone.now()
        start_at = claim_after + timedelta(days=8 - claim_after.isoweekday())
        start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(Bribe.objects.first().start_at, start_at)

        config.CONVERTATION_AMOUNT = Decimal(1)
        self._prepare_orderbook(Decimal('100'), Decimal('0.33'))

        with patch(
            'stellar_sdk.server.Server.load_account',
            new=MagicMock(return_value=Account(account=self.bribe_wallet.public_key, sequence=0))
        ):
            task_claim_bribes()

        self.assertEqual(Bribe.objects.first().status, Bribe.STATUS_PENDING)


AGGREGATION_REWARD_ISSUER = Keypair.random().public_key


@override_settings(REWARD_ASSET_CODE='AQUA', REWARD_ASSET_ISSUER=AGGREGATION_REWARD_ISSUER)
class AggregateBribesTests(TestCase):
    def setUp(self):
        self.start_at = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=7)
        self.stop_at = self.start_at + Bribe.DEFAULT_DURATION
        self.market_1 = MarketKey.objects.create(market_key=Keypair.random().public_key)
        self.market_2 = MarketKey.objects.create(market_key=Keypair.random().public_key)
        self.xxx_issuer = Keypair.random().public_key

    def _create_bribe(self, market_key, asset_code, asset_issuer, amount_for_bribes, amount_aqua):
        balance_id = Keypair.random().public_key
        return Bribe.objects.create(
            status=Bribe.STATUS_ACTIVE,
            market_key=market_key,
            sponsor=Keypair.random().public_key,
            amount=amount_for_bribes,
            asset_code=asset_code,
            asset_issuer=asset_issuer,
            amount_for_bribes=amount_for_bribes,
            amount_aqua=amount_aqua,
            claimable_balance_id=balance_id,
            paging_token=balance_id,
            start_at=self.start_at,
            stop_at=self.stop_at,
        )

    def _totals(self):
        rows = AggregatedByAssetBribe.objects.filter(start_at=self.start_at, stop_at=self.stop_at)
        return sorted(
            (row.market_key_id, row.asset_code, row.asset_issuer, row.total_reward_amount) for row in rows
        )

    def test_second_run_for_the_same_week_keeps_one_row_per_key(self):
        self._create_bribe(self.market_1, 'AQUA', AGGREGATION_REWARD_ISSUER, Decimal('99'), Decimal('1'))
        self._create_bribe(self.market_1, 'XXX', self.xxx_issuer, Decimal('50'), Decimal('5'))
        self._create_bribe(self.market_2, 'XXX', self.xxx_issuer, Decimal('30'), Decimal('3'))
        expected = sorted([
            (self.market_1.market_key, 'AQUA', AGGREGATION_REWARD_ISSUER, Decimal('105')),
            (self.market_1.market_key, 'XXX', self.xxx_issuer, Decimal('50')),
            (self.market_2.market_key, 'AQUA', AGGREGATION_REWARD_ISSUER, Decimal('3')),
            (self.market_2.market_key, 'XXX', self.xxx_issuer, Decimal('30')),
        ])

        task_aggregate_bribes(self.start_at, self.stop_at)
        self.assertEqual(self._totals(), expected)
        first_run_pks = set(AggregatedByAssetBribe.objects.values_list('pk', flat=True))

        task_aggregate_bribes(self.start_at, self.stop_at)

        self.assertEqual(self._totals(), expected)
        self.assertEqual(set(AggregatedByAssetBribe.objects.values_list('pk', flat=True)), first_run_pks)

    def test_second_run_updates_the_total_in_place(self):
        self._create_bribe(self.market_1, 'XXX', self.xxx_issuer, Decimal('50'), Decimal('5'))
        self._create_bribe(self.market_2, 'XXX', self.xxx_issuer, Decimal('30'), Decimal('3'))
        task_aggregate_bribes(self.start_at, self.stop_at)
        row = AggregatedByAssetBribe.objects.get(market_key=self.market_1, asset_code='XXX')
        row.aqua_total_reward_amount_equivalent = Decimal('5')
        row.save()
        aqua_row_pk = AggregatedByAssetBribe.objects.get(market_key=self.market_1, asset_code='AQUA').pk

        self._create_bribe(self.market_1, 'XXX', self.xxx_issuer, Decimal('20'), Decimal('2'))
        task_aggregate_bribes(self.start_at, self.stop_at)

        self.assertEqual(AggregatedByAssetBribe.objects.count(), 4)
        updated = AggregatedByAssetBribe.objects.get(market_key=self.market_1, asset_code='XXX')
        self.assertEqual(updated.pk, row.pk)
        self.assertEqual(updated.total_reward_amount, Decimal('70'))
        self.assertEqual(updated.aqua_total_reward_amount_equivalent, Decimal('5'))
        updated_aqua = AggregatedByAssetBribe.objects.get(market_key=self.market_1, asset_code='AQUA')
        self.assertEqual(updated_aqua.pk, aqua_row_pk)
        self.assertEqual(updated_aqua.total_reward_amount, Decimal('7'))
        market_2_totals = AggregatedByAssetBribe.objects.filter(market_key=self.market_2).values_list(
            'asset_code', 'total_reward_amount',
        )
        self.assertEqual(sorted(market_2_totals), [('AQUA', Decimal('3')), ('XXX', Decimal('30'))])


class MarketKeyBribeListAPITests(TestCase):
    url = '/api/bribes/'

    def setUp(self):
        self.client = APIClient()

    def test_timestamp_returns_bribes_of_its_week(self):
        week_start = datetime(2026, 12, 7, tzinfo=dt_timezone.utc)
        market_key = MarketKey.objects.create(market_key=Keypair.random().public_key)
        AggregatedByAssetBribe.objects.create(
            market_key=market_key,
            asset_code='ZZZ',
            asset_issuer=random_asset_issuer.public_key,
            start_at=week_start,
            stop_at=week_start + Bribe.DEFAULT_DURATION,
            total_reward_amount=Decimal('70'),
            aqua_total_reward_amount_equivalent=Decimal('70'),
        )
        # Wednesday 2026-12-09 12:00 UTC falls into the week starting on Monday 2026-12-07.
        timestamp = int(datetime(2026, 12, 9, 12, tzinfo=dt_timezone.utc).timestamp())

        response = self.client.get(self.url, {'timestamp': timestamp})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item['market_key'] for item in response.json()['results']], [market_key.market_key],
        )

    def test_timestamp_whose_week_ends_after_year_9999_is_rejected(self):
        # 9999-12-31 23:59:59 UTC converts to a datetime, but its week does not fit in one.
        response = self.client.get(self.url, {'timestamp': 253402300799})

        self.assertEqual(response.status_code, 400)

    def test_timestamp_beyond_platform_time_range_is_rejected(self):
        response = self.client.get(self.url, {'timestamp': 100000000000000000})

        self.assertEqual(response.status_code, 400)

    def test_market_key_with_nul_character_is_rejected(self):
        response = self.client.get(self.url, {'market_key': '\x00'})

        self.assertEqual(response.status_code, 400)


class PayoutMemoTests(SimpleTestCase):
    """Payout memos must always be buildable: token `symbol()` is attacker-chosen."""

    CONTRACT = 'CCYPRFTJIIOLQUSQUPQKQJ36PELTK662G5NYAMUOFM6JM7HFOGL2WYQX'
    AQUA = 'AQUA:GAHPYWLK6YRN7CVYZOO4H3VDRZ7PVF5UJGLZCSPAEIKJE2XSWF5LAGER'

    def _market_key(self, raw_asset1, raw_asset2, label1='', label2=''):
        # The memo is derived from fields only — no database round trip needed.
        return MarketKey(
            market_key=Keypair.random().public_key,
            raw_asset1=raw_asset1,
            raw_asset2=raw_asset2,
            asset1_label=label1,
            asset2_label=label2,
        )

    def assert_memo_valid(self, market_key) -> str:
        memo = market_key.payout_memo
        # The SDK enforces the 28-byte limit; this is the check that used to fail.
        self.assertEqual(TextMemo(memo).memo_text.decode(), memo)
        self.assertLessEqual(len(memo.encode()), 28)
        return memo

    def test_multibyte_symbol_does_not_break_the_memo(self):
        """Eight emoji are 32 bytes: truncating by characters made this unbuildable."""
        market_key = self._market_key(self.CONTRACT, self.AQUA, label1='🚀' * 8)

        self.assertEqual(self.assert_memo_valid(market_key), 'Bribe: CCYP/AQUA')

    def test_long_symbol_is_truncated_to_the_label_slot(self):
        market_key = self._market_key(self.CONTRACT, self.AQUA, label1='VeryLongTokenSymbol')

        self.assertEqual(self.assert_memo_valid(market_key), 'Bribe: VeryLong/AQUA')

    def test_resolved_symbol_is_used_as_is(self):
        market_key = self._market_key(self.CONTRACT, self.AQUA, label1='SOR18Exp')

        self.assertEqual(self.assert_memo_valid(market_key), 'Bribe: SOR18Exp/AQUA')

    def test_unresolved_symbol_falls_back_to_the_contract_prefix(self):
        market_key = self._market_key(self.CONTRACT, self.AQUA)

        self.assertEqual(self.assert_memo_valid(market_key), 'Bribe: CCYP/AQUA')

    def test_two_soroban_tokens_fit_the_budget(self):
        market_key = self._market_key(
            self.CONTRACT,
            'CC52SIPHNMTBMHSBYTUI3R53PPMBGTEOJ566GFMSREBFA3KVJ4MY7OBT',
            label1='SOR18Exp',
            label2='yTIMEyTIMEyTIME',
        )

        self.assertEqual(self.assert_memo_valid(market_key), 'Bribe: SOR18Exp/yTIMEyTI')

    def test_classic_pair_memo_is_unchanged(self):
        market_key = self._market_key('native', self.AQUA)

        self.assertEqual(self.assert_memo_valid(market_key), 'Bribe: XLM/AQUA')

    def test_market_without_resolved_assets_falls_back_to_the_account_id(self):
        market_key = self._market_key('', '')

        memo = self.assert_memo_valid(market_key)
        self.assertTrue(memo.startswith('Bribe: {}...'.format(market_key.market_key[:4])))
