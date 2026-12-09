import datetime
import unittest
from uuid import uuid4
from unittest.mock import patch

from app import create_app
from app.models import Backup, Migration, Restore, Schedule, Server, db


class TestMonitoringApiV1(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def test_requires_authentication(self):
        with patch('app.routes.is_configured', return_value=True):
            with self.app.app_context():
                client = self.app.test_client()
                res = client.get('/api/v1/backups/status')
                self.assertEqual(res.status_code, 401)

    def test_daily_monitoring_payload_and_metrics(self):
        srv_ok_id = str(uuid4())
        srv_err_id = str(uuid4())
        test_date = '2026-12-06'
        # 2026-12-06 10:00:00 America/Sao_Paulo == 2026-12-06 13:00:00 UTC
        created_utc = datetime.datetime(2026, 12, 6, 13, 0, 0)

        with patch('app.routes.is_configured', return_value=True):
            with self.app.app_context():
                created_backup_ids = []
                created_restore_ids = []
                created_migration_ids = []
                created_schedule_ids = []
                try:
                    srv_ok = Server(
                        id=srv_ok_id,
                        name=f'ZBX_OK_{srv_ok_id[:6]}',
                        host='10.0.0.10',
                        port=5432,
                        username='postgres',
                        password_encrypted='dummy',
                        environment='Production',
                        db_type='postgres',
                    )
                    srv_err = Server(
                        id=srv_err_id,
                        name=f'ZBX_ERR_{srv_err_id[:6]}',
                        host='10.0.0.11',
                        port=5432,
                        username='postgres',
                        password_encrypted='dummy',
                        environment='Production',
                        db_type='postgres',
                    )
                    db.session.add_all([srv_ok, srv_err])
                    db.session.flush()

                    sched = Schedule(
                        name=f'ZBX_SCHED_{srv_ok_id[:6]}',
                        server_id=srv_ok_id,
                        database_names='ALL',
                        mode='physical',
                        backup_type='full',
                        is_active=True,
                    )
                    db.session.add(sched)
                    db.session.flush()
                    created_schedule_ids.append(sched.id)

                    b1 = Backup(
                        task_id=str(uuid4()),
                        server_id=srv_ok_id,
                        database_name='ALL',
                        filename='ZBX_OK_FULL_CLUSTER_20261206-100000.zip',
                        backup_format='zip',
                        mode='physical',
                        backup_type='full',
                        status='Success',
                        size_bytes=1024 * 1024 * 50,
                        created_at=created_utc,
                    )
                    b2 = Backup(
                        task_id=str(uuid4()),
                        server_id=srv_ok_id,
                        database_name='ALL',
                        filename='ZBX_OK_WAL_20261206-101000.zip',
                        backup_format='zip',
                        mode='wal',
                        backup_type='log',
                        status='Success',
                        size_bytes=1024 * 1024 * 5,
                        created_at=created_utc + datetime.timedelta(minutes=10),
                    )
                    b3 = Backup(
                        task_id=str(uuid4()),
                        server_id=srv_err_id,
                        database_name='vendas',
                        filename='ZBX_ERR_vendas_20261206-102000.zip',
                        backup_format='zip',
                        mode='logical',
                        backup_type='full',
                        status='Failed',
                        error_details='connection refused',
                        created_at=created_utc + datetime.timedelta(minutes=20),
                    )
                    b4 = Backup(
                        task_id=str(uuid4()),
                        server_id=srv_ok_id,
                        database_name='clientes',
                        filename='ZBX_OK_clientes_20261206-103000.zip',
                        backup_format='zip',
                        mode='logical',
                        backup_type='full',
                        status='Running',
                        percentage=60,
                        started_at=datetime.datetime.utcnow() - datetime.timedelta(seconds=30),
                        created_at=created_utc + datetime.timedelta(minutes=30),
                    )
                    db.session.add_all([b1, b2, b3, b4])
                    db.session.flush()
                    created_backup_ids.extend([b1.id, b2.id, b3.id, b4.id])

                    rest = Restore(
                        task_id=str(uuid4()),
                        server_id=srv_ok_id,
                        backup_id=b1.id,
                        new_db_name='restore_zbx_test',
                        status='Success',
                        created_at=created_utc,
                    )
                    mig = Migration(
                        task_id=str(uuid4()),
                        source_server_id=srv_ok_id,
                        source_database_name='vendas',
                        destination_server_id=srv_err_id,
                        new_db_name='vendas_mig',
                        new_db_owner='postgres',
                        status='Failed',
                        created_at=created_utc,
                    )
                    db.session.add_all([rest, mig])
                    db.session.flush()
                    created_restore_ids.append(rest.id)
                    created_migration_ids.append(mig.id)
                    db.session.commit()

                    client = self.app.test_client()
                    headers = {'X-API-Key': 'sJl3s3CnHuces'}

                    # 1. Payload geral do dia 2026-12-06 (contém 1 falha -> CRITICAL / 2)
                    res = client.get(f'/api/v1/backups/status?date={test_date}', headers=headers)
                    self.assertEqual(res.status_code, 200)
                    data = res.get_json()
                    self.assertEqual(data['status'], 'ok')
                    self.assertEqual(data['date'], test_date)
                    self.assertEqual(data['overall_status'], 'CRITICAL')
                    self.assertEqual(data['overall_status_code'], 2)
                    self.assertGreaterEqual(data['daily']['success'], 2)
                    self.assertGreaterEqual(data['daily']['failed'], 1)
                    self.assertGreaterEqual(data['running_now']['count'], 1)
                    self.assertIn('by_process', data['daily'])
                    self.assertIn('related_jobs', data)
                    self.assertIn('summary', data)
                    self.assertIn('failed_backups', data)

                    # 2. Filtro por servidor OK (0 falhas de backup, 1 migration failed -> WARNING / 1)
                    res_ok_srv = client.get(
                        f'/api/v1/backups/status?date={test_date}&server={srv_ok.name}',
                        headers=headers,
                    )
                    self.assertEqual(res_ok_srv.status_code, 200)
                    ok_data = res_ok_srv.get_json()
                    self.assertEqual(ok_data['daily']['total'], 3)
                    self.assertEqual(ok_data['daily']['success'], 2)
                    self.assertEqual(ok_data['daily']['failed'], 0)
                    self.assertEqual(ok_data['daily']['running'], 1)
                    self.assertEqual(ok_data['daily']['by_process']['physical']['success'], 1)
                    self.assertEqual(ok_data['daily']['by_process']['wal']['success'], 1)
                    self.assertEqual(ok_data['daily']['by_process']['logical']['running'], 1)
                    self.assertEqual(ok_data['related_jobs']['restores']['success'], 1)
                    self.assertEqual(ok_data['related_jobs']['migrations']['failed'], 1)
                    self.assertEqual(ok_data['overall_status'], 'WARNING')
                    self.assertEqual(ok_data['overall_status_code'], 1)

                    # 3. Métricas escalares para Zabbix (?metric=...)
                    res_m_fail = client.get(
                        f'/api/v1/backups/status?date={test_date}&server_id={srv_err_id}&metric=failed',
                        headers=headers,
                    )
                    self.assertEqual(res_m_fail.status_code, 200)
                    self.assertEqual(res_m_fail.data.decode('utf-8').strip(), '1')

                    res_m_code = client.get(
                        f'/api/v1/backups/status?date={test_date}&server_id={srv_err_id}&metric=status_code',
                        headers=headers,
                    )
                    self.assertEqual(res_m_code.status_code, 200)
                    self.assertEqual(res_m_code.data.decode('utf-8').strip(), '2')

                    res_m_run = client.get(
                        f'/api/v1/backups/status?date={test_date}&server_id={srv_ok_id}&metric=running',
                        headers=headers,
                    )
                    self.assertEqual(res_m_run.status_code, 200)
                    self.assertEqual(res_m_run.data.decode('utf-8').strip(), '1')

                    # 4. Métrica inválida retorna 400 com lista de métricas disponíveis
                    res_invalid = client.get(
                        f'/api/v1/backups/status?date={test_date}&metric=invalida_xyz',
                        headers=headers,
                    )
                    self.assertEqual(res_invalid.status_code, 400)
                    self.assertIn('available_metrics', res_invalid.get_json())

                    # 5. Dia sem backups nem jobs rodando -> WARNING (1)
                    res_empty = client.get(
                        f'/api/v1/backups/status?date=2020-01-01&server_id={srv_err_id}',
                        headers=headers,
                    )
                    self.assertEqual(res_empty.status_code, 200)
                    empty_data = res_empty.get_json()
                    self.assertEqual(empty_data['daily']['total'], 0)
                    self.assertEqual(empty_data['overall_status'], 'WARNING')
                    self.assertEqual(empty_data['overall_status_code'], 1)
                finally:
                    db.session.rollback()
                    if created_restore_ids:
                        Restore.query.filter(Restore.id.in_(created_restore_ids)).delete(synchronize_session=False)
                    if created_migration_ids:
                        Migration.query.filter(Migration.id.in_(created_migration_ids)).delete(synchronize_session=False)
                    if created_backup_ids:
                        Backup.query.filter(Backup.id.in_(created_backup_ids)).delete(synchronize_session=False)
                    if created_schedule_ids:
                        Schedule.query.filter(Schedule.id.in_(created_schedule_ids)).delete(synchronize_session=False)
                    Server.query.filter(Server.id.in_([srv_ok_id, srv_err_id])).delete(synchronize_session=False)
                    db.session.commit()


if __name__ == '__main__':
    unittest.main()
