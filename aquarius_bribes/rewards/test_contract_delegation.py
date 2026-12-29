import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase, override_settings

from stellar_sdk import Asset, Keypair, StrKey

from aquarius_bribes.bribes.models import MarketKey
from aquarius_bribes.rewards.contract_delegation import source_snapshot, validate_source
from aquarius_bribes.rewards.models import ContractDelegationSnapshot, VoteSnapshot
from aquarius_bribes.rewards.tasks import LOAD_VOTES_TASK_ACTIVE_KEY, task_load_votes
from aquarius_bribes.rewards.votes_loader import VotesLoader

AT = datetime(2026, 11, 13, 12, 7, 4, tzinfo=timezone.utc)
A, B, C = [Keypair.from_raw_ed25519_seed(bytes([n]) * 32).public_key for n in (41, 42, 43)]
ISSUER = Keypair.from_raw_ed25519_seed(b'\x44' * 32).public_key
PROXY = StrKey.encode_contract(b'\x01' * 32)
LOCKER = StrKey.encode_contract(b'\x02' * 32)
PASSPHRASE = 'Test SDF Network ; September 2015'
OWN, INCOMING = Asset('upvoteICE', ISSUER), Asset('dICE', ISSUER)


def envelope(donors=None, extra_delegate=None):
    payload = {
        'capability': 'aquarius.ice.vote_source_snapshot.v1', 'day': AT.date().isoformat(),
        'effective_timestamp': int(AT.timestamp()),
        'ledger': {'sequence': 100, 'hash': 'a' * 64, 'closed_at': int(AT.timestamp())},
        'configuration': {'network_id': hashlib.sha256(PASSPHRASE.encode()).hexdigest(),
                          'locker_contract_id': LOCKER, 'contracts': {'Upvote': PROXY}},
        'projection': {'complete': True, 'fresh': True, 'observed_ledger': 100},
        'weight_denominator': 156 * 604800,
        'sources': [],
        'delegates': {B: donors if donors is not None else [{'donor': A, 'weight': '1'}]},
    }
    if extra_delegate is not None:
        payload['delegates'][extra_delegate] = [{'donor': C, 'weight': '1'}]
    identity = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return {'id': identity, 'payload': payload}


@override_settings(  # noqa: S106 - ephemeral local fixture token.
    CONTRACT_DELEGATION_UPVOTE_PROXY=PROXY, CONTRACT_DELEGATION_LOCKER=LOCKER,
    STELLAR_PASSPHRASE=PASSPHRASE, DELEGATABLE_ASSETS=[(OWN, INCOMING)],
    VOTING_TRACKER_URL='https://voting-tracker-testnet.example',
    CONTRACT_DELEGATION_SNAPSHOT_URL='https://distributor-testnet.example',
    CONTRACT_DELEGATION_SNAPSHOT_TOKEN='ephemeral-local-test-token')
