import logging
import random
import uuid
from datetime import timedelta
from datetime import timezone as utc_timezone
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from stellar_sdk import Asset

from aquarius_bribes.bribes.models import AggregatedByAssetBribe
from aquarius_bribes.rewards.claim_loader import ClaimLoader
from aquarius_bribes.rewards.contract_delegation import source_snapshot, validate_source
from aquarius_bribes.rewards.eligibility import get_payable_votes
from aquarius_bribes.rewards.models import ClaimableBalance, ContractDelegationSnapshot, DailyVoteSource, VoteSnapshot
from aquarius_bribes.rewards.period import seal_plan, verify_votes, vote_digest
from aquarius_bribes.rewards.reward_payer import RewardPayer
from aquarius_bribes.rewards.trustees_loader import TrusteesLoader
from aquarius_bribes.rewards.utils import SecuredWallet
from aquarius_bribes.rewards.votes_loader import TrackerBehind, VotesLoader
from aquarius_bribes.taskapp import app as celery_app

logger = logging.getLogger(__name__)

DEFAULT_REWARD_PERIOD = timedelta(hours=24)
PAYREWARD_TIME_LIMIT = timedelta(minutes=55)
LOAD_VOTES_TASK_ACTIVE_KEY = 'LOAD_VOTES_TASK_ACTIVE_KEY'
LOAD_TRUSTORS_TASK_ACTIVE_KEY = 'LOAD_TRUSTORS_TASK_ACTIVE_KEY'
PAY_REWARDS_TASK_ACTIVE_KEY = 'PAY_REWARDS_TASK_ACTIVE_KEY'

LOAD_VOTES_TASK_TTL = 60 * 60 * 2
LOAD_TRUSTORS_TASK_TTL = 60 * 60 * 10
PAY_REWARDS_TASK_TTL = int(PAYREWARD_TIME_LIMIT.total_seconds()) + 60 * 5


def _daily_source(day, contract):
    # Call inside atomic. The primary key also serializes first use of a day.
    guard, _ = DailyVoteSource.objects.select_for_update().get_or_create(day=day, defaults={'contract': contract})
    retained = ContractDelegationSnapshot.objects.filter(day=day).exists()
    if guard.contract != contract or (retained and not contract):
        raise ValueError('Cannot change daily vote source')
    if not retained and not guard.classic_loaded and VoteSnapshot.objects.filter(snapshot_time=day).exists():
        raise ValueError('Verify existing vote source before reloading a legacy day')
    return guard


@celery_app.task(ignore_result=True)
@transaction.atomic
def task_make_claims_snapshot():
    if getattr(settings, 'CONTRACT_DELEGATION_SNAPSHOTS_ENABLED', False):
        raise ValueError('Classic claims disabled for contract vote source')
    snapshot_time = timezone.now().astimezone(utc_timezone.utc).replace(minute=0, second=0, microsecond=0, hour=0)
    if _daily_source(snapshot_time.date(), False).classic_loaded:
        return

    for asset, delegated_asset in settings.DELEGATABLE_ASSETS:
        ClaimableBalance.objects.filter(asset_code=asset.code, asset_issuer=asset.issuer).filter(
            loaded_at__gte=snapshot_time,
            loaded_at__lt=snapshot_time + timedelta(days=1),
        ).delete()
        loader = ClaimLoader(asset)
        loader.make_claim_spanshot()

        ClaimableBalance.objects.filter(asset_code=delegated_asset.code, asset_issuer=delegated_asset.issuer).filter(
            loaded_at__gte=snapshot_time,
            loaded_at__lt=snapshot_time + timedelta(days=1),
        ).delete()
        loader = ClaimLoader(delegated_asset)
        loader.make_claim_spanshot()


@celery_app.task(ignore_result=True, soft_time_limit=60 * 20, time_limit=60 * 30)
def task_run_load_votes():
    hour = random.randint(0, 22)
    task_load_votes.apply_async(countdown=int(hour * timedelta(hours=1).total_seconds()))

    task_make_trustees_snapshot.delay()


