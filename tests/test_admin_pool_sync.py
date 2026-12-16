import unittest
from unittest.mock import MagicMock, call, patch

from app.admin import (
    drain_celery_worker,
    get_celery_pool_status,
    get_celery_workers_overview,
    resume_celery_worker,
    sync_celery_worker_pool,
)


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

        with patch('app.admin._get_celery_control_app', return_value=fake_celery):
            res = sync_celery_worker_pool(desired_total=31, max_cap=64)

        self.assertTrue(res['grown'])
        self.assertEqual(res['before'], 16)
        self.assertEqual(res['target'], 31)
        self.assertEqual(res['delta'], 15)
        fake_celery.control.pool_grow.assert_called_once_with(n=15, destination=['celery@worker1'])

    def test_sync_distributes_growth_across_two_balanced_workers(self):
        fake_celery = MagicMock()
        fake_celery.control.inspect.return_value.stats.return_value = {
            'worker1@host1': {'pool': {'max-concurrency': 20, 'processes': list(range(10))}},
            'worker2@host2': {'pool': {'max-concurrency': 20, 'processes': list(range(10))}},
        }

        with patch('app.admin._get_celery_control_app', return_value=fake_celery):
            res = sync_celery_worker_pool(desired_total=31, max_cap=64)

        self.assertTrue(res['grown'])
        self.assertEqual(res['before'], 20)
        self.assertEqual(res['delta'], 11)
        self.assertEqual(
            fake_celery.control.pool_grow.call_args_list,
            [
                call(n=6, destination=['worker1@host1']),
                call(n=5, destination=['worker2@host2']),
            ],
        )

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

        with patch('app.admin._get_celery_control_app', return_value=fake_celery):
            res = sync_celery_worker_pool(desired_total=31, max_cap=64)

        self.assertFalse(res['grown'])
        self.assertEqual(res['reason'], 'already_sufficient')
        fake_celery.control.pool_grow.assert_not_called()

    def test_sync_respects_max_cap_and_handles_offline_worker(self):
        fake_celery = MagicMock()
        fake_celery.control.inspect.return_value.stats.return_value = {}

        with patch('app.admin._get_celery_control_app', return_value=fake_celery), \
             patch('app.admin._fetch_workers_from_flower', return_value=({}, {}, {})):
            status = get_celery_pool_status()
            res = sync_celery_worker_pool(desired_total=120, max_cap=64)

        self.assertFalse(status['available'])
        self.assertFalse(res['grown'])
        self.assertEqual(res['target'], 64)
        self.assertEqual(res['reason'], 'worker_unavailable')

    def test_workers_overview_and_zero_downtime_drain_resume(self):
        fake_celery = MagicMock()
        insp = fake_celery.control.inspect.return_value
        insp.stats.return_value = {
            'worker1@h1': {'pool': {'max-concurrency': 20, 'processes': [1, 2, 3, 4]}},
            'worker2@h2': {'pool': {'max-concurrency': 20, 'processes': [5, 6, 7, 8]}},
        }
        insp.active.return_value = {
            'worker1@h1': [
                {'id': 'abcdef12-0000', 'name': 'app.tasks.perform_backup', 'args': ['id', 'srv', 'expanded_data']}
            ],
            'worker2@h2': [],
        }
        insp.active_queues.return_value = {
            'worker1@h1': [{'name': 'queue_logical'}, {'name': 'queue_physical'}, {'name': 'queue_maintenance'}],
            'worker2@h2': [{'name': 'queue_logical'}, {'name': 'queue_physical'}, {'name': 'queue_maintenance'}],
        }

        with patch('app.admin._get_celery_control_app', return_value=fake_celery):
            ov = get_celery_workers_overview()
            self.assertTrue(ov['available'])
            self.assertEqual(ov['worker_count'], 2)
            self.assertEqual(ov['active_worker_count'], 2)
            self.assertEqual(ov['total_processes'], 8)
            self.assertEqual(ov['workers'][0]['active_tasks'][0]['label'], 'perform_backup:expanded_data')

            # Drenar worker1 com worker2 ativo deve funcionar sem exigir force
            drain_res = drain_celery_worker('worker1@h1')
            self.assertTrue(drain_res['ok'])
            self.assertEqual(len(drain_res['cancelled_queues']), 3)
            self.assertEqual(fake_celery.control.cancel_consumer.call_count, 3)

            # Reativar worker1 deve restaurar todas as 3 filas
            resume_res = resume_celery_worker('worker1@h1')
            self.assertTrue(resume_res['ok'])
            self.assertEqual(fake_celery.control.add_consumer.call_count, 3)

    def test_drain_last_active_worker_requires_force(self):
        fake_celery = MagicMock()
        insp = fake_celery.control.inspect.return_value
        insp.stats.return_value = {
            'worker1@h1': {'pool': {'max-concurrency': 20, 'processes': [1, 2, 3, 4]}},
        }
        insp.active.return_value = {'worker1@h1': []}
        insp.active_queues.return_value = {
            'worker1@h1': [{'name': 'queue_logical'}],
        }

        with patch('app.admin._get_celery_control_app', return_value=fake_celery):
            res_blocked = drain_celery_worker('worker1@h1', force=False)
            self.assertFalse(res_blocked['ok'])
            self.assertTrue(res_blocked.get('requires_force'))
            fake_celery.control.cancel_consumer.assert_not_called()

            res_forced = drain_celery_worker('worker1@h1', force=True)
            self.assertTrue(res_forced['ok'])
            fake_celery.control.cancel_consumer.assert_called_once_with('queue_logical', destination=['worker1@h1'])

    def test_workers_overview_falls_back_to_flower_when_inspect_empty(self):
        fake_celery = MagicMock()
        fake_celery.control.inspect.return_value.stats.return_value = {}
        flower_fallback = (
            {'worker1@h1': {'pool': {'max-concurrency': 20, 'processes': [1, 2, 3, 4]}}},
            {'worker1@h1': []},
            {'worker1@h1': [{'name': 'queue_logical'}]},
        )
        with patch('app.admin._get_celery_control_app', return_value=fake_celery), \
             patch('app.admin._fetch_workers_from_flower', return_value=flower_fallback):
            ov = get_celery_workers_overview()
        self.assertTrue(ov['available'])
        self.assertEqual(ov['worker_count'], 1)
        self.assertEqual(ov['workers'][0]['name'], 'worker1@h1')

    def test_celery_always_eager_disabled_when_redis_broker_configured(self):
        import os
        from celery import current_app as celery_default_app
        from app import create_app

        with patch.dict(os.environ, {
            'CELERY_BROKER_URL': 'redis://sis_bkprest_redis:6379/0',
            'CELERY_TASK_ALWAYS_EAGER': '',
        }, clear=False):
            create_app()
            self.assertFalse(celery_default_app.conf.task_always_eager)
            self.assertEqual(celery_default_app.conf.broker_url, 'redis://sis_bkprest_redis:6379/0')


if __name__ == '__main__':
    unittest.main()
