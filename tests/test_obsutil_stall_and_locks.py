import os
import sys
import unittest
from unittest.mock import MagicMock, patch

from app.cloud_service import _run_obsutil_with_stall_detection
from app.tasks.backup import collect_server_specs_via_ssh


class TestObsutilStallDetection(unittest.TestCase):
    def test_completes_normally_with_carriage_return_progress(self):
        """Processos que emitem progresso com \\r e finalizam com 0 não disparam falso stall."""
        cmd = [
            sys.executable,
            '-c',
            'import sys, time; '
            'sys.stdout.write("10%\\r"); sys.stdout.flush(); time.sleep(0.1); '
            'sys.stdout.write("100%\\nUpload OK\\n"); sys.stdout.flush()'
        ]
        lines = []
        rc, buf = _run_obsutil_with_stall_detection(
            cmd,
            env=os.environ.copy(),
            log_callback=lines.append,
            stall_timeout_seconds=3.0,
            poll_interval=0.05,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(any('Upload OK' in l for l in lines))
        self.assertTrue(any('100%' in l for l in buf))

    def test_terminates_stalled_process_after_timeout(self):
        """Processo congelado sem nenhuma saída deve ser encerrado ao atingir stall_timeout_seconds."""
        cmd = [
            sys.executable,
            '-c',
            'import time; time.sleep(30)'
        ]
        with self.assertRaises(TimeoutError) as ctx:
            _run_obsutil_with_stall_detection(
                cmd,
                env=os.environ.copy(),
                log_callback=lambda _: None,
                stall_timeout_seconds=0.4,
                poll_interval=0.05,
            )
        self.assertIn('inatividade/travamento', str(ctx.exception))


class TestCollectServerSpecsSshSafety(unittest.TestCase):
    def test_ssh_commands_are_non_interactive_with_timeout_and_closed_stdin(self):
        """Garante que collect_server_specs_via_ssh usa sudo -n, psql -w, timeout e fecha stdin."""
        executed = []
        stdin_mocks = []
        channel_timeouts = []

        def fake_exec_command(cmd, timeout=None, environment=None):
            executed.append((cmd, timeout, environment))
            stdin = MagicMock()
            stdin_mocks.append(stdin)

            stdout = MagicMock()
            stdout.read.return_value = b'ok'
            stdout.channel = MagicMock()
            stdout.channel.settimeout.side_effect = lambda t: channel_timeouts.append(('out', t))

            stderr = MagicMock()
            stderr.read.return_value = b''
            stderr.channel = MagicMock()
            stderr.channel.settimeout.side_effect = lambda t: channel_timeouts.append(('err', t))
            return stdin, stdout, stderr

        fake_ssh = MagicMock()
        fake_ssh.exec_command.side_effect = fake_exec_command

        fake_server = MagicMock()
        fake_server.host = '10.146.17.166'
        fake_server.ssh_port = 22
        fake_server.ssh_user = 'postgres'
        fake_server.port = 5432
        fake_server.username = 'postgres'
        fake_server.get_ssh_key.return_value = None
        fake_server.get_ssh_password.return_value = 'secret'
        fake_server.get_password.return_value = 'pgsecret'

        with patch('paramiko.SSHClient', return_value=fake_ssh):
            specs = collect_server_specs_via_ssh(fake_server)

        self.assertIsInstance(specs, dict)
        self.assertGreater(len(executed), 10)
        for cmd, timeout, _env in executed:
            self.assertIsNotNone(timeout, f"Comando sem timeout: {cmd}")
            self.assertLessEqual(timeout, 15, f"Timeout excessivo em: {cmd}")
            if 'sudo ' in cmd:
                self.assertIn('sudo -n ', cmd, f"sudo interativo encontrado: {cmd}")
            if cmd.startswith('psql '):
                self.assertIn('psql -w ', cmd, f"psql sem -w encontrado: {cmd}")

        for stdin in stdin_mocks:
            stdin.close.assert_called_once()
        self.assertTrue(len(channel_timeouts) >= len(executed) * 2)
        fake_ssh.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