@celery_app.task(bind=True, ignore_result=True, max_retries=5, soft_time_limit=60 * 60 * 1, time_limit=60 * (60 * 1 + 5))
def task_load_votes(self, snapshot_time=None):
    cache.set(LOAD_VOTES_TASK_ACTIVE_KEY, True, LOAD_VOTES_TASK_TTL)
    try:
        now = (snapshot_time or timezone.now()).astimezone(utc_timezone.utc)
        day = now.date()
        if getattr(settings, 'CONTRACT_DELEGATION_SNAPSHOTS_ENABLED', False):
            if not AggregatedByAssetBribe.objects.filter(start_at__lte=now, stop_at__gt=now).exists():
                return
            # Commit the source choice before capturing an immutable remote day.
            with transaction.atomic():
                _daily_source(day, True)
            source = source_snapshot(snapshot_time, day=day)
            at = validate_source(source.source_id, source.payload)
            with transaction.atomic():
                guard = _daily_source(day, True)
                active = AggregatedByAssetBribe.objects.filter(start_at__lte=at, stop_at__gt=at)
                markets = sorted(active.values_list('market_key', flat=True).distinct())
                source = ContractDelegationSnapshot.objects.select_for_update().get(pk=source.pk)
                if source.votes_loaded:
                    if source.loaded_markets != markets:
                        raise ValueError('Active markets changed after the immutable daily snapshot')
                    return
                if VoteSnapshot.objects.filter(snapshot_time=at.date()).exists():
                    raise ValueError('Existing daily vote rows cannot be mixed with contract attribution')
                for market_key in markets:
                    VotesLoader(market_key, at, source_snapshot=source).load_votes()
                guard.vote_digest = vote_digest(day, markets, active, source.source_id)
                guard.save(update_fields=['vote_digest'])
                source.votes_loaded = True
                source.loaded_markets = markets
                source.save(update_fields=['votes_loaded', 'loaded_markets'])
            return
        with transaction.atomic():
            guard = _daily_source(day, False)
            if guard.classic_loaded:
                return
            if timezone.now().astimezone(utc_timezone.utc).date() != day:
                raise ValueError('Classic claims require the current UTC day')
            at = now if snapshot_time else now.replace(minute=0, second=0, microsecond=0)
            task_make_claims_snapshot()
            active = AggregatedByAssetBribe.objects.filter(start_at__lte=at, stop_at__gt=at)
            markets = sorted(active.values_list('market_key', flat=True).distinct())
            for market_key in markets:
                VotesLoader(market_key, at).load_votes()
            if timezone.now().astimezone(utc_timezone.utc).date() != day:
                raise ValueError('Classic vote load crossed the UTC day boundary')
            guard.classic_loaded = True
            guard.vote_digest = vote_digest(day, markets, active)
            guard.save(update_fields=['classic_loaded', 'vote_digest'])
    except TrackerBehind as exc:
        # Retry after rolling back every market. Never drift into a new UTC day.
        raise self.retry(exc=exc, args=(), kwargs={'snapshot_time': at}, countdown=30)
    finally:
        cache.set(LOAD_VOTES_TASK_ACTIVE_KEY, False, None)


@celery_app.task(ignore_result=True, soft_time_limit=60 * 60 * 8, time_limit=60 * (60 * 8 + 5))
def task_make_trustees_snapshot(snapshot_time=None):
    cache.set(LOAD_TRUSTORS_TASK_ACTIVE_KEY, True, LOAD_TRUSTORS_TASK_TTL)

    try:
        at = (snapshot_time or timezone.now()).astimezone(utc_timezone.utc)
        active = AggregatedByAssetBribe.objects.filter(start_at__lte=at, stop_at__gt=at)
        for code, issuer in sorted({(b.asset_code, b.asset_issuer) for b in active}):
            if (code, issuer) != (Asset.native().code, ''):
                TrusteesLoader(Asset(code, issuer)).make_balances_spanshot(at.date())
    finally:
        cache.set(LOAD_TRUSTORS_TASK_ACTIVE_KEY, False, None)


