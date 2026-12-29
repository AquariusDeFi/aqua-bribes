import logging
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

import sentry_sdk
from billiard.exceptions import SoftTimeLimitExceeded
from stellar_sdk import RequestsClient, StrKey
from stellar_sdk.exceptions import BaseHorizonError, NotFoundError
from stellar_sdk.transaction_builder import TransactionBuilder, TransactionEnvelope

from aquarius_bribes.bribes.utils import get_horizon
from aquarius_bribes.rewards.models import DailyVoteSource, Payout, VoteSnapshot
from aquarius_bribes.rewards.period import payout_digest

logger = logging.getLogger(__name__)

UNKNOWN = ('timeout', 'unknown_response_no_successful_field')


class RewardPayer:
    def __init__(self, bribe, payer_wallet, reward_asset, reward_amount, stop_at=None):
        self.bribe = bribe
        self.asset = reward_asset
        self.payer_wallet = payer_wallet
        # The SDK normally retries POST on gateway errors. Never let a
        # transport retry obscure a possibly successful first submission.
        client = RequestsClient(num_retries=0)
        client._session.max_redirects = 0
        self.server = get_horizon(client=client)
        self.stop_at = stop_at
        self.reward_amount = reward_amount

    def _build_transaction(self, payouts) -> TransactionEnvelope:
        builder = TransactionBuilder(
            source_account=self.server.load_account(self.payer_wallet.public_key),
            network_passphrase=settings.STELLAR_PASSPHRASE,
            base_fee=settings.BASE_FEE,
        ).add_text_memo(self.memo)
        for payout in payouts:
            builder.append_payment_op(
                destination=payout.vote_snapshot.voting_account,
                asset=self.bribe.asset,
                source=self.payer_wallet.public_key,
                amount=payout.reward_amount,
            )
        return builder.build()

    def prepare(self, votes, total_votes):
        payouts = []
        if votes:
            self.memo = self.bribe.market_key.payout_memo
        for vote in votes:
            if not StrKey.is_valid_ed25519_public_key(vote.voting_account):
                raise ValueError('Invalid voting account')
            amount = (self.reward_amount * vote.votes_value / total_votes).quantize(
                Decimal('0.0000000'), rounding=ROUND_DOWN,
            )
            if not 0 < amount <= Decimal('922337203685.4775807'):
                raise ValueError('Invalid payment amount')
            payouts.append(Payout(
                vote_snapshot=vote, bribe=self.bribe, asset_code=self.asset.code,
                asset_issuer=self.asset.issuer or '', reward_amount=amount,
            ))
        return payouts

    def _clean_failed_payouts(self, rewards):
        uncertain = Payout.objects.filter(
            vote_snapshot__in=rewards, status=Payout.STATUS_FAILED, stellar_transaction_id__gt='',
        ).filter(
            models.Q(message='unknown_response_no_successful_field')
            | models.Q(message='timeout', created_at__lte=timezone.now() - timedelta(minutes=5)),
        )
        for tx_hash in uncertain.values_list('stellar_transaction_id', flat=True).distinct():
            try:
                result = self.server.transactions().transaction(tx_hash).call()
            except NotFoundError:
                continue
            if result.get('hash') != tx_hash:
                continue
            pending = uncertain.filter(stellar_transaction_id=tx_hash)
            if result.get('successful') is True:
                pending.update(status=Payout.STATUS_SUCCESS, message='reverified_after_timeout')
            elif result.get('successful') is False:
                pending.update(message='confirmed_failed')

    def reconcile_day(self, day):
        self._clean_failed_payouts(VoteSnapshot.objects.filter(snapshot_time=day))
        self._require_known_outcomes(day)

    @staticmethod
    def _require_known_outcomes(day):
        if Payout.objects.filter(
            vote_snapshot__snapshot_time=day, status=Payout.STATUS_FAILED, message__in=UNKNOWN,
        ).exists():
            raise ValueError(f'{day}: unresolved payout submission')

    def _clean_rewards(self, rewards):
        held = Payout.objects.filter(bribe=self.bribe).exclude(
            models.Q(message='confirmed_failed')
            | models.Q(message__startswith='build_failure:', stellar_transaction_id=''),
            status=Payout.STATUS_FAILED,
        )
        return rewards.exclude(pk__in=held.values('vote_snapshot_id'))

    @transaction.atomic(durable=True)
    def _reserve(self, day, batch_digest, page, tx_hash):
        # The cache lease may expire. Serialize check + insert on the day row,
        # and commit the exact envelope hash BEFORE any network submission.
        guard = DailyVoteSource.objects.select_for_update().get(day=day)
        if (not guard.vote_digest or guard.payout_plan.get('votes') != guard.vote_digest
                or guard.payout_plan.get('bribes', {}).get(str(self.bribe.pk)) != batch_digest):
            raise ValueError(f'{day}: unverified payout batch')
        self._require_known_outcomes(day)
        votes = VoteSnapshot.objects.filter(snapshot_time=day, pk__in=[p.vote_snapshot_id for p in page])
        if self._clean_rewards(votes).count() != len(page):
            raise ValueError(f'{day}: concurrent payout or changed vote')
        for payout in page:
            payout.status = Payout.STATUS_FAILED
            payout.stellar_transaction_id = tx_hash
            payout.message = 'timeout'
        Payout.objects.bulk_create(page)

    def _process_page(self, day, batch_digest, page):
        try:
            envelope = self._build_transaction(page)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception('Failed to build payout transaction', extra={'bribe_id': self.bribe.pk})
            sentry_sdk.capture_exception(exc)
            for payout in page:
                payout.status = Payout.STATUS_FAILED
                payout.message = f'build_failure: {type(exc).__name__}: {str(exc)[:200]}'
            Payout.objects.bulk_create(page)
            return False

        tx_hash = envelope.hash_hex()
        envelope.sign(self.payer_wallet.secret)
        self._reserve(day, batch_digest, page, tx_hash)
        pending = Payout.objects.filter(pk__in=[p.pk for p in page], status=Payout.STATUS_FAILED, message='timeout')
        try:
            response = self.server.submit_transaction(envelope)
        except SoftTimeLimitExceeded:
            raise
        except BaseHorizonError as exc:
            # Only a definitive rejection can release any part of this page.
            # A gateway error can include misleading result codes.
            if exc.status == 400 and exc.extras:
                codes = exc.extras.get('result_codes', {})
                operations = codes.get('operations')
                if (codes.get('transaction') == 'tx_failed' and isinstance(operations, list)
                        and len(operations) == len(page) and any(code != 'op_success' for code in operations)
                        and all(isinstance(code, str) and code.startswith('op_') for code in operations)):
                    with transaction.atomic():
                        for payout, code in zip(page, operations):
                            pending.filter(pk=payout.pk).update(
                                message='confirmed_failed' if code == 'op_success' else code,
                            )
                elif codes.get('transaction') in (
                    'tx_bad_auth', 'tx_insufficient_balance', 'tx_insufficient_fee',
                ):
                    pending.update(message='confirmed_failed')
            return False
        except Exception as exc:  # noqa: BLE001
            logger.exception('Unexpected payout submit error', extra={'bribe_id': self.bribe.pk})
            sentry_sdk.capture_exception(exc)
            return False

        if response.get('successful') is True and response.get('hash') == tx_hash:
            return pending.update(status=Payout.STATUS_SUCCESS, message='') == len(page)
        pending.update(message='unknown_response_no_successful_field')
        return False

    def pending(self, payouts, day):
        # Resolve all prior payment decisions for every market before the first
        # build. The reservation repeats the concurrency check under a row lock.
        votes = VoteSnapshot.objects.filter(snapshot_time=day, pk__in=[p.vote_snapshot_id for p in payouts])
        if votes.count() != len(payouts):
            raise ValueError(f'{day}: changed payout population')
        return set(self._clean_rewards(votes).values_list('pk', flat=True))

    def pay_reward(self, payouts, remaining, *, day):
        """Execute only the fully calculated batch recorded for this incentive."""
        batch_digest = payout_digest(self.bribe, payouts)
        unpaid = [p for p in payouts if p.vote_snapshot_id in remaining]
        for offset in range(0, len(unpaid), 100):
            if self.stop_at and timezone.now() > self.stop_at:
                return False
            if not self._process_page(day, batch_digest, unpaid[offset:offset + 100]):
                return False
        return True
