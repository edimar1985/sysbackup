import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from app.mysql import (
    MySQLBackupStrategy,
    _build_mysql_compress_cmd,
    _build_mydumper_cmd,
    _has_mysql_events_privilege,
    _write_mysql_defaults_file,
)
from app.restore_strategies import _build_myloader_cmd, _detect_mydumper_dir
from app.utils import compress_directory_with_logging


class TestMysqlOptimizations(unittest.TestCase):
    def test_events_privilege_precheck_omits_events_on_1044(self):
        logs = []
        cursor_ok = MagicMock()
        self.assertTrue(_has_mysql_events_privilege(cursor_ok, 'usr_backup', 'expanded_data', logs.append))
        self.assertEqual(logs, [])

        cursor_denied = MagicMock()
        cursor_denied.execute.side_effect = RuntimeError(1044, "Access denied for user 'usr_backup'@'%' to database 'expanded_data'")
        self.assertFalse(_has_mysql_events_privilege(cursor_denied, 'usr_backup', 'expanded_data', logs.append))
        self.assertTrue(any("Omitindo '--events'" in l and "GRANT EVENT ON *.*" in l for l in logs))

    def test_compress_cmd_prefers_multithread_zstd_and_pigz(self):
        self.assertEqual(_build_mysql_compress_cmd('zstd', threads=4), ['zstd', '-T4', '-1'])
        with patch('app.mysql.shutil.which', side_effect=lambda x: '/usr/bin/pigz' if x == 'pigz' else None):
            self.assertEqual(_build_mysql_compress_cmd('gzip', threads=4), ['pigz', '-p', '4', '-1'])
        with patch('app.mysql.shutil.which', return_value=None):
            self.assertEqual(_build_mysql_compress_cmd('gzip', threads=4), ['gzip', '-1'])
        self.assertIsNone(_build_mysql_compress_cmd('none'))

    def test_mysqldump_uses_large_packet_and_zstd_multithread(self):
        srv = MagicMock()
        srv.host = '10.140.80.225'
        srv.port = 3306
        srv.username = 'usr_backup'
        srv.get_password.return_value = 'secret'

        seen_cmds = []

        class FakeProc:
            def __init__(self, rc=0):
                self.stdout = MagicMock()
                self.stderr = MagicMock()
                self.stderr.readline.return_value = b''
                self._rc = rc

            def poll(self):
                return self._rc

            def wait(self):
                return self._rc

        def fake_popen(cmd, **kwargs):
            seen_cmds.append(cmd)
            return FakeProc(0)

        with tempfile.TemporaryDirectory() as tmpdir:
            logs = []
            with patch('app.mysql.pymysql', None), \
                 patch('app.mysql.shutil.which', side_effect=lambda x: '/usr/bin/mysqldump' if x == 'mysqldump' else None), \
                 patch('app.mysql.subprocess.check_output', return_value='mysqldump  Ver 8.0.36'), \
                 patch('app.mysql.subprocess.Popen', side_effect=fake_popen):
                MySQLBackupStrategy().perform_backup(
                    srv,
                    'svc_expansao_bd',
                    tmpdir,
                    logs.append,
                    compression='zstd',
                )

        self.assertEqual(len(seen_cmds), 2)
        dump_cmd, comp_cmd = seen_cmds
        self.assertIn('--max-allowed-packet=512M', dump_cmd)
        self.assertIn('--net-buffer-length=1048576', dump_cmd)
        self.assertIn('--column-statistics=0', dump_cmd)
        self.assertIn('--events', dump_cmd)
        self.assertEqual(dump_cmd[-1], 'svc_expansao_bd')
        self.assertEqual(comp_cmd, ['zstd', '-T4', '-1'])

    def test_mydumper_cmd_modern_and_legacy_flags(self):
        modern_caps = {
            'has_sync_thread_lock_mode': True,
            'has_trx_tables': True,
            'has_trx_consistency_only': False,
            'has_zstd_compress': True,
            'has_hex_blob': True,
        }
        cmd = _build_mydumper_cmd('/tmp/md.cnf', 'expanded_data', '/tmp/out', 6, 'zstd', False, modern_caps)
        self.assertIn('--defaults-file=/tmp/md.cnf', cmd)
        self.assertIn('--threads', cmd)
        self.assertEqual(cmd[cmd.index('--threads') + 1], '6')
        self.assertIn('--sync-thread-lock-mode=NO_LOCK', cmd)
        self.assertIn('--trx-tables', cmd)
        self.assertIn('--compress=ZSTD', cmd)
        self.assertIn('--hex-blob', cmd)
        self.assertNotIn('--events', cmd)

        legacy_caps = {
            'has_sync_thread_lock_mode': False,
            'has_trx_tables': False,
            'has_trx_consistency_only': True,
            'has_zstd_compress': False,
            'has_hex_blob': False,
        }
        cmd_old = _build_mydumper_cmd('/tmp/md.cnf', 'dbmaster', '/tmp/out', 4, 'zstd', True, legacy_caps)
        self.assertIn('--trx-consistency-only', cmd_old)
        self.assertIn('--no-locks', cmd_old)
        self.assertIn('--compress', cmd_old)
        self.assertIn('--events', cmd_old)

    def test_mydumper_execution_and_defaults_file_cleanup(self):
        srv = MagicMock()
        srv.host = '10.140.80.202'
        srv.port = 3306
        srv.username = 'usr_backup'
        srv.get_password.return_value = 'p@ss"word\\1'

        seen_cmds = []
        created_cnf_paths = []

        class FakeProc:
            def __init__(self, rc=0):
                self.stdout = MagicMock()
                self.stdout.readline.return_value = b''
                self.stderr = MagicMock()
                self.stderr.readline.return_value = b''
                self._rc = rc

            def poll(self):
                return self._rc

            def wait(self):
                return self._rc

        def fake_popen(cmd, **kwargs):
            seen_cmds.append(cmd)
            for arg in cmd:
                if arg.startswith('--defaults-file='):
                    cnf = arg.split('=', 1)[1]
                    created_cnf_paths.append(cnf)
                    self.assertTrue(os.path.exists(cnf))
                    with open(cnf, 'r', encoding='utf-8') as f:
                        content = f.read()
                    self.assertIn('[client]', content)
                    self.assertIn('p@ss\\"word\\\\1', content)
            return FakeProc(0)

        with tempfile.TemporaryDirectory() as tmpdir:
            logs = []
            with patch('app.mysql.pymysql', None), \
                 patch('app.mysql.shutil.which', side_effect=lambda x: '/usr/bin/mydumper' if x == 'mydumper' else None), \
                 patch('app.mysql._get_mydumper_capabilities', return_value={
                     'has_sync_thread_lock_mode': True,
                     'has_trx_tables': True,
                     'has_trx_consistency_only': False,
                     'has_zstd_compress': True,
                     'has_hex_blob': True,
                 }), \
                 patch('app.mysql.subprocess.Popen', side_effect=fake_popen):
                MySQLBackupStrategy().perform_backup(
                    srv,
                    'expanded_data',
                    tmpdir,
                    logs.append,
                    compression='zstd',
                    parallelism=6,
                )

        self.assertEqual(len(seen_cmds), 1)
        self.assertEqual(seen_cmds[0][0], 'mydumper')
        self.assertEqual(len(created_cnf_paths), 1)
        # Arquivo temporário de credenciais DEVE ser removido no finally
        self.assertFalse(os.path.exists(created_cnf_paths[0]))

    def test_detect_mydumper_dir_and_myloader_cmd(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Diretório vazio -> None
            self.assertIsNone(_detect_mydumper_dir(tmpdir))

            # Arquivo único .sql -> None (legado mysqldump)
            sql_path = os.path.join(tmpdir, 'db.sql')
            with open(sql_path, 'w', encoding='utf-8') as f:
                f.write('-- sql')
            self.assertIsNone(_detect_mydumper_dir(tmpdir))

            # Com arquivo metadata -> detecta mydumper
            meta_path = os.path.join(tmpdir, 'metadata')
            with open(meta_path, 'w', encoding='utf-8') as f:
                f.write('# Started dump\n')
            self.assertEqual(_detect_mydumper_dir(tmpdir), tmpdir)

        # Subdiretório único contendo metadata (extração de .zip)
        with tempfile.TemporaryDirectory() as outer:
            inner = os.path.join(outer, 'dump_dir')
            os.makedirs(inner)
            with open(os.path.join(inner, 'metadata'), 'w', encoding='utf-8') as f:
                f.write('# Started dump\n')
            self.assertEqual(_detect_mydumper_dir(outer), inner)

        cmd = _build_myloader_cmd('/tmp/ml.cnf', '/tmp/dump', 'db_restored', threads=6)
        self.assertEqual(cmd[0], 'myloader')
        self.assertIn('--defaults-file=/tmp/ml.cnf', cmd)
        self.assertIn('--directory', cmd)
        self.assertIn('--database', cmd)
        self.assertIn('--overwrite-tables', cmd)
        self.assertEqual(cmd[cmd.index('--threads') + 1], '6')

    def test_compress_directory_uses_zip_stored_for_zst_and_deflated_for_plain(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, 'src')
            os.makedirs(src)
            with open(os.path.join(src, 'chunk.sql.zst'), 'wb') as f:
                f.write(b'\x28\xb5\x2f\xfd' + b'A' * 2048)
            with open(os.path.join(src, 'metadata'), 'w', encoding='utf-8') as f:
                f.write('Started dump\n' * 100)

            logs = []
            zip_out = compress_directory_with_logging(src, os.path.join(tmpdir, 'out'), logs.append)
            self.assertTrue(os.path.exists(zip_out))
            with zipfile.ZipFile(zip_out, 'r') as zf:
                info_zst = zf.getinfo('chunk.sql.zst')
                info_meta = zf.getinfo('metadata')
                self.assertEqual(info_zst.compress_type, zipfile.ZIP_STORED)
                self.assertEqual(info_meta.compress_type, zipfile.ZIP_DEFLATED)


if __name__ == '__main__':
    unittest.main()
