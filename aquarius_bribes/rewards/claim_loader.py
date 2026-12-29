from typing import Dict, List

from django.utils import timezone

from stellar_sdk import Asset as SDKAsset
from stellar_sdk import ClaimPredicate, RequestsClient

from aquarius_bribes.bribes.utils import get_horizon
from aquarius_bribes.rewards.models import ClaimableBalance, Claimant
from aquarius_bribes.utils.assets import get_asset_string


class ClaimLoader(object):
    def __init__(self, asset: SDKAsset, account: str = None):
        self.asset = asset
        self.account = account
        # Retry the current snapshot page across brief Horizon outages.
        self.horizon = get_horizon(client=RequestsClient(num_retries=7, backoff_factor=1))

    def _get_page(self, page_limit: int = 200, cursor=None) -> List[Dict]:
        builder = self.horizon.claimable_balances()

        if self.account is not None:
            builder = builder.for_claimant(
                self.account,
            )

        builder = builder.for_asset(
            self.asset,
        ).limit(page_limit).order(
            desc=False,
        )

        if cursor:
            builder = builder.cursor(cursor)

        return builder.call()['_embedded']['records']

    def make_claim_spanshot(self):
        cursor = None
        while True:
            claims = self._get_page(cursor=cursor)
            if not isinstance(claims, list):
                raise ValueError('Missing claims page')
            if not claims:
                return
            for claim in claims:
                if claim.get('asset') != get_asset_string(self.asset):
                    raise ValueError('Claim asset mismatch')
                self._process_claim(claim)
            next_cursor = claims[-1]['paging_token']
            if not next_cursor or next_cursor == cursor:
                raise ValueError('Invalid claims cursor')
            cursor = next_cursor

    def _build_predicate(self, raw_predicate):
        if 'and' in raw_predicate:
            return ClaimPredicate.predicate_and(
                self._build_predicate(raw_predicate['and'][0]),
                self._build_predicate(raw_predicate['and'][1]),
            )
        elif 'or' in raw_predicate:
            return ClaimPredicate.predicate_or(
                self._build_predicate(raw_predicate['or'][0]),
                self._build_predicate(raw_predicate['or'][1]),
            )
        elif 'not' in raw_predicate:
            return ClaimPredicate.predicate_not(
                self._build_predicate(raw_predicate['not']),
            )
        elif 'abs_before_epoch' in raw_predicate:
            return ClaimPredicate.predicate_before_absolute_time(
                abs_before=int(raw_predicate['abs_before_epoch']),
            )
        elif 'rel_before' in raw_predicate:
            return ClaimPredicate.predicate_before_relative_time(
                rel_before=int(raw_predicate['rel_before']),
            )
        elif 'unconditional' in raw_predicate:
            return ClaimPredicate.predicate_unconditional()

        raise Exception('Invalid predicate {0}'.format(raw_predicate))

    def _process_claim(self, claim: Dict) -> ClaimableBalance:
        owner = None
        for claimant in claim['claimants']:
            if claimant['predicate'].get('not', {}).get('unconditional', False) is not True:
                owner = claimant['destination']
                break

        date = timezone.now()
        date = date.replace(hour=0, minute=0, second=0, microsecond=0)
        if ClaimableBalance.objects.filter(claimable_balance_id=claim['id'], loaded_at__gte=date).exists():
            raise ValueError('Repeated daily claim')
        instance = ClaimableBalance.objects.create(
            claimable_balance_id=claim['id'],
            asset_code=self.asset.code,
            asset_issuer=self.asset.issuer,
            amount=claim['amount'],
            sponsor=claim['sponsor'],
            paging_token='',
            last_modified_time=claim['last_modified_time'],
            last_modified_ledger=claim['last_modified_ledger'],
            owner=owner,
        )

        for claimant in claim['claimants']:
            Claimant.objects.create(
                destination=claimant['destination'],
                raw_predicate=self._build_predicate(claimant['predicate']).to_xdr_object().to_xdr(),
                claimable_balance=instance,
            )
        return instance
