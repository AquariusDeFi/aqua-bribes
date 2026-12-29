"""Completion evidence for one UTC reward day. Empty populations also have a digest."""
import hashlib
import json

from django.conf import settings

from stellar_sdk import Asset

from aquarius_bribes.rewards.contract_delegation import validate_source
from aquarius_bribes.rewards.models import ContractDelegationSnapshot, HolderCoverage, Payout, VoteSnapshot


def digest(value):
    encoded = json.dumps(value, separators=(',', ':'), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def vote_digest(day, markets, bribes, source_id=None):
    rows = VoteSnapshot.objects.filter(snapshot_time=day).order_by('pk').values_list(
        'pk', 'market_key_id', 'voting_account', 'votes_value', 'has_delegation', 'is_delegated', 'delegate_owner',
    )
    inputs = sorted((b.pk, b.market_key_id, b.asset_code, b.asset_issuer, b.start_at, b.stop_at, b.total_reward_amount)
                    for b in bribes)
    return digest([day, source_id, sorted(markets), inputs, list(rows)])


def verify_votes(guard, bribes):
    day = guard.day
    markets = sorted({b.market_key_id for b in bribes})
    keys = {(b.market_key_id, b.asset_code, b.asset_issuer, b.start_at, b.stop_at) for b in bribes}
    if len(keys) != len(bribes):
        raise ValueError(f'{day}: duplicate aggregate incentive')
    contract = getattr(settings, 'CONTRACT_DELEGATION_SNAPSHOTS_ENABLED', False)
    source = ContractDelegationSnapshot.objects.filter(day=day).first()
    if guard.contract != contract or guard.classic_loaded == contract or contract != bool(source):
        raise ValueError(f'{day}: inconsistent daily vote source')
    if source:
        if not source.votes_loaded or source.loaded_markets != markets:
            raise ValueError(f'{day}: incomplete contract markets')
        if validate_source(source.source_id, source.payload).date() != day:
            raise ValueError(f'{day}: incorrect contract source day')
    if guard.vote_digest != vote_digest(day, markets, bribes, source.source_id if source else None):
        raise ValueError(f'{day}: incomplete or changed votes or active incentives')


def payout_digest(bribe, payouts):
    return digest([bribe.pk, bribe.asset_code, bribe.asset_issuer, [
        (p.bribe_id, p.vote_snapshot_id, p.vote_snapshot.voting_account, p.asset_code, p.asset_issuer, p.reward_amount)
        for p in payouts
    ]])


def seal_plan(guard, period, holders, batches):
    # Caller holds the day lock. Rebuild and compare every time, including on
    # scheduled retries. No checkpoint is written until every amount is known.
    expected = {
        (payer.asset.code, payer.asset.issuer, guard.day)
        for payer, _ in batches if payer.reward_amount and payer.asset != Asset.native()
    }
    if expected != holders.keys():
        raise ValueError(f'{guard.day}: incomplete asset coverage')
    for (code, issuer, day), accounts in holders.items():
        if not HolderCoverage.objects.filter(
            day=day, asset_code=code, asset_issuer=issuer, accounts_digest=digest(sorted(accounts)),
        ).exists():
            raise ValueError(f'{day}: missing or changed holders for {code}')
    plan = {
        'period': str(period),
        'votes': guard.vote_digest,
        'bribes': {str(payer.bribe.pk): payout_digest(payer.bribe, payouts) for payer, payouts in batches},
    }
    if guard.payout_plan:
        if guard.payout_plan != plan:
            raise ValueError(f'{guard.day}: payout plan changed')
    else:
        if Payout.objects.filter(vote_snapshot__snapshot_time=guard.day).exists():
            raise ValueError(f'{guard.day}: reconcile legacy payouts before replay')
        guard.payout_plan = plan
        guard.save(update_fields=['payout_plan'])
