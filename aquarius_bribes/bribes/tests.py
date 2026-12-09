from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

import requests
from constance import config
from stellar_sdk import Account, Asset, Claimant, ClaimPredicate, Keypair, Server, TextMemo, TransactionBuilder
from stellar_sdk.operation import ChangeTrust, ClaimClaimableBalance, Payment

from aquarius_bribes.bribes.bribe_processor import BribeProcessor
from aquarius_bribes.bribes.loader import BribesLoader
from aquarius_bribes.bribes.models import AggregatedByAssetBribe, Bribe, MarketKey
from aquarius_bribes.bribes.tasks import task_aggregate_bribes, task_claim_bribes, task_return_bribes

random_asset_issuer = Keypair.random()
bribe_wallet = Keypair.random()


@override_settings(
    REWARD_ASSET_CODE='ZZZ', REWARD_ASSET_ISSUER=random_asset_issuer.public_key,
    BRIBE_WALLET_ADDRESS=bribe_wallet.public_key, BRIBE_WALLET_SIGNER=bribe_wallet.secret,
)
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


class BribeRefundTrustlineTests(SimpleTestCase):
    WALLET = Keypair.random().public_key
    SPONSOR = Keypair.random().public_key
    ASSET = Asset('XXX', Keypair.random().public_key)
    BALANCE_ID = '00000000' + '1f' * 32

    def setUp(self):
        horizon_patcher = patch('aquarius_bribes.bribes.bribe_processor.get_horizon')
        horizon_patcher.start()
        self.addCleanup(horizon_patcher.stop)

    def _refund_operations(self, asset, wallet_balances):
        processor = BribeProcessor(self.WALLET, 'unused signer', Asset('AQUA', Keypair.random().public_key))
        processor.get_account_info = MagicMock(return_value={'balances': wallet_balances})
        bribe = Bribe(
            asset_code=asset.code,
            asset_issuer=asset.issuer or '',
            sponsor=self.SPONSOR,
            amount=Decimal('100.0000000'),
            claimable_balance_id=self.BALANCE_ID,
        )
        builder = TransactionBuilder(
            source_account=Account(self.WALLET, 1),
            network_passphrase=settings.STELLAR_PASSPHRASE,
            base_fee=100,
        )
        return processor.claim_and_return(bribe, using_builder=builder).operations

    def test_refund_removes_trustline_it_opened(self):
        operations = self._refund_operations(self.ASSET, [{'asset_type': 'native', 'balance': '10.0000000'}])

        self.assertEqual(
            [type(operation) for operation in operations],
            [ChangeTrust, ClaimClaimableBalance, Payment, ChangeTrust],
        )
        self.assertEqual(operations[0].asset, self.ASSET)
        self.assertEqual(operations[3].asset, self.ASSET)
        self.assertEqual(Decimal(operations[3].limit), Decimal(0))

    def test_refund_keeps_existing_trustline(self):
        operations = self._refund_operations(self.ASSET, [{
            'asset_type': 'credit_alphanum4',
            'asset_code': self.ASSET.code,
            'asset_issuer': self.ASSET.issuer,
            'balance': '0.0000000',
        }])

        self.assertEqual([type(operation) for operation in operations], [ClaimClaimableBalance, Payment])

    def test_refund_of_native_bribe_has_no_trustline_operations(self):
        operations = self._refund_operations(Asset.native(), [{'asset_type': 'native', 'balance': '10.0000000'}])

        self.assertEqual([type(operation) for operation in operations], [ClaimClaimableBalance, Payment])
