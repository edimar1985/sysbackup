import datetime
import os
import tempfile
import unittest
from uuid import uuid4
from unittest.mock import MagicMock, patch

from app import create_app
from app.models import Backup, Server, db
from app.scheduler import auto_recover_pending_and_stuck_tasks


class TestWatchdogLongBackups(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def test_active_celery_backup_over_12h_stays_running(self):
        """Um backup rodando há >12h que ainda está ativo no Celery NÃO pode ser marcado como Failed."""
        srv_id = str(uuid4())
        task_active_14h = str(uuid4())
        task_zombie_2h = str(uuid4())

        with self.app.app_context():
            bkp_ids = []
            try:
                srv = Server(
                    id=srv_id,
                    name=f'TMP_WD_SRV_{srv_id[:6]}',
                    host='10.0.0.50',
                    port=3306,
                    username='usr_backup',
                    password_encrypted='dummy',
                    environment='Production',
                    db_type='mysql',
                )
                db.session.add(srv)
                db.session.flush()

                now_utc = datetime.datetime.utcnow()
                # Backup de 2.6 TB rodando há 14 horas (ativo no Celery)
                b_active = Backup(
                    task_id=task_active_14h,
                    server_id=srv_id,
                    database_name='expanded_data',
                    filename='MYSQL_expanded_data_test',
                    backup_format='sql',
                    mode='logical',
                    backup_type='full',
                    status='Running',
                    started_at=now_utc - datetime.timedelta(hours=14),
                    created_at=now_utc - datetime.timedelta(hours=14),
                )
                # Backup realmente morto há 2h (não está no Celery nem grava em disco)
                b_zombie = Backup(
                    task_id=task_zombie_2h,
                    server_id=srv_id,
                    database_name='zombie_db',
                    filename='MYSQL_zombie_db_test',
                    backup_format='sql',
                    mode='logical',
                    backup_type='full',
                    status='Running',
                    started_at=now_utc - datetime.timedelta(hours=2),
                    created_at=now_utc - datetime.timedelta(hours=2),
                )
                db.session.add_all([b_active, b_zombie])
                db.session.commit()
                bkp_ids.extend([b_active.id, b_zombie.id])

                fake_insp = MagicMock()
                fake_insp.active.return_value = {'celery@worker1': [{'id': task_active_14h}]}
                fake_insp.reserved.return_value = {}
                fake_insp.scheduled.return_value = {}

                fake_celery = MagicMock()
                fake_celery.control.inspect.return_value = fake_insp

                with patch('celery.current_app', fake_celery):
                    auto_recover_pending_and_stuck_tasks(self.app, now_utc)

                db.session.expire_all()
                refreshed_active = db.session.get(Backup, b_active.id)
                refreshed_zombie = db.session.get(Backup, b_zombie.id)

                self.assertEqual(refreshed_active.status, 'Running')
                self.assertIsNone(refreshed_active.error_details)

                self.assertEqual(refreshed_zombie.status, 'Failed')
                self.assertIn('finalizado inesperadamente', refreshed_zombie.error_details)
            finally:
                db.session.rollback()
                if bkp_ids:
                    Backup.query.filter(Backup.id.in_(bkp_ids)).delete(synchronize_session=False)
                Server.query.filter_by(id=srv_id).delete(synchronize_session=False)
                db.session.commit()

    def test_backup_with_recent_disk_activity_stays_running_even_if_inspect_down(self):
        """Se Celery inspect falhar mas o arquivo de saída/log está sendo gravado, mantém Running."""
        srv_id = str(uuid4())
        task_io_50h = str(uuid4())

        with tempfile.TemporaryDirectory() as tmpdir:
            log_name = 'expanded_data.log'
            with open(os.path.join(tmpdir, log_name), 'w', encoding='utf-8') as f:
                f.write('Backup em andamento...\n')

            with self.app.app_context():
                bkp_id = None
                try:
                    srv = Server(
                        id=srv_id,
                        name=f'TMP_WD_IO_{srv_id[:6]}',
                        host='10.0.0.51',
                        port=3306,
                        username='usr_backup',
                        password_encrypted='dummy',
                        environment='Production',
                        db_type='mysql',
                    )
                    db.session.add(srv)
                    db.session.flush()

                    now_utc = datetime.datetime.utcnow()
                    b_io = Backup(
                        task_id=task_io_50h,
                        server_id=srv_id,
                        database_name='expanded_data',
                        filename='MYSQL_expanded_data_io',
                        destination_path=tmpdir,
                        log_file=log_name,
                        backup_format='sql',
                        mode='logical',
                        backup_type='full',
                        status='Running',
                        started_at=now_utc - datetime.timedelta(hours=50),
                        created_at=now_utc - datetime.timedelta(hours=50),
                    )
                    db.session.add(b_io)
                    db.session.commit()
                    bkp_id = b_io.id

                    fake_celery = MagicMock()
                    fake_celery.control.inspect.side_effect = RuntimeError("Celery inspect timeout")

                    with patch('celery.current_app', fake_celery):
                        auto_recover_pending_and_stuck_tasks(self.app, now_utc)

                    db.session.expire_all()
                    refreshed = db.session.get(Backup, bkp_id)
                    self.assertEqual(refreshed.status, 'Running')
                finally:
                    db.session.rollback()
                    if bkp_id:
                        Backup.query.filter_by(id=bkp_id).delete(synchronize_session=False)
                    Server.query.filter_by(id=srv_id).delete(synchronize_session=False)
                    db.session.commit()


if __name__ == '__main__':
    unittest.main()
