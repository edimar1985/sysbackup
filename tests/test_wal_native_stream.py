import io
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app.postgres import (
    _build_native_ssh_cmd,
    _collect_wals_via_native_ssh_tar,
    _remove_wals_via_native_ssh_batch,
    _sanitize_wal_filenames,
)


def _make_mock_server(ssh_key=None, ssh_password="secret"):
    srv = MagicMock()
    srv.host = "10.140.17.10"
    srv.ssh_port = 22
    srv.ssh_user = "postgres"
    srv.get_ssh_key.return_value = ssh_key
    srv.get_ssh_password.return_value = ssh_password
    return srv


class TestWalNativeStream(unittest.TestCase):
    def test_sanitize_wal_filenames_rejects_traversal(self):
        names = [
            "000000010000000100000001",
            "00000002.history",
            "../etc/passwd",
            "sub/file",
            "bad\\file",
            "..",
            ".",
            "",
        ]
        self.assertEqual(
            _sanitize_wal_filenames(names),
            ["000000010000000100000001", "00000002.history"],
        )

    def test_build_native_ssh_cmd_with_key_and_password(self):
        srv_key = _make_mock_server(ssh_key="-----BEGIN OPENSSH PRIVATE KEY-----\nTEST\n-----END OPENSSH PRIVATE KEY-----", ssh_password=None)
        with patch("app.postgres.shutil.which", side_effect=lambda x: f"/usr/bin/{x}"):
            cmd, env, key_file = _build_native_ssh_cmd(srv_key)
        try:
            self.assertIsNotNone(cmd)
            self.assertIsNone(env)
            self.assertTrue(os.path.exists(key_file))
            self.assertIn("-i", cmd)
            self.assertIn("BatchMode=yes", cmd)
            self.assertIn("aes128-gcm@openssh.com,chacha20-poly1305@openssh.com,aes128-ctr", cmd)
            self.assertEqual(cmd[-1], "postgres@10.140.17.10")
        finally:
            if key_file and os.path.exists(key_file):
                os.remove(key_file)

        srv_pwd = _make_mock_server(ssh_key=None, ssh_password="my_ssh_password")
        with patch("app.postgres.shutil.which", side_effect=lambda x: f"/usr/bin/{x}"):
            cmd2, env2, key_file2 = _build_native_ssh_cmd(srv_pwd)
        self.assertIsNone(key_file2)
        self.assertEqual(cmd2[:2], ["sshpass", "-e"])
        self.assertEqual(env2["SSHPASS"], "my_ssh_password")
        self.assertNotIn("my_ssh_password", " ".join(cmd2))

    def test_collect_wals_via_native_ssh_tar_streams_and_handles_vanished_file(self):
        """Simula OpenSSH remoto gerando um stream tar real a partir da lista NUL em stdin,
        inclusive com 1 arquivo desaparecido (GNU tar rc=1)."""
        src_dir = tempfile.mkdtemp(prefix="wal_src_")
        dst_dir = tempfile.mkdtemp(prefix="wal_dst_")
        try:
            wal1 = "0000000100000DDA00000001"
            wal2 = "0000000100000DDA00000002"
            wal_missing = "0000000100000DDA00000003"
            with open(os.path.join(src_dir, wal1), "wb") as f:
                f.write(b"A" * 4096)
            with open(os.path.join(src_dir, wal2), "wb") as f:
                f.write(b"B" * 4096)

            # Script Python que imita o lado remoto `tar -C <src_dir> -cf - --null -T -`
            fake_remote_script = (
                "import os, sys, tarfile\n"
                f"src = {src_dir!r}\n"
                "names = [n.decode('utf-8') for n in sys.stdin.buffer.read().split(b'\\x00') if n]\n"
                "missing = 0\n"
                "with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as tf:\n"
                "    for n in names:\n"
                "        p = os.path.join(src, n)\n"
                "        if os.path.exists(p):\n"
                "            tf.add(p, arcname=n)\n"
                "        else:\n"
                "            missing += 1\n"
                "            sys.stderr.write(f'tar: {n}: Cannot stat: No such file\\n')\n"
                "sys.exit(1 if missing else 0)\n"
            )
            fake_local_tar_script = (
                "import sys, tarfile\n"
                f"dst = {dst_dir!r}\n"
                "with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as tf:\n"
                "    tf.extractall(path=dst)\n"
            )

            import subprocess as real_subprocess
            real_popen = real_subprocess.Popen

            def fake_popen(cmd, **kwargs):
                if cmd[0] == "tar":
                    return real_popen([sys.executable, "-c", fake_local_tar_script], **kwargs)
                return real_popen([sys.executable, "-c", fake_remote_script], **kwargs)

            logs = []
            srv = _make_mock_server()
            with patch("app.postgres.shutil.which", side_effect=lambda x: f"/usr/bin/{x}"), \
                 patch("app.postgres.subprocess.Popen", side_effect=fake_popen):
                collected = _collect_wals_via_native_ssh_tar(
                    srv,
                    "/pgdata/pgwal/wal_archive",
                    [wal1, wal2, wal_missing],
                    dst_dir,
                    logs.append,
                )

            self.assertEqual(collected, [wal1, wal2])
            self.assertEqual(os.path.getsize(os.path.join(dst_dir, wal1)), 4096)
            self.assertEqual(os.path.getsize(os.path.join(dst_dir, wal2)), 4096)
            self.assertFalse(os.path.exists(os.path.join(dst_dir, wal_missing)))
            self.assertTrue(any("Coleta WAL via OpenSSH concluída: 2/3" in l for l in logs))
            self.assertTrue(any("1 arquivo(s) não estavam mais presentes" in l for l in logs))
        finally:
            shutil.rmtree(src_dir, ignore_errors=True)
            shutil.rmtree(dst_dir, ignore_errors=True)

    def test_collect_wals_falls_back_to_sftp_on_early_ssh_failure(self):
        dst_dir = tempfile.mkdtemp(prefix="wal_dst_fail_")
        try:
            import subprocess as real_subprocess
            real_popen = real_subprocess.Popen

            def fake_popen(cmd, **kwargs):
                if cmd[0] == "tar":
                    return real_popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.exit(2)"], **kwargs)
                return real_popen([sys.executable, "-c", "import sys; sys.stderr.write('Permission denied\\n'); sys.exit(255)"], **kwargs)

            logs = []
            srv = _make_mock_server()
            with patch("app.postgres.shutil.which", side_effect=lambda x: f"/usr/bin/{x}"), \
                 patch("app.postgres.subprocess.Popen", side_effect=fake_popen):
                result = _collect_wals_via_native_ssh_tar(
                    srv,
                    "/pgdata/pgwal/wal_archive",
                    ["0000000100000DDA00000001"],
                    dst_dir,
                    logs.append,
                )

            self.assertIsNone(result)
            self.assertTrue(any("Alternando para fallback SFTP" in l for l in logs))
        finally:
            shutil.rmtree(dst_dir, ignore_errors=True)

    def test_remove_wals_via_native_ssh_batch_sends_null_delimited_names(self):
        captured_file = tempfile.NamedTemporaryFile(delete=False)
        captured_file.close()
        try:
            import subprocess as real_subprocess
            real_popen = real_subprocess.Popen

            capture_script = (
                "import sys\n"
                f"open({captured_file.name!r}, 'wb').write(sys.stdin.buffer.read())\n"
            )

            seen_cmds = []

            def fake_popen(cmd, **kwargs):
                seen_cmds.append(cmd)
                return real_popen([sys.executable, "-c", capture_script], **kwargs)

            logs = []
            srv = _make_mock_server()
            wals = ["0000000100000DDA00000001", "0000000100000DDA00000002"]
            with patch("app.postgres.shutil.which", side_effect=lambda x: f"/usr/bin/{x}"), \
                 patch("app.postgres.subprocess.Popen", side_effect=fake_popen):
                ok = _remove_wals_via_native_ssh_batch(srv, "/pgdata/pgwal/wal_archive", wals, logs.append)

            self.assertTrue(ok)
            self.assertIn("xargs -0 -r rm -f --", seen_cmds[0][-1])
            with open(captured_file.name, "rb") as f:
                self.assertEqual(f.read(), b"\x00".join(w.encode() for w in wals))
            self.assertTrue(any("Limpeza em lote concluída via OpenSSH: 2 arquivo(s)" in l for l in logs))
        finally:
            if os.path.exists(captured_file.name):
                os.remove(captured_file.name)


if __name__ == "__main__":
    unittest.main()