class ContractAttributionTests(TestCase):
    def setUp(self):
        self.market = MarketKey.objects.create(market_key=Keypair.from_raw_ed25519_seed(b'\x45' * 32).public_key)

    def snapshot(self, donors=None, extra_delegate=None):
        value = envelope(donors, extra_delegate)
        return ContractDelegationSnapshot.objects.create(day=AT.date(), source_id=value['id'], payload=value['payload'])

    def load(self, snapshot, amount='100', incoming='100'):
        loader = VotesLoader(self.market.pk, AT, source_snapshot=snapshot)
        vote = {'voting_account': B, 'votes_value': amount, 'asset_votes': [
            {'asset': '{0}:{1}'.format(INCOMING.code, ISSUER), 'votes_value': incoming},
            {'asset': '{0}:{1}'.format(OWN.code, ISSUER), 'votes_value': str(Decimal(amount) - Decimal(incoming))},
        ]}
        with (
            patch.object(loader, '_get_page', side_effect=[[vote], []]),
            patch.object(loader, 'has_delegated_votes', side_effect=AssertionError('Legacy markers used')),
        ):
            loader.load_votes()

    def test_contract_only_source_gets_reward_weight_without_legacy_marker(self):
        self.load(self.snapshot())
        rows = VoteSnapshot.objects.filter(has_delegation=False)
        self.assertEqual(list(rows.values_list('voting_account', 'votes_value')), [(A, Decimal('100'))])

    def test_contract_delegate_does_not_block_unrelated_classic_vote(self):
        self.load(self.snapshot(extra_delegate=PROXY))
        rows = VoteSnapshot.objects.filter(has_delegation=False)
        self.assertEqual(list(rows.values_list('voting_account', 'votes_value')), [(A, Decimal('100'))])

    def test_invalid_contract_delegate_is_rejected(self):
        value = envelope(extra_delegate=PROXY[:-1])
        with self.assertRaisesRegex(ValueError, 'Invalid delegate'):
            validate_source(value['id'], value['payload'])

    def test_contract_address_cannot_be_a_donor(self):
        value = envelope([{'donor': PROXY, 'weight': '1'}])
        with self.assertRaisesRegex(ValueError, 'Invalid or duplicate donor'):
            validate_source(value['id'], value['payload'])

    def test_stale_legacy_marker_cannot_supply_a_different_owner(self):
        self.load(self.snapshot())
        self.assertFalse(VoteSnapshot.objects.filter(voting_account=C).exists())

    def test_mixed_own_and_incoming_votes_keep_own_share(self):
        self.load(self.snapshot([{'donor': A, 'weight': '1'}, {'donor': C, 'weight': '3'}]), '150', '100')
        rows = dict(VoteSnapshot.objects.filter(has_delegation=False).values_list('voting_account', 'votes_value'))
        self.assertEqual(rows, {A: Decimal('25'), C: Decimal('75'), B: Decimal('50')})

    def test_absent_historical_donors_blocks_all_rows(self):
        with self.assertRaisesRegex(ValueError, 'donor'):
            self.load(self.snapshot([]))
        self.assertFalse(VoteSnapshot.objects.exists())

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=True)
    def test_last_donor_left_only_own_share_pays_and_other_market_still_loads(self):
        other = MarketKey.objects.create(market_key=C)
        record = self.snapshot()
        record.payload.update(sources=[], delegates={})
        record.source_id = hashlib.sha256(json.dumps(record.payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        record.save()
        markets = sorted([self.market.pk, other.pk])

        def page(loader, number):
            if number > 1:
                return []
            incoming = '100' if loader.market_key == self.market.pk else '0'
            return [{'voting_account': B, 'votes_value': str(50 + int(incoming)), 'asset_votes': [
                {'asset': f'upvoteICE:{ISSUER}', 'votes_value': '50'},
                {'asset': f'dICE:{ISSUER}', 'votes_value': incoming},
            ]}]

        with (
            patch('aquarius_bribes.rewards.tasks.AggregatedByAssetBribe.objects.filter') as active,
            patch.object(VotesLoader, '_get_page', page),
        ):
            active.return_value.exists.return_value = True
            active.return_value.values_list.return_value.distinct.return_value = markets
            task_load_votes(AT)
            task_load_votes(AT)
        record.refresh_from_db()
        self.assertTrue(record.votes_loaded)
        self.assertEqual(VoteSnapshot.objects.get(has_delegation=True).votes_value, 150)
        payable = VoteSnapshot.objects.filter(has_delegation=False)
        self.assertEqual(sorted(payable.values_list('market_key_id', 'votes_value')), [(k, 50) for k in markets])

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=False)
    def test_retained_contract_day_blocks_classic_before_claims(self):
        self.snapshot()
        with patch('aquarius_bribes.rewards.tasks.ClaimLoader') as claims:
            with self.assertRaisesRegex(ValueError, 'source'):
                task_load_votes(AT)
            claims.assert_not_called()

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=True)
    def test_classic_rows_block_contract_before_capture(self):
        VoteSnapshot.objects.create(snapshot_time=AT.date(), market_key=self.market, voting_account=B, votes_value=1)
        with (
            patch('aquarius_bribes.rewards.tasks.AggregatedByAssetBribe.objects.filter') as active,
            patch('aquarius_bribes.rewards.tasks.source_snapshot') as capture,
        ):
            active.return_value.exists.return_value = True
            with self.assertRaisesRegex(ValueError, 'source'):
                task_load_votes(AT)
            capture.assert_not_called()

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=False)
    def test_classic_second_page_error_does_not_seal_partial_day(self):
        from unittest.mock import Mock

        def page(account, following):
            response = Mock()
            response.json.return_value = dict(count=2, next=following,
                                              results=[dict(voting_account=account, votes_value='5')])
            return response

        bad = Mock()
        bad.raise_for_status.side_effect = ValueError('503')
        bad.json.return_value = {'detail': 'Unavailable'}
        with (
            patch('aquarius_bribes.rewards.tasks.timezone.now', return_value=AT),
            patch('aquarius_bribes.rewards.tasks.task_make_claims_snapshot'),
            patch('aquarius_bribes.rewards.tasks.AggregatedByAssetBribe.objects.filter') as active,
            patch('aquarius_bribes.rewards.votes_loader.requests.get',
                  side_effect=[page(A, 'next'), bad, page(A, 'next'), page(B, None)]) as get,
        ):
            active.return_value.values_list.return_value.distinct.return_value = [self.market.pk]
            with self.assertRaisesRegex(ValueError, '503'):
                task_load_votes(AT)
            self.assertFalse(VoteSnapshot.objects.exists())
            task_load_votes(AT)
            task_load_votes(AT)
            self.assertEqual(get.call_count, 4)
            self.assertEqual(VoteSnapshot.objects.count(), 2)

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=True)
    def test_lag_retries_exact_retained_timestamp(self):
        record = self.snapshot()
        with (
            patch('aquarius_bribes.rewards.tasks.AggregatedByAssetBribe.objects.filter') as active,
            patch('aquarius_bribes.rewards.votes_loader.requests.get',
                  return_value=self.response([], ingested_through=None)),
            patch.object(task_load_votes, 'retry', side_effect=RuntimeError('retry')) as retry,
        ):
            active.return_value.exists.return_value = True
            active.return_value.values_list.return_value.distinct.return_value = [self.market.pk]
            with self.assertRaisesRegex(RuntimeError, 'retry'):
                task_load_votes(AT)
            self.assertEqual(retry.call_args.kwargs['kwargs'], {'snapshot_time': AT})
        record.refresh_from_db()
        self.assertFalse(record.votes_loaded)

    def test_source_population_required_even_before_residual_votes(self):
        payload = envelope()['payload']
        del payload['sources']
        identity = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'population'):
            validate_source(identity, payload)

    def test_rounding_uses_exact_integer_weights(self):
        self.load(self.snapshot([{'donor': A, 'weight': '1'}, {'donor': C, 'weight': '2'}]), '0.0000002', '0.0000002')
        values = dict(VoteSnapshot.objects.filter(has_delegation=False).values_list('voting_account', 'votes_value'))
        self.assertEqual(values, {A: Decimal('0'), C: Decimal('0.0000001')})

    def test_only_eligible_donor_rounds_to_zero_and_stays_audit_only(self):
        from aquarius_bribes.rewards.eligibility import get_payable_votes

        self.load(self.snapshot([{'donor': A, 'weight': '1'}, {'donor': C, 'weight': '2'}]), '0.0000002', '0.0000002')
        bribe = SimpleNamespace(market_key=self.market, asset=OWN, asset_code=OWN.code, asset_issuer=ISSUER)
        with patch('aquarius_bribes.rewards.eligibility.get_asset_holders', return_value={A}):
            payable, denominator = get_payable_votes(bribe, AT.date(), reward_amount=10)
        self.assertFalse(payable.exists())
        self.assertIsNone(denominator)
        self.assertEqual(VoteSnapshot.objects.get(voting_account=A).votes_value, 0)

    def test_wrong_timestamp_or_tampered_source_is_rejected(self):
        record = self.snapshot()
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            VotesLoader(self.market.pk, AT.replace(minute=0), source_snapshot=record)
        record.payload['delegates'][B] = [{'donor': C, 'weight': '1'}]
        with self.assertRaisesRegex(ValueError, 'identity'):
            VotesLoader(self.market.pk, AT, source_snapshot=record)

    def test_retry_reuses_saved_source_without_network_or_new_donors(self):
        record = self.snapshot()
        with patch(
            'aquarius_bribes.rewards.contract_delegation.requests.request',
            side_effect=AssertionError('network'),
        ):
            self.assertEqual(source_snapshot(AT).source_id, record.source_id)

    def test_failed_upstream_snapshot_does_not_create_local_record(self):
        with patch(
            'aquarius_bribes.rewards.contract_delegation.requests.request',
            side_effect=ValueError('unavailable'),
        ):
            with self.assertRaises(ValueError):
                source_snapshot(AT)
        self.assertFalse(ContractDelegationSnapshot.objects.exists())

    def response(self, rows, **changes):
        contents = {'as_of': int(AT.timestamp()), 'network_id': hashlib.sha256(PASSPHRASE.encode()).hexdigest(),
                    'market_key': self.market.pk, 'results': rows}
        identity = hashlib.sha256(json.dumps(contents, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        body = dict(contents, ingested_through=int(AT.timestamp()), count=len(rows), next=None, view_id=identity)
        body.update(changes)
        return SimpleNamespace(json=lambda: body, raise_for_status=lambda: None)

    def test_last_page_does_not_request_nonexistent_next_page(self):
        row = {'voting_account': B, 'votes_value': '100.0000000',
               'asset_votes': [{'asset': '{0}:{1}'.format(INCOMING.code, ISSUER), 'votes_value': '100.0000000'}]}
        loader = VotesLoader(self.market.pk, AT, source_snapshot=self.snapshot())
        with patch('aquarius_bribes.rewards.votes_loader.requests.get', return_value=self.response([row])) as request:
            loader.load_votes()
        self.assertEqual(request.call_count, 1)
        self.assertEqual(VoteSnapshot.objects.get(is_delegated=True).voting_account, A)

    def test_network_mismatch_or_incomplete_view_cannot_save_votes(self):
        row = {'voting_account': B, 'votes_value': '100.0000000',
               'asset_votes': [{'asset': '{0}:{1}'.format(INCOMING.code, ISSUER), 'votes_value': '100.0000000'}]}
        snapshot = self.snapshot()
        for changes in ({'network_id': 'b' * 64}, {'count': 2}, {'view_id': 'b' * 64},
                        {'ingested_through': None}, {'ingested_through': int(AT.timestamp()) - 1}):
            with self.subTest(changes=changes):
                loader = VotesLoader(self.market.pk, AT, source_snapshot=snapshot)
                with patch(
                    'aquarius_bribes.rewards.votes_loader.requests.get',
                    return_value=self.response([row], **changes),
                ):
                    with self.assertRaises(ValueError):
                        loader.load_votes()
        self.assertFalse(VoteSnapshot.objects.exists())

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=True)
    def test_failure_in_second_market_rolls_back_all_votes_and_releases_active_flag(self):
        record = self.snapshot()
        other = MarketKey.objects.create(market_key=Keypair.from_raw_ed25519_seed(b'\x46' * 32).public_key)
        markets = sorted([self.market.pk, other.pk])

        def loader(market, *args, **kwargs):
            def load():
                if market == markets[1]:
                    raise ValueError('Missing donor input')
                VoteSnapshot.objects.create(snapshot_time=AT.date(), market_key_id=market,
                                            voting_account=A, votes_value=1)
            return SimpleNamespace(load_votes=load)

        with (
            patch('aquarius_bribes.rewards.tasks.AggregatedByAssetBribe.objects.filter') as active,
            patch('aquarius_bribes.rewards.tasks.VotesLoader', side_effect=loader),
            patch('aquarius_bribes.rewards.tasks.cache') as cache,
        ):
            active.return_value.exists.return_value = True
            active.return_value.values_list.return_value.distinct.return_value = markets
            with self.assertRaisesRegex(ValueError, 'donor'):
                task_load_votes(AT)
            cache.set.assert_called_with(LOAD_VOTES_TASK_ACTIVE_KEY, False, None)
        record.refresh_from_db()
        self.assertFalse(record.votes_loaded)
        self.assertFalse(VoteSnapshot.objects.exists())

    @override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=True)
    def test_completed_daily_task_is_not_loaded_twice(self):
        record = self.snapshot()
        record.votes_loaded, record.loaded_markets = True, [self.market.pk]
        record.save(update_fields=['votes_loaded', 'loaded_markets'])
        with (
            patch('aquarius_bribes.rewards.tasks.AggregatedByAssetBribe.objects.filter') as active,
            patch('aquarius_bribes.rewards.tasks.VotesLoader') as loader,
            patch('aquarius_bribes.rewards.tasks.cache'),
        ):
            active.return_value.exists.return_value = True
            active.return_value.values_list.return_value.distinct.return_value = [self.market.pk]
            task_load_votes(AT)
            loader.assert_not_called()

    def test_textual_false_is_not_a_completeness_attestation(self):
        value = envelope()
        value['payload']['projection']['complete'] = 'false'
        encoded = json.dumps(value['payload'], sort_keys=True, separators=(',', ':')).encode()
        identity = hashlib.sha256(encoded).hexdigest()
        with self.assertRaises(ValueError):
            validate_source(identity, value['payload'])


@override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=False)
class ConcurrentLoadTests(TransactionTestCase):
    def test_competing_classic_workers_load_once_and_block_source_change(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        start = Barrier(2)

        def worker():
            try:
                start.wait(timeout=5)
                task_load_votes(AT)
            finally:
                connections.close_all()

        with (
            patch('aquarius_bribes.rewards.tasks.timezone.now', return_value=AT),
            patch('aquarius_bribes.rewards.tasks.AggregatedByAssetBribe.objects.filter') as active,
            patch('aquarius_bribes.rewards.tasks.task_make_claims_snapshot') as claims,
            patch('aquarius_bribes.rewards.tasks.VotesLoader') as loader,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            active.return_value.values_list.return_value.distinct.return_value = [A]
            workers = [pool.submit(worker) for _ in range(2)]
            for future in workers:
                future.result(timeout=10)
            claims.assert_called_once()
            loader.return_value.load_votes.assert_called_once()
            with override_settings(CONTRACT_DELEGATION_SNAPSHOTS_ENABLED=True):
                with self.assertRaisesRegex(ValueError, 'source'):
                    task_load_votes(AT)
