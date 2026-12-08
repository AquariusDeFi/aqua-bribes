import logging
import random
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db import models
from django.utils import timezone

import sentry_sdk
from billiard.exceptions import SoftTimeLimitExceeded
from stellar_sdk import Asset

from aquarius_bribes.bribes.models import AggregatedByAssetBribe
from aquarius_bribes.rewards.claim_loader import ClaimLoader
from aquarius_bribes.rewards.eligibility import get_payable_votes
from aquarius_bribes.rewards.models import ClaimableBalance, Claimant
from aquarius_bribes.rewards.reward_payer import RewardPayer
from aquarius_bribes.rewards.trustees_loader import TrusteesLoader
from aquarius_bribes.rewards.utils import SecuredWallet, _get_not_unconditinal_predicate
from aquarius_bribes.rewards.votes_loader import VotesLoader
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

# The snapshot keeps clear of the top of the hour, when delegation balances are rewritten.
VOTES_SNAPSHOT_MINUTE = 10
VOTES_SNAPSHOT_READ_DELAY = timedelta(minutes=2)
# While the asset issuer rewrote delegation balances after the snapshot time, the snapshot is retaken
# at least this much later, up to the attempt limit.
VOTES_SNAPSHOT_RETAKE_STEP = timedelta(minutes=5)
VOTES_SNAPSHOT_MAX_ATTEMPTS = 4


@celery_app.task(ignore_result=True)
def task_make_claims_snapshot():
    snapshot_time = timezone.now()
    snapshot_time = snapshot_time.replace(minute=0, second=0, microsecond=0, hour=0)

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


def log_delegations_written_after_snapshot(snapshot_time):
    """
    Log today's delegation balances last written after snapshot_time; the delegated split leaves them out.

    Returns the number and amount of those written by the asset issuer.
    """
    day = snapshot_time.replace(hour=0, minute=0, second=0, microsecond=0)
    asset_filter = models.Q()
    for asset, _ in settings.DELEGATABLE_ASSETS:
        asset_filter |= models.Q(asset_code=asset.code, asset_issuer=asset.issuer)
    marked_balances = Claimant.objects.filter(
        destination=settings.DELEGATE_MARKER, raw_predicate=_get_not_unconditinal_predicate(),
    ).values('claimable_balance')
    written_after = models.Q(last_modified_time__gt=snapshot_time)
    by_issuer = models.Q(sponsor=models.F('asset_issuer'))

    totals = ClaimableBalance.objects.filter(
        loaded_at__gte=day, loaded_at__lt=day + timedelta(days=1), pk__in=marked_balances,
    ).filter(asset_filter).aggregate(
        delegated=models.Sum('amount'),
        issuer_count=models.Count('pk', filter=written_after & by_issuer),
        issuer_amount=models.Sum('amount', filter=written_after & by_issuer),
        other_count=models.Count('pk', filter=written_after & ~by_issuer),
        other_amount=models.Sum('amount', filter=written_after & ~by_issuer),
    )
    delegated = totals['delegated'] or Decimal(0)
    issuer_amount = totals['issuer_amount'] or Decimal(0)
    other_amount = totals['other_amount'] or Decimal(0)
    issuer_share = issuer_amount / delegated if delegated else Decimal(0)
    other_share = other_amount / delegated if delegated else Decimal(0)

    issuer_part = 'by asset issuer: {0} balances, {1} ({2:.2f}%)'.format(
        totals['issuer_count'], issuer_amount, issuer_share * 100,
    )
    logger.info(
        'Delegation balances written after snapshot time %s: %s; by others: %s balances, %s (%s); '
        'delegated total %s',
        snapshot_time.isoformat(), issuer_part, totals['other_count'], other_amount,
        '{0:.2f}%'.format(other_share * 100), delegated,
    )
    return totals['issuer_count'], issuer_amount


def schedule_votes_snapshot(snapshot_time, attempt):
    task_load_votes.apply_async(
        kwargs={'snapshot_time': snapshot_time, 'attempt': attempt},
        eta=snapshot_time + VOTES_SNAPSHOT_READ_DELAY,
    )


def get_votes_snapshot_time(now):
    """Snapshot time for a snapshot triggered at now: minute VOTES_SNAPSHOT_MINUTE of the hour, or now if later."""
    return max(now.replace(minute=VOTES_SNAPSHOT_MINUTE, second=0, microsecond=0), now.replace(second=0, microsecond=0))


def start_votes_snapshot():
    # The flag covers the wait before the first attempt and every retake until the last attempt finishes.
    cache.set(LOAD_VOTES_TASK_ACTIVE_KEY, True, LOAD_VOTES_TASK_TTL)
    schedule_votes_snapshot(get_votes_snapshot_time(timezone.now()), attempt=1)


@celery_app.task(ignore_result=True, soft_time_limit=60 * 20, time_limit=60 * 30)
def task_run_load_votes():
    hour = random.randint(0, 22)
    schedule_votes_snapshot(get_votes_snapshot_time(timezone.now() + timedelta(hours=hour)), attempt=1)

    task_make_trustees_snapshot.delay()


