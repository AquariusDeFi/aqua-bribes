import time
from typing import Dict, List

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from stellar_sdk import Asset, StrKey
from stellar_sdk.exceptions import BadResponseError, ConnectionError

from aquarius_bribes.bribes.utils import get_horizon
from aquarius_bribes.rewards.models import AssetHolderBalanceSnapshot, HolderCoverage
from aquarius_bribes.rewards.period import digest

# Seconds to wait before retrying a page that failed to load. The pause doubles
# after each failed page up to the maximum; a page that loads resets it.
FAILED_PAGE_INITIAL_PAUSE = 1
FAILED_PAGE_MAX_PAUSE = 30


class TrusteesLoader(object):
    def __init__(
        self, asset: Asset, last_id_cache_key: str = None, last_id_cache_timeout: int = 60 * 60 * 12,
    ):
        self.asset = asset
        self.cursor = None
        self.horizon = get_horizon()

        if not last_id_cache_key:
            last_id_cache_key = '{0}:{1}_trustees_loader'.format(self.asset.code, self.asset.issuer)
        self.last_id_cache_key = last_id_cache_key
        self.last_id_cache_timeout = last_id_cache_timeout

    def load_last_event_id(self) -> str:
        paging_token = cache.get(self.last_id_cache_key, None)

        if paging_token:
            return paging_token

    def save_last_event_id(self, last_id: str):
        cache.set(self.last_id_cache_key, last_id, self.last_id_cache_timeout)

    def _get_page(self, page_limit: int = 200) -> List[Dict]:
        try:
            page_builder = self.horizon.accounts().for_asset(
                Asset(code=self.asset.code, issuer=self.asset.issuer),
            ).limit(page_limit).order(
                desc=False,
            )

            last_id = self.cursor
            if last_id:
                page_builder = page_builder.cursor(last_id)

            records = page_builder.call()['_embedded']['records']
            if not isinstance(records, list):
                raise ValueError('Missing holder page')
            return records
        except (BadResponseError, ConnectionError):
            return None

    def make_balances_spanshot(self, day=None):
        day = day or timezone.now().date()
        if day != timezone.now().date():
            raise ValueError('Cannot reconstruct historical trustlines from current accounts')
        key = {'day': day, 'asset_code': self.asset.code, 'asset_issuer': self.asset.issuer}
        if HolderCoverage.objects.filter(**key).exists():
            return
        self.cursor = None
        accounts = set()
        accounts_page = self._get_page()
        processed_accounts = []
        pause = FAILED_PAGE_INITIAL_PAUSE
        while accounts_page or accounts_page is None:
            if accounts_page is not None:
                pause = FAILED_PAGE_INITIAL_PAUSE
                for account in accounts_page:
                    address = account['account_id']
                    if not StrKey.is_valid_ed25519_public_key(address) or address in accounts:
                        raise ValueError('Invalid or repeated holder')
                    accounts.add(address)
                    processed_accounts.append(self._process_account(account))

                self.cursor = processed_accounts[-1].account
                self.save_last_event_id(self.cursor)
            else:
                time.sleep(pause)
                pause = min(pause * 2, FAILED_PAGE_MAX_PAUSE)

            accounts_page = self._get_page()

        # Publish once, only after the terminal page. Concurrent readers cannot
        # observe a checkpoint for a partial insert or mix two live views.
        with transaction.atomic():
            _, created = HolderCoverage.objects.get_or_create(
                **key, defaults={'accounts_digest': digest(sorted(accounts))},
            )
            if not created:
                return
            if AssetHolderBalanceSnapshot.objects.filter(
                created_at__date=day, asset_code=self.asset.code, asset_issuer=self.asset.issuer,
            ).exists():
                raise ValueError('Unverified legacy holder rows')
            AssetHolderBalanceSnapshot.objects.bulk_create(processed_accounts, batch_size=5000)
            if timezone.now().date() != day:
                raise ValueError('Holder snapshot crossed UTC midnight')

    def _process_account(self, account: Dict) -> AssetHolderBalanceSnapshot:
        balance = next(
            (
                x for x in account['balances']
                if x.get('asset_code', None) == self.asset.code and x.get('asset_issuer', None) == self.asset.issuer
            ),
            None,
        )
        return AssetHolderBalanceSnapshot(
            account=account['account_id'],
            asset_code=self.asset.code,
            asset_issuer=self.asset.issuer or '',
            balance=balance['balance'],
        )
