import unittest
from unittest.mock import MagicMock, patch

from app.admin import get_celery_pool_status, sync_celery_worker_pool


class TestAdminCeleryPoolSync(unittest.TestCase):
    def test_sync_grows_pool_when_below_desired_target(self):
        fake_celery = MagicMock()
        fake_celery.control.inspect.return_value.stats.return_value = {
            'celery@worker1': {
                'pool': {
                    'max-concurrency': 16,
                    'processes': list(range(100, 116)),
                }
            }
        }

        with patch('app.celery_app.celery', fake_celery):
            res = sync_celery_worker_pool(desired_total=31, max_cap=64)

        self.assertTrue(res['grown'])
        self.assertEqual(res['before'], 16)
        self.assertEqual(res['target'], 31)
        self.assertEqual(res['delta'], 15)
        fake_celery.control.pool_grow.assert_called_once_with(n=15, destination=['celery@worker1'])

    def test_sync_noop_when_pool_already_sufficient(self):
        fake_celery = MagicMock()
        fake_celery.control.inspect.return_value.stats.return_value = {
            'celery@worker1': {
                'pool': {
                    'max-concurrency': 16,
                    'processes': list(range(100, 132)),
                }
            }
        }

        with patch('app.celery_app.celery', fake_celery):
            res = sync_celery_worker_pool(desired_total=31, max_cap=64)

        self.assertFalse(res['grown'])
        self.assertEqual(res['reason'], 'already_sufficient')
        fake_celery.control.pool_grow.assert_not_called()

    def test_sync_respects_max_cap_and_handles_offline_worker(self):
        fake_celery = MagicMock()
        fake_celery.control.inspect.return_value.stats.return_value = {}

        with patch('app.celery_app.celery', fake_celery):
            status = get_celery_pool_status()
            res = sync_celery_worker_pool(desired_total=120, max_cap=64)

        self.assertFalse(status['available'])
        self.assertFalse(res['grown'])
        self.assertEqual(res['target'], 64)
        self.assertEqual(res['reason'], 'worker_unavailable')


if __name__ == '__main__':
    unittest.main()
