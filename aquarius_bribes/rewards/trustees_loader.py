import time
from typing import Dict, List

from django.core.cache import cache

from stellar_sdk import Asset
from stellar_sdk.exceptions import BadResponseError, ConnectionError

from aquarius_bribes.bribes.utils import get_horizon
from aquarius_bribes.rewards.models import AssetHolderBalanceSnapshot

# A page that fails to load is retried after a pause that doubles from the
# initial value up to the maximum. After this many failed pages in a row,
# about 30 minutes of retries, the snapshot gives up; a page that loads resets
# the count.
MAX_CONSECUTIVE_FAILED_PAGES = 60
FAILED_PAGE_INITIAL_PAUSE = 1
FAILED_PAGE_MAX_PAUSE = 30


class TrusteesPageLoadError(Exception):
    pass


class TrusteesLoader(object):
    def __init__(
        self, asset: Asset, last_id_cache_key: str = None, last_id_cache_timeout: int = 60 * 60 * 12,
    ):
        self.asset = asset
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

            last_id = self.load_last_event_id()
            if last_id:
                page_builder = page_builder.cursor(last_id)

            return page_builder.call()['_embedded']['records']
        except (BadResponseError, ConnectionError):
            return None

    def make_balances_spanshot(self):
        accounts_page = self._get_page()
        processed_accounts = []
        failed_pages = 0
        pause = FAILED_PAGE_INITIAL_PAUSE
        while accounts_page or accounts_page is None:
            if accounts_page is not None:
                failed_pages = 0
                pause = FAILED_PAGE_INITIAL_PAUSE
                for account in accounts_page:
                    processed_accounts.append(self._process_account(account))

                self.save_last_event_id(processed_accounts[-1].account)
            else:
                failed_pages += 1
                if failed_pages >= MAX_CONSECUTIVE_FAILED_PAGES:
                    raise TrusteesPageLoadError(
                        '{0} consecutive pages of {1}:{2} holders failed to load'.format(
                            failed_pages, self.asset.code, self.asset.issuer,
                        ),
                    )
                time.sleep(pause)
                pause = min(pause * 2, FAILED_PAGE_MAX_PAUSE)

            accounts_page = self._get_page()

        AssetHolderBalanceSnapshot.objects.bulk_create(processed_accounts, batch_size=5000)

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