@transaction.atomic
def _prepare_rewards(at, period, stop_at):
    day = at.date()
    if period <= timedelta(0):
        raise ValueError('Invalid reward period')
    guard = DailyVoteSource.objects.select_for_update().filter(day=day).first()
    active = AggregatedByAssetBribe.objects.filter(start_at__lte=at, stop_at__gt=at)
    if not guard:
        if active and VoteSnapshot.objects.filter(snapshot_time=day).exists():
            raise ValueError(f'{day}: missing daily vote source')
        logger.info('No vote snapshot yet for %s', day)
        return []
    bribes = list(active.select_related('market_key').order_by('pk'))
    verify_votes(guard, bribes)
    wallet = SecuredWallet(public_key=settings.BRIBE_WALLET_ADDRESS, secret=settings.BRIBE_WALLET_SIGNER)
    holders, batches = {}, []
    for bribe in bribes:
        if (bribe.total_reward_amount is None or not bribe.total_reward_amount.is_finite()
                or bribe.total_reward_amount < 0 or not bribe.market_key_id):
            raise ValueError(f'{day}: invalid incentive {bribe.pk}')
        amount = bribe.daily_amount * Decimal(period.total_seconds() / (24 * 3600))
        payer = RewardPayer(bribe, wallet, bribe.asset, amount, stop_at=stop_at)
        payouts = []
        if amount:
            votes, total = get_payable_votes(bribe, day, reward_amount=amount, asset_holder_cache=holders)
            payouts = payer.prepare(list(votes.order_by('pk')), total)
        batches.append((payer, payouts))
    seal_plan(guard, period, holders, batches)
    return batches


@celery_app.task(
    ignore_result=True, soft_time_limit=PAYREWARD_TIME_LIMIT.total_seconds(),
    time_limit=PAYREWARD_TIME_LIMIT.total_seconds() + 60 * 3,
)
def task_pay_rewards(snapshot_time=None, reward_period=DEFAULT_REWARD_PERIOD):
    # PAY_REWARDS_TASK_ACTIVE_KEY is in the blocking list AND acquired via
    # cache.add() with an owner token: a concurrent task_pay_rewards must
    # fail to acquire. Without the self-exclusion two workers both pass
    # the guard, both compute the payable set, both submit to Horizon,
    # and the voter is double-credited.
    if any(cache.get(key, False) for key in (
        LOAD_VOTES_TASK_ACTIVE_KEY,
        LOAD_TRUSTORS_TASK_ACTIVE_KEY,
        PAY_REWARDS_TASK_ACTIVE_KEY,
    )):
        return

    owner_token = uuid.uuid4().hex
    if not cache.add(PAY_REWARDS_TASK_ACTIVE_KEY, owner_token, PAY_REWARDS_TASK_TTL):
        # Another worker acquired between our blocking-list check and the
        # cache.add — back out without touching the key it owns.
        logger.warning(
            'task_pay_rewards: another run holds PAY_REWARDS_TASK_ACTIVE_KEY; aborting',
        )
        return

    try:
        stop_at = timezone.now() + PAYREWARD_TIME_LIMIT
        at = (snapshot_time or timezone.now()).astimezone(utc_timezone.utc)
        if snapshot_time is None:
            at = at.replace(minute=0, second=0, microsecond=0)
        batches = _prepare_rewards(at, reward_period, stop_at)
        if batches:
            batches[0][0].reconcile_day(at.date())
        pending = [
            (payer, payouts, payer.pending(payouts, at.date())) for payer, payouts in batches if payouts
        ]
        for payer, payouts, unpaid in pending:
            if unpaid and not payer.pay_reward(payouts, unpaid, day=at.date()):
                logger.warning('Rewards paused for %s at incentive %s', at.date(), payer.bribe.pk)
                break
    finally:
        # Only release the lock if we still own it — otherwise a stale
        # finally from a timed-out run could clear a key freshly acquired
        # by the next worker.
        if cache.get(PAY_REWARDS_TASK_ACTIVE_KEY) == owner_token:
            cache.delete(PAY_REWARDS_TASK_ACTIVE_KEY)
