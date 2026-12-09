from datetime import datetime, timezone
from unittest import mock

from django.contrib.sites.models import Site
from django.test import SimpleTestCase

from rest_framework.test import APIClient

from aquarius_bribes.rewards.api import RunVotesSnapshotAPIView
from aquarius_bribes.rewards.tasks import LOAD_VOTES_TASK_ACTIVE_KEY, LOAD_VOTES_TASK_TTL


@mock.patch.object(RunVotesSnapshotAPIView, 'authorization_token', 'snapshot-test-token')
class RunVotesSnapshotAPITests(SimpleTestCase):
    url = '/api/take-votes-snapshot/'

    def setUp(self):
        self.client = APIClient()
        self._patch('django.contrib.sites.models.Site.objects.get_current', return_value=Site(domain='testserver'))
        self.load_votes = self._patch('aquarius_bribes.rewards.tasks.task_load_votes.apply_async')
        self.cache_get = self._patch('aquarius_bribes.rewards.api.cache.get', return_value=False)
        self.cache_set = self._patch('aquarius_bribes.rewards.tasks.cache.set')
        self.snapshots = self._patch('aquarius_bribes.rewards.api.VoteSnapshot.objects.filter')
        self.snapshots.return_value.exists.return_value = False

    def _patch(self, target, **kwargs):
        patcher = mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_options_returns_metadata_without_starting_snapshot(self):
        response = self.client.options(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertIn('POST', response['Allow'])
        self.load_votes.assert_not_called()
        self.cache_get.assert_not_called()
        self.snapshots.assert_not_called()

    def test_post_requires_authorization(self):
        for authorization in ('', 'Bearer wrong-token'):
            with self.subTest(authorization=authorization):
                response = self.client.post(self.url, HTTP_AUTHORIZATION=authorization)

                self.assertEqual(response.status_code, 401)
                self.load_votes.assert_not_called()

    def test_post_starts_snapshot(self):
        response = self.client.post(self.url, HTTP_AUTHORIZATION='Bearer snapshot-test-token')

        self.assertEqual(response.status_code, 200)
        self.load_votes.assert_called_once()

    def _post_at(self, now):
        with mock.patch('aquarius_bribes.rewards.tasks.timezone.now', return_value=now):
            return self.client.post(self.url, HTTP_AUTHORIZATION='Bearer snapshot-test-token')

    def test_post_before_snapshot_minute_takes_snapshot_at_snapshot_minute(self):
        response = self._post_at(datetime(2026, 12, 8, 14, 3, 27, 500, tzinfo=timezone.utc))

        self.assertEqual(response.status_code, 200)
        self.cache_set.assert_called_once_with(LOAD_VOTES_TASK_ACTIVE_KEY, True, LOAD_VOTES_TASK_TTL)
        self.load_votes.assert_called_once_with(
            kwargs={'snapshot_time': datetime(2026, 12, 8, 14, 10, tzinfo=timezone.utc), 'attempt': 1},
            eta=datetime(2026, 12, 8, 14, 12, tzinfo=timezone.utc),
        )

    def test_post_after_snapshot_minute_takes_snapshot_at_current_minute(self):
        response = self._post_at(datetime(2026, 12, 8, 14, 40, 59, tzinfo=timezone.utc))

        self.assertEqual(response.status_code, 200)
        self.cache_set.assert_called_once_with(LOAD_VOTES_TASK_ACTIVE_KEY, True, LOAD_VOTES_TASK_TTL)
        self.load_votes.assert_called_once_with(
            kwargs={'snapshot_time': datetime(2026, 12, 8, 14, 40, tzinfo=timezone.utc), 'attempt': 1},
            eta=datetime(2026, 12, 8, 14, 42, tzinfo=timezone.utc),
        )

    def test_post_rejects_scheduled_snapshot(self):
        flags = {}
        self.cache_get.side_effect = lambda key, default=None: flags.get(key, default)
        self.cache_set.side_effect = lambda key, value, timeout=None: flags.update({key: value})

        first = self._post_at(datetime(2026, 12, 8, 14, 3, tzinfo=timezone.utc))
        second = self._post_at(datetime(2026, 12, 8, 14, 5, tzinfo=timezone.utc))

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 403)
        self.load_votes.assert_called_once()

    def test_post_rejects_running_snapshot(self):
        self.cache_get.return_value = True

        response = self.client.post(self.url, HTTP_AUTHORIZATION='Bearer snapshot-test-token')

        self.assertEqual(response.status_code, 403)
        self.load_votes.assert_not_called()

    def test_post_rejects_existing_snapshot(self):
        self.snapshots.return_value.exists.return_value = True

        response = self.client.post(self.url, HTTP_AUTHORIZATION='Bearer snapshot-test-token')

        self.assertEqual(response.status_code, 403)
        self.load_votes.assert_not_called()

    def test_other_api_options_return_metadata(self):
        for url in ('/api/bribes/', '/api/pending-bribes/'):
            with self.subTest(url=url):
                response = self.client.options(url)

                self.assertEqual(response.status_code, 200)
