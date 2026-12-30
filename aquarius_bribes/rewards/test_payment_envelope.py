"""Check unsigned payout operations using isolated snapshots."""
from datetime import datetime, timedelta, timezone as tz
from decimal import Decimal
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone
from stellar_sdk import Account, Asset, ClaimPredicate, Keypair, Network, TransactionBuilder

from aquarius_bribes.bribes.models import AggregatedByAssetBribe, MarketKey
from aquarius_bribes.rewards.eligibility import get_payable_votes
from aquarius_bribes.rewards.models import ClaimableBalance, VoteSnapshot
from aquarius_bribes.rewards.reward_payer import RewardPayer
from aquarius_bribes.rewards.trustees_loader import TrusteesLoader
from aquarius_bribes.rewards.votes_loader import VotesLoader


class PaymentEnvelopeTests(TestCase):
    def setUp(self):
        self.payer = Keypair.random()
        self.aqua = Asset("AQUA", Keypair.random().public_key)
        self.market = MarketKey.objects.create(market_key=Keypair.random().public_key,
                                                raw_asset1="native", raw_asset2=f"AQUA:{self.aqua.issuer}")
        self.reward = AggregatedByAssetBribe.objects.create(market_key=self.market, asset_code="AQUA",
                                                             asset_issuer=self.aqua.issuer)
        self.day = timezone.localdate()

    def voter(self):
        account = Keypair.random().public_key
        line = dict(asset_code="AQUA", asset_issuer=self.aqua.issuer, balance="1.0000000",
                    is_authorized=True, is_authorized_to_maintain_liabilities=True)
        loader = TrusteesLoader(self.aqua)
        with patch.object(loader, "_get_page", side_effect=[[dict(account_id=account, balances=[line])], []]), \
                patch.object(loader, "save_last_event_id"):
            loader.make_balances_spanshot()
        return VoteSnapshot.objects.create(market_key=self.market, voting_account=account,
                                           snapshot_time=self.day, votes_value=Decimal(5))

    def transaction(self, votes, total):
        payer = RewardPayer(self.reward, self.payer, self.aqua, Decimal(10))
        payer.server = Mock()
        payer.server.load_account.return_value = Account(self.payer.public_key, 8)
        envelope = payer._build_transaction(payer._generate_payouts(list(votes), total))
        tx = TransactionBuilder.from_xdr(envelope.to_xdr(), Network.TESTNET_NETWORK_PASSPHRASE).transaction
        payer.server.submit_transaction.assert_not_called()
        return tx

    def payout(self):
        voter = self.voter()
        votes, total = get_payable_votes(self.reward, self.day, Decimal(10))
        return voter, self.transaction(votes, total)

    def test_seven_daily_mixed_votes_pay_both_owners_once(self):
        owner, delegate, marker = (Keypair.random().public_key for _ in range(3))
        direct, delegated = (Asset(code, self.aqua.issuer) for code in ("upvoteICE", "dICE"))
        any_time = ClaimPredicate.predicate_unconditional()
        never = ClaimPredicate.predicate_not(any_time)

        def balance(when, source, asset, amount, claimants):
            row = ClaimableBalance.objects.create(
                claimable_balance_id=Keypair.random().public_key, owner=source, sponsor=source,
                asset_code=asset.code, asset_issuer=asset.issuer, amount=amount, last_modified_ledger=1,
            )
            ClaimableBalance.objects.filter(pk=row.pk).update(loaded_at=when)
            for destination, predicate in claimants:
                row.claimants.create(destination=destination, raw_predicate=predicate.to_xdr_object().to_xdr())

        with self.settings(DELEGATABLE_ASSETS=[(direct, delegated)], DELEGATE_MARKER=marker):
            for offset in range(7):
                when = datetime(2027, 1, 4, 12, tzinfo=tz.utc) + timedelta(days=offset)
                # Vary the split daily to detect accidental reuse of yesterday's snapshot.
                share = offset + 1
                delegated_votes = 2 * share
                with self.subTest(day=when.date()):
                    balance(when, owner, direct, delegated_votes, [(delegate, never), (marker, never)])
                    balance(when, delegate, delegated, delegated_votes, [(self.market.pk, any_time)])
                    loader = VotesLoader(self.market.pk, when)
                    combined = {"voting_account": delegate, "votes_value": "20"}
                    with patch.object(loader, "_get_page", side_effect=[[combined], []]):
                        loader.load_votes()
                    holders = {("AQUA", self.aqua.issuer, when.date()): {owner, delegate}}
                    votes, total = get_payable_votes(self.reward, when.date(), Decimal(10), holders)
                    self.assertEqual(total, 20)
                    tx = self.transaction(votes, total)
                    self.assertCountEqual(
                        [(op.destination.account_id, op.asset, Decimal(op.amount)) for op in tx.operations],
                        [(owner, self.aqua, share), (delegate, self.aqua, 10 - share)],
                    )

    def test_payout_wire_memo_and_direct_recipient(self):
        voter, tx = self.payout()
        self.assertLessEqual(len(tx.memo.memo_text), 28)
        self.assertIn(b"XLM/AQUA", tx.memo.memo_text)
        op, = tx.operations
        self.assertEqual(op.destination.account_id, voter.voting_account)
        self.assertEqual((op.asset, Decimal(op.amount)), (self.aqua, Decimal(10)))

    def test_long_and_multibyte_market_labels_fit_the_wire_budget(self):
        self.market.raw_asset1 = "CCYPRFTJIIOLQUSQUPQKQJ36PELTK662G5NYAMUOFM6JM7HFOGL2WYQX"
        self.market.raw_asset2 = "CC52SIPHNMTBMHSBYTUI3R53PPMBGTEOJ566GFMSREBFA3KVJ4MY7OBT"
        self.market.asset1_label = "🚀" * 8
        self.market.asset2_label = "VeryLongTokenSymbol"
        _, tx = self.payout()
        self.assertTrue(tx.memo.memo_text.decode().strip())
        self.assertLessEqual(len(tx.memo.memo_text), 28)
