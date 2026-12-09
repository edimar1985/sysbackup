import datetime
import unittest
from uuid import uuid4
from unittest.mock import patch

from app import create_app
from app.models import (
    AuditLog,
    Backup,
    BackupDetail,
    BackupExplorer,
    Migration,
    Restore,
    SandboxTest,
    Schedule,
    Server,
    ServerSpecsHistory,
    TableExport,
    User,
    db,
    user_schedules,
    user_servers,
)


class TestDeleteServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def test_delete_server_with_all_dependencies(self):
        """Garante exclusão sem ForeignKeyViolation mesmo com todas as tabelas filhas populadas."""
        server_id = str(uuid4())
        restore_task_id = str(uuid4())
        mig_task_id = str(uuid4())
        export_task_id = str(uuid4())
        sandbox_task_id = str(uuid4())
        explorer_task_id = str(uuid4())
        backup_parent_task_id = str(uuid4())
        backup_child_task_id = str(uuid4())

        with patch('app.routes.is_configured', return_value=True):
            with self.app.app_context():
                admin_user = User.query.filter_by(username='admin').first() or User.query.first()
                self.assertIsNotNone(admin_user, "É necessário ao menos 1 usuário no banco para o teste.")

                restore_id = None
                try:
                    # 1. Cria servidor temporário
                    srv = Server(
                        id=server_id,
                        name=f'TMP_DELETE_TEST_{server_id[:8]}',
                        host='127.0.0.1',
                        port=5432,
                        username='postgres',
                        password_encrypted='dummy',
                        environment='Development',
                        db_type='postgres',
                    )
                    db.session.add(srv)
                    db.session.flush()

                    # 2. Vínculo user_servers
                    db.session.execute(
                        user_servers.insert().values(user_id=admin_user.id, server_id=server_id)
                    )

                    # 3. Agendamento + vínculo user_schedules
                    sched = Schedule(
                        name=f'TMP_SCHED_{server_id[:8]}',
                        server_id=server_id,
                        database_names='postgres',
                        mode='logical',
                        backup_type='full',
                    )
                    db.session.add(sched)
                    db.session.flush()

                    db.session.execute(
                        user_schedules.insert().values(user_id=admin_user.id, schedule_id=sched.id)
                    )

                    # 4. Backup pai + Backup filho (auto-referência parent_backup_id + schedule_id)
                    bkp_parent = Backup(
                        task_id=backup_parent_task_id,
                        server_id=server_id,
                        schedule_id=sched.id,
                        database_name='ALL',
                        filename='TMP_FULL_CLUSTER_20261202-120000.zip',
                        backup_format='zip',
                        mode='physical',
                        backup_type='full',
                        status='Success',
                    )
                    db.session.add(bkp_parent)
                    db.session.flush()

                    bkp_child = Backup(
                        task_id=backup_child_task_id,
                        server_id=server_id,
                        schedule_id=sched.id,
                        database_name='ALL',
                        filename='TMP_FULL_CLUSTER_20261202-130000.zip',
                        backup_format='zip',
                        mode='physical',
                        backup_type='diff',
                        parent_backup_id=bkp_parent.id,
                        status='Success',
                    )
                    db.session.add(bkp_child)
                    db.session.flush()

                    # 5. Dependentes do backup
                    db.session.add(
                        BackupDetail(
                            backup_id=bkp_parent.id,
                            table_name='public.sample',
                            row_count=10,
                            table_size_bytes=1024,
                        )
                    )
                    db.session.add(
                        SandboxTest(
                            task_id=sandbox_task_id,
                            backup_id=bkp_parent.id,
                            status='Success',
                        )
                    )
                    db.session.add(
                        BackupExplorer(
                            task_id=explorer_task_id,
                            backup_id=bkp_parent.id,
                            temp_db_name='tmp_exp_db',
                            expires_at=datetime.datetime.utcnow() + datetime.timedelta(hours=1),
                            status='Ready',
                        )
                    )

                    # 6. Restore vinculado ao servidor e ao backup
                    rest = Restore(
                        task_id=restore_task_id,
                        backup_id=bkp_parent.id,
                        server_id=server_id,
                        source_filename=bkp_parent.filename,
                        new_db_name='tmp_restored_db',
                        status='Success',
                    )
                    db.session.add(rest)
                    db.session.flush()
                    restore_id = rest.id

                    # 7. Migration, TableExport e ServerSpecsHistory
                    db.session.add(
                        Migration(
                            task_id=mig_task_id,
                            source_server_id=server_id,
                            source_database_name='postgres',
                            destination_server_id=server_id,
                            new_db_name='tmp_mig_db',
                            new_db_owner='postgres',
                            status='Success',
                        )
                    )
                    db.session.add(
                        TableExport(
                            task_id=export_task_id,
                            server_id=server_id,
                            database_name='postgres',
                            schema_name='public',
                            table_name='sample',
                            export_format='csv',
                            filename='sample.csv',
                            status='Success',
                        )
                    )
                    db.session.add(
                        ServerSpecsHistory(
                            server_id=server_id,
                            specs='{"cpu": 4}',
                        )
                    )
                    db.session.commit()

                    # 8. Executa POST /server/delete/<server_id> como usuário logado
                    client = self.app.test_client()
                    with client.session_transaction() as sess:
                        sess['_user_id'] = str(admin_user.id)
                        sess['_fresh'] = True

                    resp = client.post(
                        f'/server/delete/{server_id}',
                        headers={
                            'Content-Type': 'application/json',
                            'X-Requested-With': 'XMLHttpRequest',
                        },
                    )
                    self.assertEqual(resp.status_code, 200, msg=resp.get_data(as_text=True))
                    payload = resp.get_json()
                    self.assertEqual(payload.get('status'), 'success')

                    # 9. Verifica que servidor e dependentes obrigatórios foram removidos
                    db.session.expire_all()
                    self.assertIsNone(Server.query.get(server_id))
                    self.assertEqual(Backup.query.filter_by(server_id=server_id).count(), 0)
                    self.assertEqual(Schedule.query.filter_by(server_id=server_id).count(), 0)
                    self.assertEqual(Migration.query.filter_by(task_id=mig_task_id).count(), 0)
                    self.assertEqual(TableExport.query.filter_by(task_id=export_task_id).count(), 0)
                    self.assertEqual(ServerSpecsHistory.query.filter_by(server_id=server_id).count(), 0)

                    # 10. Verifica que histórico de restore foi preservado com FKs nulas
                    preserved_restore = Restore.query.get(restore_id)
                    self.assertIsNotNone(preserved_restore)
                    self.assertIsNone(preserved_restore.server_id)
                    self.assertIsNone(preserved_restore.backup_id)
                finally:
                    # Limpa registros de teste remanescentes (restore preservado e audit_log)
                    db.session.rollback()
                    if restore_id:
                        Restore.query.filter_by(id=restore_id).delete(synchronize_session=False)
                    AuditLog.query.filter_by(target_id=server_id).delete(synchronize_session=False)
                    db.session.commit()


if __name__ == '__main__':
    unittest.main()