@celery_app.task(ignore_result=True, soft_time_limit=60 * 60 * 1, time_limit=60 * (60 * 1 + 5))
def task_load_votes(snapshot_time=None, attempt=None):
    """
    Take the vote snapshot at snapshot_time.

    A scheduled snapshot passes its attempt number: an attempt that finds delegation balances written by the
    asset issuer after snapshot_time loads no votes and schedules the next attempt with a later time, up to
    VOTES_SNAPSHOT_MAX_ATTEMPTS. Without an attempt number the snapshot is taken in this one call.
    """
    cache.set(LOAD_VOTES_TASK_ACTIVE_KEY, True, LOAD_VOTES_TASK_TTL)

    if snapshot_time is None:
        snapshot_time = (timezone.now() - VOTES_SNAPSHOT_READ_DELAY).replace(second=0, microsecond=0)

    task_make_claims_snapshot()
    # An error in the count is logged and the votes are loaded at this time.
    try:
        issuer_count, issuer_amount = log_delegations_written_after_snapshot(snapshot_time)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        logger.exception('task_load_votes: logging delegation balances written after snapshot time failed')
        issuer_count, issuer_amount = 0, Decimal(0)

    if issuer_count and attempt is not None and attempt < VOTES_SNAPSHOT_MAX_ATTEMPTS:
        next_snapshot_time = max(
            snapshot_time + VOTES_SNAPSHOT_RETAKE_STEP, timezone.now().replace(second=0, microsecond=0),
        )
        logger.warning(
            'Delegation balances written by the asset issuer after snapshot time %s: %s balances, %s; '
            'vote snapshot attempt %s of %s is retaken at %s',
            snapshot_time.isoformat(), issuer_count, issuer_amount, attempt, VOTES_SNAPSHOT_MAX_ATTEMPTS,
            next_snapshot_time.isoformat(),
        )
        schedule_votes_snapshot(next_snapshot_time, attempt=attempt + 1)
        return

    if issuer_count:
        logger.error(
            'Delegation balances written by the asset issuer after snapshot time %s: %s balances, %s; '
            'they are left out of the delegated split',
            snapshot_time.isoformat(), issuer_count, issuer_amount,
        )

    markets_with_active_bribes = AggregatedByAssetBribe.objects.filter(
        start_at__lte=snapshot_time, stop_at__gt=snapshot_time,
    ).values_list('market_key', flat=True).distinct()

    for market_key in markets_with_active_bribes:
        loader = VotesLoader(market_key, snapshot_time)
        loader.load_votes()

    cache.set(LOAD_VOTES_TASK_ACTIVE_KEY, False, None)


@celery_app.task(ignore_result=True, soft_time_limit=60 * 60 * 8, time_limit=60 * (60 * 8 + 5))
def task_make_trustees_snapshot(snapshot_time=None):
    cache.set(LOAD_TRUSTORS_TASK_ACTIVE_KEY, True, LOAD_TRUSTORS_TASK_TTL)

    if snapshot_time is None:
        snapshot_time = timezone.now()

    markets_with_active_bribes = AggregatedByAssetBribe.objects.filter(
        start_at__lte=snapshot_time, stop_at__gt=snapshot_time,
    )

    assets = set()
    for bribe in markets_with_active_bribes:
        assets.add((bribe.asset_code, bribe.asset_issuer))

    for asset_data in assets:
        if not (asset_data[0] == Asset.native().code and asset_data[1] == ''):
            asset = Asset(code=asset_data[0], issuer=asset_data[1])

            loader = TrusteesLoader(asset)
            loader.save_last_event_id(None)
            loader.make_balances_spanshot()

    cache.set(LOAD_TRUSTORS_TASK_ACTIVE_KEY, False, None)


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
        asset_holder_cache = {}

        if snapshot_time is None:
            snapshot_time = timezone.now()
            snapshot_time = snapshot_time.replace(minute=0, second=0, microsecond=0)

        reward_wallet = SecuredWallet(
            public_key=settings.BRIBE_WALLET_ADDRESS,
            secret=settings.BRIBE_WALLET_SIGNER,
        )

        active_bribes = AggregatedByAssetBribe.objects.filter(
            start_at__lte=snapshot_time, stop_at__gt=snapshot_time,
        )

        for bribe in active_bribes:
            # Each bribe is paid independently; an error in one is logged and the others are paid.
            try:
                reward_amount = bribe.daily_amount * Decimal(reward_period.total_seconds() / (24 * 3600))
                if reward_amount <= 0:
                    continue

                votes, total_votes = get_payable_votes(
                    bribe,
                    snapshot_time.date(),
                    reward_amount=reward_amount,
                    asset_holder_cache=asset_holder_cache,
                )

                if votes.count() > 0:
                    reward_payer = RewardPayer(bribe, reward_wallet, bribe.asset, reward_amount, stop_at=stop_at)
                    reward_payer.pay_reward(votes, total_votes=total_votes)
            except SoftTimeLimitExceeded:
                raise
            except Exception as exc:
                logger.exception('task_pay_rewards: bribe %s failed', bribe.pk)
                sentry_sdk.capture_exception(exc)
    finally:
        # Only release the lock if we still own it — otherwise a stale
        # finally from a timed-out run could clear a key freshly acquired
        # by the next worker.
        if cache.get(PAY_REWARDS_TASK_ACTIVE_KEY) == owner_token:
            cache.delete(PAY_REWARDS_TASK_ACTIVE_KEY)
