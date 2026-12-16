import io
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch


class TestWalZstdOptimization(unittest.TestCase):
    def test_is_tar_zst_filename(self):
        from app.tasks.restore import _is_tar_zst_filename

        self.assertTrue(_is_tar_zst_filename("srv_ALL_20261216-095044.tar.zst"))
        self.assertTrue(_is_tar_zst_filename("SRV_ALL_20261216.TAR.ZSTD"))
        self.assertFalse(_is_tar_zst_filename("srv_ALL_20261216.zip"))
        self.assertFalse(_is_tar_zst_filename("srv_ALL_20261216.tar.gz"))
        self.assertFalse(_is_tar_zst_filename(""))

    def test_stream_wal_package_to_ssh_tar_zst_remote_has_zstd(self):
        from app.tasks.restore import _stream_wal_package_to_ssh

        with tempfile.TemporaryDirectory() as tmpdir:
            wal_path = os.path.join(tmpdir, "pkg_wal.tar.zst")
            payload = b"fake-zstd-compressed-wal-payload"
            with open(wal_path, "wb") as fh:
                fh.write(payload)

            sent_chunks = []
            shutdown_called = []

            fake_stdin = MagicMock()
            fake_stdin.channel.sendall.side_effect = lambda c: sent_chunks.append(c)
            fake_stdin.channel.shutdown_write.side_effect = lambda: shutdown_called.append(True)

            fake_stdout = MagicMock()
            fake_stdout.channel.recv_exit_status.return_value = 0

            fake_stderr = MagicMock()
            fake_stderr.read.return_value = b""

            fake_ssh = MagicMock()
            fake_ssh.exec_command.return_value = (fake_stdin, fake_stdout, fake_stderr)

            _stream_wal_package_to_ssh(
                ssh=fake_ssh,
                wal_file=wal_path,
                filename="pkg_wal.tar.zst",
                remote_data_dir="/pgdata/data/default_data",
                remote_wal_dir="/pgdata/pgwal/wal_archive",
                task_id="t-1",
                remote_has_zstd=True,
            )

            cmd = fake_ssh.exec_command.call_args[0][0]
            self.assertIn("zstd -dc | sudo tar -xf - -C", cmd)
            self.assertIn("/pgdata/pgwal/wal_archive", cmd)
            self.assertEqual(b"".join(sent_chunks), payload)
            self.assertTrue(shutdown_called)

    def test_stream_wal_package_to_ssh_tar_zst_remote_without_zstd_decompresses_locally(self):
        from app.tasks.restore import _stream_wal_package_to_ssh

        with tempfile.TemporaryDirectory() as tmpdir:
            wal_path = os.path.join(tmpdir, "pkg_wal.tar.zst")
            with open(wal_path, "wb") as fh:
                fh.write(b"compressed-bytes")

            raw_tar_stream = b"uncompressed-tar-stream-bytes"
            sent_chunks = []

            fake_stdin = MagicMock()
            fake_stdin.channel.sendall.side_effect = lambda c: sent_chunks.append(c)

            fake_stdout = MagicMock()
            fake_stdout.channel.recv_exit_status.return_value = 0

            fake_stderr = MagicMock()
            fake_stderr.read.return_value = b""

            fake_ssh = MagicMock()
            fake_ssh.exec_command.return_value = (fake_stdin, fake_stdout, fake_stderr)

            fake_zstd_proc = MagicMock()
            fake_zstd_proc.stdout = io.BytesIO(raw_tar_stream)
            fake_zstd_proc.stderr = io.BytesIO(b"")
            fake_zstd_proc.wait.return_value = 0

            with patch("app.tasks.restore.shutil.which", return_value="/usr/bin/zstd"), \
                 patch("app.tasks.restore.subprocess.Popen", return_value=fake_zstd_proc) as mock_popen:
                _stream_wal_package_to_ssh(
                    ssh=fake_ssh,
                    wal_file=wal_path,
                    filename="pkg_wal.tar.zst",
                    remote_data_dir="/pgdata/data/default_data",
                    remote_wal_dir="/pgdata/pgwal/wal_archive",
                    task_id="t-2",
                    remote_has_zstd=False,
                )

            cmd = fake_ssh.exec_command.call_args[0][0]
            self.assertIn("sudo tar -xf - -C", cmd)
            self.assertNotIn("zstd -dc", cmd)
            self.assertEqual(mock_popen.call_args[0][0][:3], ["zstd", "-dc", "-T0"])
            self.assertEqual(b"".join(sent_chunks), raw_tar_stream)

    def test_stream_wal_package_to_ssh_preserves_legacy_zip(self):
        from app.tasks.restore import _stream_wal_package_to_ssh

        with tempfile.TemporaryDirectory() as tmpdir:
            wal_path = os.path.join(tmpdir, "legacy_wal.zip")
            with open(wal_path, "wb") as fh:
                fh.write(b"PK\x03\x04legacy-zip")

            fake_stdin = MagicMock()
            fake_stdout = MagicMock()
            fake_stdout.channel.recv_exit_status.return_value = 0
            fake_stderr = MagicMock()
            fake_stderr.read.return_value = b""

            fake_ssh = MagicMock()
            fake_ssh.exec_command.return_value = (fake_stdin, fake_stdout, fake_stderr)

            _stream_wal_package_to_ssh(
                ssh=fake_ssh,
                wal_file=wal_path,
                filename="legacy_wal.zip",
                remote_data_dir="/pgdata/data",
                remote_wal_dir="/pgdata/wal",
                task_id="t-zip",
                remote_has_zstd=True,
            )

            cmd = fake_ssh.exec_command.call_args[0][0]
            self.assertIn("sudo unzip -q -o", cmd)
            self.assertIn("temp_sysbkp_wal_t-zip.zip", cmd)

    def test_collect_wals_via_native_ssh_tar_zst_streams_and_verifies(self):
        from app.postgres import _collect_wals_via_native_ssh_tar_zst

        with tempfile.TemporaryDirectory() as tmpdir:
            bkp_dir = os.path.join(tmpdir, "ECS_ALL_20261216-100000")
            os.makedirs(bkp_dir, exist_ok=True)
            archive_path = os.path.join(bkp_dir, "ECS_ALL_20261216-100000.tar.zst")

            files = [
                "0000000100000FEC000000E6",
                "0000000100000FEC000000E7",
            ]
            logs = []

            fake_ssh_proc = MagicMock()
            fake_ssh_proc.stdin = io.BytesIO()
            fake_ssh_proc.stdout = MagicMock()
            fake_ssh_proc.stderr = io.BytesIO(b"0000000100000FEC000000E6\n0000000100000FEC000000E7\n")
            fake_ssh_proc.wait.return_value = 0
            fake_ssh_proc.poll.return_value = 0

            fake_zstd_proc = MagicMock()
            fake_zstd_proc.stderr = io.BytesIO(b"")
            fake_zstd_proc.poll.return_value = 0

            def fake_zstd_wait():
                with open(archive_path, "wb") as fh:
                    fh.write(b"\x28\xb5\x2f\xfd" + b"0" * 1024)
                return 0

            fake_zstd_proc.wait.side_effect = fake_zstd_wait

            with patch("app.postgres.shutil.which", return_value="/usr/bin/tool"), \
                 patch("app.postgres._build_native_ssh_cmd", return_value=(["ssh", "host"], {}, None)), \
                 patch("app.postgres.subprocess.Popen", side_effect=[fake_ssh_proc, fake_zstd_proc]) as mock_popen, \
                 patch("app.postgres._list_tar_zst_members", return_value=files) as mock_list:
                collected = _collect_wals_via_native_ssh_tar_zst(
                    server=MagicMock(),
                    remote_wal_path="/pgdata/pgwal/wal_archive",
                    files_to_download=files,
                    backup_filepath=bkp_dir,
                    log_callback=logs.append,
                )

            self.assertEqual(collected, files)
            self.assertTrue(os.path.isfile(archive_path))
            mock_list.assert_called_once_with(archive_path)
            ssh_remote_cmd = mock_popen.call_args_list[0][0][0][-1]
            self.assertIn("-cvf -", ssh_remote_cmd)
            zstd_cmd = mock_popen.call_args_list[1][0][0]
            self.assertEqual(zstd_cmd[:4], ["zstd", "-T0", "-3", "-f"])
            self.assertTrue(any("ZSTD inline concluída e verificada" in m for m in logs))

    def test_collect_wals_via_native_ssh_tar_zst_early_failure_returns_none_and_cleans(self):
        from app.postgres import _collect_wals_via_native_ssh_tar_zst

        with tempfile.TemporaryDirectory() as tmpdir:
            bkp_dir = os.path.join(tmpdir, "ECS_ALL_20261216-100001")
            os.makedirs(bkp_dir, exist_ok=True)
            archive_path = os.path.join(bkp_dir, "ECS_ALL_20261216-100001.tar.zst")

            fake_ssh_proc = MagicMock()
            fake_ssh_proc.stdin = io.BytesIO()
            fake_ssh_proc.stdout = MagicMock()
            fake_ssh_proc.stderr = io.BytesIO(b"Permission denied\n")
            fake_ssh_proc.wait.return_value = 255
            fake_ssh_proc.poll.return_value = 255

            fake_zstd_proc = MagicMock()
            fake_zstd_proc.stderr = io.BytesIO(b"")
            fake_zstd_proc.wait.return_value = 1
            fake_zstd_proc.poll.return_value = 1

            logs = []
            with patch("app.postgres.shutil.which", return_value="/usr/bin/tool"), \
                 patch("app.postgres._build_native_ssh_cmd", return_value=(["ssh", "host"], {}, None)), \
                 patch("app.postgres.subprocess.Popen", side_effect=[fake_ssh_proc, fake_zstd_proc]):
                res = _collect_wals_via_native_ssh_tar_zst(
                    server=MagicMock(),
                    remote_wal_path="/pgdata/pgwal/wal_archive",
                    files_to_download=["0000000100000FEC000000E6"],
                    backup_filepath=bkp_dir,
                    log_callback=logs.append,
                )

            self.assertIsNone(res)
            self.assertFalse(os.path.exists(archive_path))

    def test_wal_batch_limit_slices_backlog_and_preserves_history_file(self):
        from app.postgres import PostgresBackupStrategy

        wals = [f"0000000100000FEC000000{i:02X}" for i in range(10)]
        remote_files = wals + ["00000002.history"]

        fake_sftp = MagicMock()
        fake_sftp.listdir.return_value = remote_files
        fake_ssh = MagicMock()
        fake_ssh.open_sftp.return_value = fake_sftp

        fake_server = MagicMock()
        fake_server.id = "srv-1"
        fake_server.host = "10.0.0.1"
        fake_server.port = 5432
        fake_server.ssh_port = 22
        fake_server.ssh_user = "postgres"
        fake_server.wal_archive_path = "/pgdata/wal"
        fake_server.get_ssh_key.return_value = None
        fake_server.get_ssh_password.return_value = "secret"
        fake_server.get_password.return_value = "secret"

        captured_downloads = []

        def fake_zstd_collect(server, remote_wal_path, files_to_download, backup_filepath, log_callback, **kw):
            captured_downloads.extend(files_to_download)
            return list(files_to_download)

        logs = []
        strategy = PostgresBackupStrategy()

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("paramiko.SSHClient", return_value=fake_ssh), \
                 patch("app.postgres.update_log"), \
                 patch("app.postgres.get_config", side_effect=lambda k, d=None: "3" if k == "wal_max_files_per_batch" else d), \
                 patch("app.postgres.shutil.which", return_value="/usr/bin/tool"), \
                 patch("app.postgres._collect_wals_via_native_ssh_tar_zst", side_effect=fake_zstd_collect), \
                 patch("psycopg.connect", side_effect=Exception("skip pg_switch_wal in unit test")):
                strategy.perform_backup(
                    server=fake_server,
                    db_name="ALL",
                    backup_filepath=os.path.join(tmpdir, "bkp_batch"),
                    log_callback=logs.append,
                    mode="wal",
                    compression="zstd",
                    new_backup=None,
                )

        # Deve ter baixado apenas os 3 primeiros WALs + .history
        self.assertEqual(captured_downloads, wals[:3] + ["00000002.history"])
        # Como ainda existe backlog (7 WALs restantes), .history NÃO deve ser removido da origem
        self.assertEqual(strategy.collected_wal_files, wals[:3])
        self.assertTrue(strategy.has_remaining_wal_backlog)
        self.assertEqual(strategy.remaining_wal_backlog_count, 7)
        self.assertTrue(any("Lote WAL limitado a 3/10" in m for m in logs))

    def test_compress_directory_tar_zst_with_logging_invokes_tar_and_zstd_t0(self):
        from app.utils import compress_directory_tar_zst_with_logging

        with tempfile.TemporaryDirectory() as tmpdir:
            src_dir = os.path.join(tmpdir, "raw_wals")
            os.makedirs(src_dir, exist_ok=True)
            with open(os.path.join(src_dir, "0000000100000FEC000000E6"), "wb") as fh:
                fh.write(b"x" * 2048)

            out_path = os.path.join(tmpdir, "raw_wals.tar.zst")
            fake_tar = MagicMock()
            fake_tar.stdout = MagicMock()
            fake_tar.stderr = io.BytesIO(b"")
            fake_tar.wait.return_value = 0
            fake_tar.poll.return_value = 0

            fake_zstd = MagicMock()
            fake_zstd.stderr = io.BytesIO(b"")
            fake_zstd.poll.return_value = 0

            def fake_zstd_wait():
                with open(out_path, "wb") as fh:
                    fh.write(b"\x28\xb5\x2f\xfd" + b"0" * 512)
                return 0

            fake_zstd.wait.side_effect = fake_zstd_wait

            logs = []
            with patch("app.utils.subprocess.Popen", side_effect=[fake_tar, fake_zstd]) as mock_popen:
                res = compress_directory_tar_zst_with_logging(src_dir, out_path, logs.append)

            self.assertEqual(res, out_path)
            self.assertEqual(mock_popen.call_args_list[0][0][0][:4], ["tar", "-C", src_dir, "-cf"])
            self.assertEqual(mock_popen.call_args_list[1][0][0][:4], ["zstd", "-T0", "-3", "-f"])
            self.assertTrue(any("Compactação TAR+ZSTD concluída" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
