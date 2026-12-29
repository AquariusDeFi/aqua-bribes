from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings

from aquarius_bribes.bribes.models import AggregatedByAssetBribe, MarketKey
from aquarius_bribes.rewards import eligibility, tasks
from aquarius_bribes.rewards.models import (
    AssetHolderBalanceSnapshot,
    ContractDelegationSnapshot,
    DailyVoteSource,
    Payout,
    VoteSnapshot,
)
from aquarius_bribes.rewards.test_contract_delegation import (
    AT,
    INCOMING,
    ISSUER,
    LOCKER,
    OWN,
    PASSPHRASE,
    PROXY,
    A,
    B,
    C,
    envelope,
)


@override_settings(
    CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=False, CONTRACT_DELEGATION_UPVOTE_PROXY=PROXY,
    CONTRACT_DELEGATION_LOCKER=LOCKER, STELLAR_PASSPHRASE=PASSPHRASE,
    DELEGATABLE_ASSETS=[(OWN, INCOMING)], VOTING_TRACKER_URL='https://tracker.invalid',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class RewardPeriodTests(TestCase):
    def setUp(self):
        self.now = self.mock('django.utils.timezone.now', return_value=AT)
        self.mock('aquarius_bribes.rewards.tasks.SecuredWallet')
        self.server = self.mock('aquarius_bribes.rewards.reward_payer.get_horizon').return_value
        self.submit = self.server.submit_transaction
        self.submit.side_effect = lambda tx: {'successful': True, 'hash': tx.hash_hex()}
        self.build = self.mock('aquarius_bribes.rewards.reward_payer.RewardPayer._build_transaction')
        self.build.side_effect = lambda page: Mock(hash_hex=Mock(return_value=f'{page[0].bribe_id:064x}'))
        self.bribes = []
        for market, code in [(A, 'AAA'), (C, 'BBB')]:
            self.bribes.append(AggregatedByAssetBribe.objects.create(
                market_key=MarketKey.objects.create(market_key=market), asset_code=code, asset_issuer=ISSUER,
                start_at=AT - timedelta(days=1), stop_at=AT + timedelta(days=6), total_reward_amount=100,
            ))

    def mock(self, name, **kwargs):
        patcher = patch(name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def load(self, contract=False, empty=False):
        if contract:
            value = envelope()
            ContractDelegationSnapshot.objects.create(day=AT.date(), source_id=value['id'], payload=value['payload'])
        votes = [{'voting_account': B, 'votes_value': '3', 'asset_votes': [
            {'asset': f'dICE:{ISSUER}', 'votes_value': '3'},
        ]}]
        with (
            patch.object(tasks, 'task_make_claims_snapshot'),
            patch.object(tasks.VotesLoader, '_get_page', side_effect=[votes, [], votes, []]),
        ):
            tasks.task_load_votes.run(AT)
        holder = {'account_id': A if contract else B, 'balances': [
            {'asset_code': code, 'asset_issuer': ISSUER, 'balance': '0'} for code in ('AAA', 'BBB')
        ]}
        pages = [[], []] if empty else [[holder], [], [holder], []]
        with patch.object(tasks.TrusteesLoader, '_get_page', side_effect=pages):
            tasks.task_make_trustees_snapshot.run(AT)

    def pay(self):
        tasks.task_pay_rewards.run()

    def results(self):
        return list(Payout.objects.order_by('asset_code').values_list(
            'asset_code', 'vote_snapshot__voting_account', 'reward_amount', 'status',
        ))

    def check_recovery(self, contract):
        self.load(contract)
        # Run the same day cleanly first, retaining only the result for comparison.
        with transaction.atomic():
            self.pay()
            clean = self.results()
            transaction.set_rollback(True)
        self.build.reset_mock()
        self.submit.reset_mock()
        read = eligibility.get_asset_holders
        for fail_at in (1, 2):
            for _ in range(2):
                calls = []

                def fail(*args, calls=calls, fail_at=fail_at):
                    calls.append(args[0])
                    if len(calls) == fail_at:
                        raise RuntimeError('missing holder input')
                    return read(*args)

                with patch.object(eligibility, 'get_asset_holders', side_effect=fail):
                    with self.assertRaisesRegex(RuntimeError, 'missing holder'):
                        self.pay()
                self.build.assert_not_called()
                self.submit.assert_not_called()
                self.assertEqual(self.results(), [])
        self.now.return_value = AT + timedelta(days=1)
        for _ in range(2):
            tasks.task_pay_rewards.run(AT)
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.results(), clean)
        self.assertEqual(clean, [
            (code, A if contract else B, Decimal('14.2857142'), 'success') for code in ('AAA', 'BBB')
        ])

    def test_classic_recovery(self):
        self.check_recovery(False)

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=True)
    def test_contract_recovery(self):
        self.check_recovery(True)

    def blocked(self):
        before = self.submit.call_count
        with self.assertRaises(ValueError):
            self.pay()
        self.assertEqual(self.submit.call_count, before)

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=True)
    def test_contract_checkpoints_and_identity_required_with_existing_votes(self):
        self.load(True)
        source = ContractDelegationSnapshot.objects.all()
        source.update(votes_loaded=False)
        self.blocked()
        source.update(votes_loaded=True, loaded_markets=[A])
        self.blocked()
        source.update(loaded_markets=sorted([A, C]), payload={})
        self.blocked()

    def test_unverified_zero_or_changed_day_blocks_replay(self):
        self.load()
        DailyVoteSource.objects.update(classic_loaded=False)
        self.blocked()
        DailyVoteSource.objects.update(classic_loaded=True)
        bribe = self.bribes[1]
        bribe.stop_at = AT - timedelta(minutes=5)
        bribe.save()
        self.blocked()
        bribe.stop_at = AT + timedelta(days=6)
        bribe.save()
        VoteSnapshot.objects.filter(market_key=C).delete()
        self.blocked()

    def test_missing_holders_block_both_markets(self):
        self.load()
        AssetHolderBalanceSnapshot.objects.filter(asset_code='BBB').delete()
        self.blocked()

    def test_verified_empty_is_valid(self):
        self.load(empty=True)
        self.pay()
        self.submit.assert_not_called()

    def test_zero_reward_does_not_divide_or_block_other_market(self):
        self.bribes[1].total_reward_amount = 0
        self.bribes[1].save()
        self.load()
        self.pay()
        self.assertEqual(self.results(), [('AAA', B, Decimal('14.2857142'), 'success')])

    def test_interrupted_submit_requires_matching_hash_before_resuming_day(self):
        self.load()
        submit = self.submit.side_effect
        self.submit.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.pay()
        attempt = Payout.objects.get()
        self.assertEqual(attempt.status, Payout.STATUS_FAILED)
        self.submit.side_effect = submit
        lookup = self.server.transactions.return_value.transaction.return_value.call
        self.now.return_value = AT + timedelta(minutes=10)
        for answer in ({}, {'successful': False, 'hash': 'wrong'}):
            lookup.return_value = answer
            self.blocked()
        lookup.return_value = {'successful': True, 'hash': attempt.stellar_transaction_id}
        self.pay()
        self.pay()
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(len(self.results()), 2)

    def test_second_amount_failure_never_builds_first_page(self):
        self.load()
        original = tasks.RewardPayer.prepare

        def prepare(payer, votes, total):
            if payer.bribe.asset_code == 'BBB':
                raise ArithmeticError
            return original(payer, votes, total)

        with patch.object(tasks.RewardPayer, 'prepare', prepare), self.assertRaises(ArithmeticError):
            self.pay()
        self.build.assert_not_called()
        self.assertFalse(DailyVoteSource.objects.get().payout_plan)

    def test_partial_execution_rechecks_day_then_only_pays_missing_batch(self):
        self.load()
        build = self.build.side_effect
        self.build.side_effect = [build([Payout(bribe=self.bribes[0])]), RuntimeError('pre-submit')]
        self.pay()
        self.assertEqual(self.submit.call_count, 1)
        self.build.side_effect = build
        with self.assertRaises(ValueError):
            tasks.task_pay_rewards.run(AT, reward_period=timedelta(hours=1))
        with patch.object(eligibility, 'get_asset_holders', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.pay()
        self.assertEqual(self.submit.call_count, 1)
        self.pay()
        self.pay()
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(list(Payout.objects.filter(status='success').order_by('asset_code').values_list(
            'asset_code', flat=True,
        )), ['AAA', 'BBB'])

    def test_legacy_payment_without_plan_blocks_replay(self):
        self.load()
        Payout.objects.create(
            bribe=self.bribes[0], vote_snapshot=VoteSnapshot.objects.get(market_key=A),
            asset_code='AAA', asset_issuer=ISSUER, stellar_transaction_id='a' * 64, reward_amount=1,
        )
        self.blocked()

    def test_missing_holder_checkpoint_even_with_rows(self):
        from aquarius_bribes.rewards.models import HolderCoverage

        self.load()
        HolderCoverage.objects.filter(asset_code='BBB').delete()
        self.blocked()
        self.blocked()

    def test_verified_empty_vote_market(self):
        with (
            patch.object(tasks, 'task_make_claims_snapshot'),
            patch.object(tasks.VotesLoader, '_get_page', side_effect=[[], []]),
            patch.object(tasks.TrusteesLoader, '_get_page', side_effect=[[], []]),
        ):
            tasks.task_load_votes.run(AT)
            tasks.task_make_trustees_snapshot.run(AT)
        self.pay()
        self.assertEqual(len(DailyVoteSource.objects.get().payout_plan['bribes']), 2)
        self.submit.assert_not_called()

    def test_second_payment_history_failure_stops_before_first_build(self):
        self.load()
        original = tasks.RewardPayer._clean_rewards

        def read(payer, votes):
            if payer.bribe.asset_code == 'BBB':
                raise RuntimeError('missing payment history')
            return original(payer, votes)

        with patch.object(tasks.RewardPayer, '_clean_rewards', read), self.assertRaises(RuntimeError):
            self.pay()
        self.build.assert_not_called()

    def test_bad_second_memo_stops_before_build(self):
        self.load()
        MarketKey.objects.filter(pk=C).update(raw_asset1='broken', raw_asset2='native')
        self.blocked()
        self.build.assert_not_called()

    def test_duplicate_active_incentive_is_not_a_second_obligation(self):
        duplicate = self.bribes[1]
        duplicate.pk = None
        duplicate.save()
        self.load()
        self.blocked()
        self.blocked()
        self.build.assert_not_called()

    def test_wrong_asset_and_duplicate_claim_never_complete_classic_day(self):
        from aquarius_bribes.rewards.models import ClaimableBalance

        claim = {
            'id': '0' * 72, 'asset': f'upvoteICE:{ISSUER}', 'amount': '1', 'sponsor': A,
            'last_modified_time': AT, 'last_modified_ledger': 1, 'paging_token': '1',
            'claimants': [{'destination': B, 'predicate': {'unconditional': True}}],
        }
        for change in ({'asset': f'dICE:{ISSUER}', 'id': '1' * 72}, {}):
            second = {**claim, 'paging_token': '2', **change}
            with (
                patch.object(tasks.ClaimLoader, '_get_page', side_effect=[[claim], [second], [], []]),
                patch.object(tasks.VotesLoader, '_get_page', return_value=[]),
                self.assertRaises(ValueError),
            ):
                tasks.task_load_votes.run(AT)
            self.assertFalse(ClaimableBalance.objects.exists())
            self.assertFalse(DailyVoteSource.objects.exists())
            self.pay()
            self.submit.assert_not_called()

    def test_bad_sequence_alone_cannot_resolve_submission(self):
        from stellar_sdk.exceptions import BadRequestError

        self.load()
        error = BadRequestError.__new__(BadRequestError)
        error.status = 400
        error.extras = {'result_codes': {'transaction': 'tx_bad_seq'}}
        self.submit.side_effect = error
        self.pay()
        self.blocked()
        self.assertEqual(self.submit.call_count, 1)


class PayoutExecutionTests(TransactionTestCase):
    def test_expired_cache_lease_does_not_allow_two_submissions(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        from aquarius_bribes.rewards.period import payout_digest

        market = MarketKey.objects.create(market_key=A)
        bribe = AggregatedByAssetBribe.objects.create(market_key=market, asset_code='XLM', asset_issuer='')
        vote = VoteSnapshot.objects.create(snapshot_time=AT.date(), market_key=market, voting_account=B, votes_value=1)
        payer = tasks.RewardPayer(bribe, Mock(), bribe.asset, Decimal(1))
        batch = payer.prepare([vote], Decimal(1))
        DailyVoteSource.objects.create(
            day=AT.date(), contract=False, classic_loaded=True, vote_digest='a' * 64,
            payout_plan={'votes': 'a' * 64, 'bribes': {str(bribe.pk): payout_digest(bribe, batch)}},
        )
        ready = Barrier(2)
        server = Mock()

        def submit(tx):
            return {'successful': True, 'hash': tx.hash_hex()}

        server.submit_transaction.side_effect = submit

        def worker(n):
            try:
                local = tasks.RewardPayer(bribe, Mock(), bribe.asset, Decimal(1))
                local.server = server

                def build(page):
                    ready.wait(timeout=10)
                    return Mock(hash_hex=Mock(return_value=f'{n:064x}'))

                local._build_transaction = build
                payouts = local.prepare([vote], Decimal(1))
                unpaid = local.pending(payouts, AT.date())
                return local.pay_reward(payouts, unpaid, day=AT.date())
            except ValueError as exc:
                if 'unresolved payout' not in str(exc) and 'concurrent payout' not in str(exc):
                    raise
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(worker, (1, 2)), [True, False])
        server.submit_transaction.assert_called_once()
        self.assertEqual(Payout.objects.get().status, Payout.STATUS_SUCCESS)

    def test_payout_http_client_never_retries_post(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Thread

        seen = []

        class Gateway(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                seen.append(self.path)
                self.send_response(504)
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(('127.0.0.1', 0), Gateway) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                payer = tasks.RewardPayer(Mock(), Mock(), Mock(), Decimal(1))
                client = payer.server._client
                client.post(f'http://127.0.0.1:{server.server_port}/transactions', data={'tx': 'offline'})
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(seen, ['/transactions'])
