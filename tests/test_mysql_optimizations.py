import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app.mysql import MySQLBackupStrategy, _build_mysql_compress_cmd, _has_mysql_events_privilege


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
                 patch('app.mysql.shutil.which', return_value='/usr/bin/mysqldump'), \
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


if __name__ == '__main__':
    unittest.main()
