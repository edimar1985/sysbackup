import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app.postgres import PostgresBackupStrategy


class TestPhysicalFallbackRegression(unittest.TestCase):
    def test_incremental_fallback_to_full_updates_process_and_does_not_raise_false_exit_code_1(self):
        """
        Regressão: quando pg_basebackup incremental falha (ex: summarize_wal desabilitado)
        e o fallback FULL conclui com returncode == 0, o processo final DEVE apontar para
        proc_full para que a checagem final não lance falso 'Exit Code 1'.
        """
        srv = MagicMock()
        srv.id = 'srv-pg06'
        srv.host = '10.140.17.85'
        srv.port = 5432
        srv.username = 'postgres'
        srv.get_password.return_value = 'secret'

        new_backup = MagicMock()
        new_backup.id = 99999
        new_backup.backup_type = 'diff'
        new_backup.parent_backup_id = 12345

        parent_backup = MagicMock()
        parent_backup.id = 12345
        parent_backup.backup_type = 'full'
        parent_backup.manifest_json = '{"PostgreSQL-Backup-Manifest-Version": 2}'

        class FakeProc:
            def __init__(self, rc, stderr_lines):
                self.returncode = rc
                self.stdout = MagicMock()
                self.stderr = MagicMock()
                self.stderr.readline.side_effect = [ln.encode('utf-8') for ln in stderr_lines] + [b'']

            def wait(self):
                return self.returncode

        popen_calls = []

        def fake_popen(cmd, **kwargs):
            popen_calls.append(cmd)
            if '--incremental' in cmd:
                return FakeProc(1, [
                    'pg_basebackup: error: could not initiate base backup: ERROR:  incremental backups cannot be taken unless WAL summarization is enabled\n'
                ])
            return FakeProc(0, [
                'pg_basebackup: base backup completed\n'
            ])

        logs = []
        with tempfile.TemporaryDirectory() as tmpdir:
            parent_dir = os.path.join(tmpdir, 'parent_full')
            os.makedirs(parent_dir, exist_ok=True)
            with open(os.path.join(parent_dir, 'backup_manifest'), 'w', encoding='utf-8') as mf:
                mf.write('{"PostgreSQL-Backup-Manifest-Version": 2}')

            parent_backup.destination_path = tmpdir
            parent_backup.filename = 'parent_full'
            parent_backup.cloud_storage_id = None

            out_dir = os.path.join(tmpdir, 'out_backup')
            os.makedirs(out_dir, exist_ok=True)

            fake_query = MagicMock()
            fake_query.filter.return_value.order_by.return_value.first.return_value = parent_backup
            fake_backup_cls = MagicMock()
            fake_backup_cls.query = fake_query

            with patch('app.postgres.Backup', fake_backup_cls), \
                 patch('app.postgres.db') as mock_db, \
                 patch('app.postgres.update_log'), \
                 patch('app.postgres._get_pg_command', return_value='/usr/lib/postgresql/18/bin/pg_basebackup'), \
                 patch('app.postgres.get_config', side_effect=lambda k, d=None: d), \
                 patch('app.postgres.wrap_command_with_cpu_limits', side_effect=lambda cmd, **kw: cmd), \
                 patch('app.postgres.subprocess.Popen', side_effect=fake_popen):
                # Não deve lançar Exception('Erro no processo de backup (Exit Code 1): Verifique o log.')
                PostgresBackupStrategy().perform_backup(
                    server=srv,
                    db_name='ALL',
                    backup_filepath=out_dir,
                    log_callback=logs.append,
                    mode='physical',
                    version_to_use='18',
                    compression='zstd',
                    new_backup=new_backup,
                    instance_path=tmpdir,
                    task_id='test-task-fallback',
                )

        self.assertEqual(len(popen_calls), 2)
        self.assertIn('--incremental', popen_calls[0])
        self.assertNotIn('--incremental', popen_calls[1])
        self.assertEqual(new_backup.backup_type, 'full')
        self.assertIsNone(new_backup.parent_backup_id)
        self.assertTrue(any('Backup FULL de Fallback concluído com sucesso!' in ln for ln in logs))


if __name__ == '__main__':
    unittest.main()
