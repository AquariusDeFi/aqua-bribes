"""Single-incentive fixtures for low-level transaction tests only."""
from django.db.models import Sum

from aquarius_bribes.rewards.models import DailyVoteSource
from aquarius_bribes.rewards.period import payout_digest


def pay_fixture(payer, votes, total_votes=None):
    if total_votes is None:
        total_votes = votes.aggregate(total=Sum('votes_value'))['total']
    payouts = payer.prepare(list(votes.order_by('pk')), total_votes)
    day = payouts[0].vote_snapshot.snapshot_time
    guard, _ = DailyVoteSource.objects.get_or_create(day=day, defaults={'contract': False, 'classic_loaded': True})
    guard.vote_digest = 'f' * 64
    guard.payout_plan['votes'] = guard.vote_digest
    guard.payout_plan.setdefault('bribes', {}).setdefault(str(payer.bribe.pk), payout_digest(payer.bribe, payouts))
    guard.save(update_fields=['payout_plan', 'vote_digest'])
    payer._clean_failed_payouts(votes)
    return payer.pay_reward(payouts, payer.pending(payouts, day), day=day)
