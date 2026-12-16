import os
import time
import subprocess
import shutil
import tarfile
import tempfile
import zipfile
import re
import shlex
import threading
from flask import current_app

from app.models import db, Backup, BackupDetail
from app.services import update_log, check_pause_state, ResticService
from app.utils import _get_pg_command, _calculate_parallelism
from app.cpu_utils import wrap_command_with_cpu_limits
from app.config_utils import get_config
from .base import BackupStrategy


def _build_native_ssh_cmd(server):
    """Monta comando OpenSSH nativo com cifras aceleradas por hardware (AES-NI).
    Retorna (cmd_prefix_com_alvo, env, temp_key_file) ou (None, None, None) se indisponível.
    O chamador é responsável por remover temp_key_file em bloco finally.
    """
    if not shutil.which("ssh") or not server.ssh_user:
        return None, None, None

    ssh_cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "Compression=no",
        "-o", "TCPKeepAlive=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=10",
        "-o", "ConnectTimeout=20",
        "-c", "aes128-gcm@openssh.com,chacha20-poly1305@openssh.com,aes128-ctr",
        "-T",
        "-p", str(server.ssh_port or 22),
    ]

    temp_key_file = None
    native_env = None
    ssh_key_content = server.get_ssh_key()
    ssh_password = server.get_ssh_password()

    if ssh_key_content:
        tmp = tempfile.NamedTemporaryFile(mode='w', delete=False)
        tmp.write(ssh_key_content.strip() + '\n')
        tmp.close()
        try:
            os.chmod(tmp.name, 0o600)
        except Exception:
            pass
        temp_key_file = tmp.name
        ssh_cmd.extend(["-i", temp_key_file, "-o", "BatchMode=yes"])
    elif ssh_password and shutil.which("sshpass"):
        # Senha passada via variável de ambiente para não aparecer em `ps aux`
        native_env = dict(os.environ, SSHPASS=ssh_password)
        ssh_cmd = ["sshpass", "-e"] + ssh_cmd
    else:
        return None, None, None

    ssh_cmd.append(f"{server.ssh_user}@{server.host}")
    return ssh_cmd, native_env, temp_key_file


def _sanitize_wal_filenames(filenames):
    """Garante apenas nomes de arquivos simples (sem barras ou travessia de diretório)."""
    return [f for f in filenames if f and '/' not in f and '\\' not in f and f not in ('.', '..')]


def _list_tar_zst_members(archive_path):
    """Lista os nomes dos arquivos contidos em um pacote .tar.zst, validando sua integridade
    end-to-end via pipe zstd -dc -T0 | tar -tf - com dreno dedicado de stderr.
    """
    zstd_proc = subprocess.Popen(
        ["zstd", "-dc", "-T0", archive_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    tar_proc = subprocess.Popen(
        ["tar", "-tf", "-"],
        stdin=zstd_proc.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    zstd_proc.stdout.close()

    zstd_err = []
    tar_err = []
    members = []

    def drain_err(stream, dest):
        try:
            for raw in iter(stream.readline, b''):
                line = raw.decode('utf-8', errors='ignore').strip()
                if line and len(dest) < 50:
                    dest.append(line)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def read_members():
        try:
            for raw in iter(tar_proc.stdout.readline, b''):
                name = raw.decode('utf-8', errors='ignore').strip()
                if not name:
                    continue
                if name.startswith('./'):
                    name = name[2:]
                name = name.rstrip('/')
                if name and name != '.':
                    members.append(os.path.basename(name))
        except Exception:
            pass
        finally:
            try:
                tar_proc.stdout.close()
            except Exception:
                pass

    t_ze = threading.Thread(target=drain_err, args=(zstd_proc.stderr, zstd_err), daemon=True)
    t_te = threading.Thread(target=drain_err, args=(tar_proc.stderr, tar_err), daemon=True)
    t_out = threading.Thread(target=read_members, daemon=True)
    t_ze.start()
    t_te.start()
    t_out.start()

    tar_rc = tar_proc.wait()
    zstd_rc = zstd_proc.wait()
    t_out.join(timeout=5)
    t_ze.join(timeout=5)
    t_te.join(timeout=5)

    if tar_rc != 0 or zstd_rc != 0:
        err_msg = " | ".join((zstd_err + tar_err)[-4:]) or f"zstd_rc={zstd_rc}, tar_rc={tar_rc}"
        raise RuntimeError(f"Falha na verificação de integridade do pacote .tar.zst: {err_msg}")

    return members


def _collect_wals_via_native_ssh_tar_zst(server, remote_wal_path, files_to_download, backup_filepath, log_callback, compression_level=3):
    """Transfere arquivos WAL em fluxo único OpenSSH + tar e compacta em tempo real (inline)
    com zstd multi-thread (-T0), gravando diretamente um arquivo .tar.zst sem manter os WALs
    crus no disco local e sem etapa posterior de compactação ZIP single-thread.

    Retorna:
      - list[str]: nomes efetivamente arquivados e verificados dentro do .tar.zst (em ordem original);
      - None: se o transporte nativo ou zstd não estiver disponível, ou se falhar no início (<=64 MB),
              sinalizando ao chamador para tentar fallback.
    Lança Exception em caso de quebra de stream após volume relevante (>64 MB) ou falha de verificação.
    """
    if not shutil.which("tar") or not shutil.which("zstd"):
        return None

    ssh_cmd, native_env, temp_key_file = _build_native_ssh_cmd(server)
    if not ssh_cmd:
        return None

    archive_name = f"{os.path.basename(backup_filepath)}.tar.zst"
    archive_path = os.path.join(backup_filepath, archive_name)
    ssh_proc = None
    zstd_proc = None

    try:
        os.makedirs(backup_filepath, exist_ok=True)
        safe_files = _sanitize_wal_filenames(files_to_download)
        if not safe_files:
            return []

        if os.path.isfile(archive_path):
            try:
                os.remove(archive_path)
            except OSError:
                pass

        log_callback(
            f"Transferindo e compactando {len(safe_files)} arquivo(s) WAL via OpenSSH nativo + "
            f"ZSTD inline (-T0 -{int(compression_level)})..."
        )
        # -v em tar -cvf - escreve os nomes dos arquivos em stderr (nunca em stdout), permitindo progresso real por arquivo
        remote_cmd = f"tar -C {shlex.quote(remote_wal_path)} -cvf - --ignore-failed-read --null -T -"

        t_start = time.time()
        ssh_proc = subprocess.Popen(
            ssh_cmd + [remote_cmd],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=native_env,
        )
        zstd_proc = subprocess.Popen(
            ["zstd", "-T0", f"-{int(compression_level)}", "-f", "-q", "-o", archive_path],
            stdin=ssh_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        # Fecha stdout no processo pai para propagação correta de SIGPIPE caso zstd encerre antes
        ssh_proc.stdout.close()

        ssh_stderr_lines = []
        zstd_stderr_lines = []
        safe_files_set = set(safe_files)
        progress_lock = threading.Lock()
        stream_progress = {"count": 0, "last_file": None}
        stop_monitor = threading.Event()

        def drain_ssh_stderr(stream, target_list, max_lines=50):
            try:
                for raw in iter(stream.readline, b''):
                    line = raw.decode('utf-8', errors='ignore').strip()
                    if not line:
                        continue
                    norm_name = line[2:] if line.startswith('./') else line
                    base_name = os.path.basename(norm_name)
                    if base_name in safe_files_set:
                        with progress_lock:
                            stream_progress["count"] += 1
                            stream_progress["last_file"] = base_name
                    elif len(target_list) < max_lines:
                        target_list.append(line)
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        def drain_stream(stream, target_list, max_lines=50):
            try:
                for raw in iter(stream.readline, b''):
                    line = raw.decode('utf-8', errors='ignore').strip()
                    if line and len(target_list) < max_lines:
                        target_list.append(line)
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        def feed_filenames():
            try:
                payload = b'\x00'.join(f.encode('utf-8') for f in safe_files)
                chunk_size = 65536
                for i in range(0, len(payload), chunk_size):
                    ssh_proc.stdin.write(payload[i:i + chunk_size])
                ssh_proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    ssh_proc.stdin.close()
                except Exception:
                    pass

        def monitor_progress():
            total_expected = len(safe_files)
            while not stop_monitor.wait(15):
                try:
                    cur_bytes = os.path.getsize(archive_path) if os.path.isfile(archive_path) else 0
                    elapsed = max(time.time() - t_start, 1.0)
                    gb = cur_bytes / (1024 ** 3)
                    mb_s = (cur_bytes / (1024 ** 2)) / elapsed
                    with progress_lock:
                        copied_count = stream_progress["count"]
                        last_file = stream_progress["last_file"]
                    if copied_count > 0 and last_file:
                        pct = int(min(100, (copied_count / total_expected) * 100)) if total_expected > 0 else 0
                        log_callback(
                            f"[COLETA WAL STREAM ZSTD] {copied_count}/{total_expected} arquivo(s) ({pct}%) | "
                            f"{gb:.2f} GB comprimidos | {mb_s:.1f} MB/s | atual: {last_file}"
                        )
                    else:
                        log_callback(
                            f"[COLETA WAL STREAM ZSTD] {gb:.2f} GB gravados (comprimidos) | "
                            f"{mb_s:.1f} MB/s | lote de {total_expected} arquivo(s)"
                        )
                except Exception:
                    pass

        t_ssh_err = threading.Thread(target=drain_ssh_stderr, args=(ssh_proc.stderr, ssh_stderr_lines), daemon=True)
        t_zstd_err = threading.Thread(target=drain_stream, args=(zstd_proc.stderr, zstd_stderr_lines), daemon=True)
        t_writer = threading.Thread(target=feed_filenames, daemon=True)
        t_mon = threading.Thread(target=monitor_progress, daemon=True)

        t_ssh_err.start()
        t_zstd_err.start()
        t_writer.start()
        t_mon.start()

        zstd_rc = zstd_proc.wait()
        ssh_rc = ssh_proc.wait()
        stop_monitor.set()
        t_writer.join(timeout=5)
        t_ssh_err.join(timeout=5)
        t_zstd_err.join(timeout=5)
        t_mon.join(timeout=2)

        elapsed = max(time.time() - t_start, 0.01)
        written_bytes = os.path.getsize(archive_path) if os.path.isfile(archive_path) else 0

        # GNU tar retorna 0 (sucesso total) ou 1 (aviso de arquivo rotacionado/removido durante leitura)
        if zstd_rc == 0 and ssh_rc in (0, 1) and written_bytes > 0:
            members = _list_tar_zst_members(archive_path)
            members_set = set(members)
            collected = [f for f in safe_files if f in members_set]
            if not collected:
                try:
                    os.remove(archive_path)
                except OSError:
                    pass
                raise Exception("Pacote WAL .tar.zst gerado sem arquivos válidos após verificação de integridade.")

            missing_count = len(safe_files) - len(collected)
            comp_mb = written_bytes / (1024 ** 2)
            comp_str = f"{comp_mb / 1024:.2f} GB" if comp_mb >= 1024 else f"{comp_mb:.2f} MB"
            raw_est_gb = (len(collected) * 16.0) / 1024.0
            raw_mb_s = (len(collected) * 16.0) / elapsed
            log_callback(
                f"Coleta + compactação WAL ZSTD inline concluída e verificada: {len(collected)}/{len(safe_files)} "
                f"arquivo(s) (~{raw_est_gb:.2f} GB crus -> {comp_str} em .tar.zst) em {elapsed:.1f}s ({raw_mb_s:.1f} MB/s efetivos)."
            )
            if missing_count > 0:
                log_callback(
                    f"Aviso: {missing_count} arquivo(s) não estavam mais presentes na origem durante a leitura (rotacionados/removidos)."
                )
            return collected

        err_summary = " | ".join((ssh_stderr_lines + zstd_stderr_lines)[-4:]) or f"ssh_rc={ssh_rc}, zstd_rc={zstd_rc}"
        if os.path.isfile(archive_path):
            try:
                os.remove(archive_path)
            except OSError:
                pass

        if written_bytes <= 64 * 1024 * 1024:
            log_callback(f"Aviso OpenSSH WAL ZSTD stream ({err_summary}). Alternando para fallback...")
            return None

        raise Exception(f"Falha no stream OpenSSH+ZSTD de WAL após {written_bytes / (1024 ** 2):.1f} MB: {err_summary}")
    except Exception:
        for proc in (zstd_proc, ssh_proc):
            if proc and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        if os.path.isfile(archive_path):
            try:
                os.remove(archive_path)
            except OSError:
                pass
        raise
    finally:
        if temp_key_file and os.path.exists(temp_key_file):
            try:
                os.remove(temp_key_file)
            except Exception:
                pass


def _collect_wals_via_native_ssh_tar(server, remote_wal_path, files_to_download, backup_filepath, log_callback):
    """Transfere arquivos WAL em fluxo único OpenSSH + tar (AES-NI), evitando milhares de
    round-trips SFTP em Python puro.

    Retorna:
      - list[str]: nomes efetivamente coletados no disco local (em ordem original) em caso de sucesso;
      - None: se o transporte nativo não estiver disponível ou falhar antes de transferir volume relevante,
              sinalizando ao chamador para usar fallback SFTP.
    Lança Exception se houver quebra de stream após volume relevante (>64 MB) para evitar arquivo parcial.
    """
    if not shutil.which("tar"):
        return None

    ssh_cmd, native_env, temp_key_file = _build_native_ssh_cmd(server)
    if not ssh_cmd:
        return None

    try:
        os.makedirs(backup_filepath, exist_ok=True)
        safe_files = _sanitize_wal_filenames(files_to_download)
        already_local = [f for f in safe_files if os.path.exists(os.path.join(backup_filepath, f))]
        pending_files = [f for f in safe_files if not os.path.exists(os.path.join(backup_filepath, f))]

        if not pending_files:
            return already_local

        log_callback(
            f"Transferindo {len(pending_files)} arquivo(s) WAL via OpenSSH nativo (tar stream AES-NI)..."
        )
        remote_cmd = f"tar -C {shlex.quote(remote_wal_path)} -cf - --ignore-failed-read --null -T -"

        t_start = time.time()
        ssh_proc = subprocess.Popen(
            ssh_cmd + [remote_cmd],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=native_env,
        )
        tar_proc = subprocess.Popen(
            ["tar", "-xf", "-", "-C", backup_filepath],
            stdin=ssh_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        # Fecha stdout no processo pai para propagação correta de SIGPIPE caso tar encerre antes
        ssh_proc.stdout.close()

        ssh_stderr_lines = []
        tar_stderr_lines = []
        stop_monitor = threading.Event()

        def drain_stream(stream, target_list, max_lines=50):
            try:
                for raw in iter(stream.readline, b''):
                    line = raw.decode('utf-8', errors='ignore').strip()
                    if line:
                        if len(target_list) < max_lines:
                            target_list.append(line)
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        def feed_filenames():
            try:
                payload = b'\x00'.join(f.encode('utf-8') for f in pending_files)
                chunk_size = 65536
                for i in range(0, len(payload), chunk_size):
                    ssh_proc.stdin.write(payload[i:i + chunk_size])
                ssh_proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    ssh_proc.stdin.close()
                except Exception:
                    pass

        def monitor_progress():
            total_expected = len(pending_files)
            already_set = set(already_local)
            while not stop_monitor.wait(30):
                try:
                    entries = os.listdir(backup_filepath)
                    new_count = sum(1 for e in entries if e not in already_set)
                    elapsed = max(time.time() - t_start, 1.0)
                    total_bytes = 0
                    for e in entries:
                        if e not in already_set:
                            try:
                                total_bytes += os.path.getsize(os.path.join(backup_filepath, e))
                            except OSError:
                                pass
                    gb = total_bytes / (1024 ** 3)
                    mb_s = (total_bytes / (1024 ** 2)) / elapsed
                    log_callback(
                        f"[COLETA WAL STREAM] {new_count}/{total_expected} arquivo(s) | "
                        f"{gb:.2f} GB | {mb_s:.1f} MB/s"
                    )
                except Exception:
                    pass

        t_ssh_err = threading.Thread(target=drain_stream, args=(ssh_proc.stderr, ssh_stderr_lines), daemon=True)
        t_tar_err = threading.Thread(target=drain_stream, args=(tar_proc.stderr, tar_stderr_lines), daemon=True)
        t_writer = threading.Thread(target=feed_filenames, daemon=True)
        t_mon = threading.Thread(target=monitor_progress, daemon=True)

        t_ssh_err.start()
        t_tar_err.start()
        t_writer.start()
        t_mon.start()

        tar_rc = tar_proc.wait()
        ssh_rc = ssh_proc.wait()
        stop_monitor.set()
        t_writer.join(timeout=5)
        t_ssh_err.join(timeout=5)
        t_tar_err.join(timeout=5)
        t_mon.join(timeout=2)

        elapsed = max(time.time() - t_start, 0.01)

        collected = []
        total_bytes = 0
        already_set = set(already_local)
        for f in safe_files:
            fp = os.path.join(backup_filepath, f)
            if os.path.isfile(fp):
                collected.append(f)
                if f not in already_set:
                    try:
                        total_bytes += os.path.getsize(fp)
                    except OSError:
                        pass

        # GNU tar retorna 0 (sucesso total) ou 1 (aviso de arquivo rotacionado/removido durante leitura)
        if tar_rc == 0 and ssh_rc in (0, 1):
            new_collected = len(collected) - len(already_local)
            missing_count = len(pending_files) - new_collected
            mb_s = (total_bytes / (1024 ** 2)) / elapsed
            gb = total_bytes / (1024 ** 3)
            log_callback(
                f"Coleta WAL via OpenSSH concluída: {new_collected}/{len(pending_files)} arquivo(s) "
                f"({gb:.2f} GB) em {elapsed:.1f}s ({mb_s:.1f} MB/s)."
            )
            if missing_count > 0:
                log_callback(
                    f"Aviso: {missing_count} arquivo(s) não estavam mais presentes na origem durante a leitura (rotacionados/removidos)."
                )
            return collected

        err_summary = " | ".join((ssh_stderr_lines + tar_stderr_lines)[-4:]) or f"ssh_rc={ssh_rc}, tar_rc={tar_rc}"
        if total_bytes <= 64 * 1024 * 1024:
            # Falha inicial (ex: opção incompatível ou erro de auth): limpa eventuais parciais e volta para SFTP
            for f in pending_files:
                fp = os.path.join(backup_filepath, f)
                if os.path.isfile(fp):
                    try:
                        os.remove(fp)
                    except OSError:
                        pass
            log_callback(f"Aviso OpenSSH WAL stream ({err_summary}). Alternando para fallback SFTP...")
            return None

        raise Exception(f"Falha no stream OpenSSH de WAL após {total_bytes / (1024 ** 2):.1f} MB: {err_summary}")
    finally:
        if temp_key_file and os.path.exists(temp_key_file):
            try:
                os.remove(temp_key_file)
            except Exception:
                pass


def _remove_wals_via_native_ssh_batch(server, remote_wal_path, filenames, log_callback):
    """Remove lista exata de arquivos WAL na origem em lote via OpenSSH + xargs -0 rm -f.
    Retorna True em caso de sucesso ou False para acionar fallback SFTP.
    """
    safe_files = _sanitize_wal_filenames(filenames)
    if not safe_files:
        return True

    ssh_cmd, native_env, temp_key_file = _build_native_ssh_cmd(server)
    if not ssh_cmd:
        return False

    try:
        remote_cmd = f"cd {shlex.quote(remote_wal_path)} && xargs -0 -r rm -f --"
        t_start = time.time()
        proc = subprocess.Popen(
            ssh_cmd + [remote_cmd],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=native_env,
        )

        stderr_lines = []

        def drain_err():
            try:
                for raw in iter(proc.stderr.readline, b''):
                    line = raw.decode('utf-8', errors='ignore').strip()
                    if line and len(stderr_lines) < 30:
                        stderr_lines.append(line)
            except Exception:
                pass
            finally:
                try:
                    proc.stderr.close()
                except Exception:
                    pass

        def feed_names():
            try:
                payload = b'\x00'.join(f.encode('utf-8') for f in safe_files)
                chunk_size = 65536
                for i in range(0, len(payload), chunk_size):
                    proc.stdin.write(payload[i:i + chunk_size])
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        t_err = threading.Thread(target=drain_err, daemon=True)
        t_in = threading.Thread(target=feed_names, daemon=True)
        t_err.start()
        t_in.start()

        rc = proc.wait(timeout=300)
        t_in.join(timeout=5)
        t_err.join(timeout=5)

        if rc == 0:
            dur = time.time() - t_start
            log_callback(
                f"Limpeza em lote concluída via OpenSSH: {len(safe_files)} arquivo(s) removido(s) da origem em {dur:.2f}s."
            )
            return True

        err_msg = " | ".join(stderr_lines[-3:]) or f"rc={rc}"
        log_callback(f"Aviso na limpeza em lote via OpenSSH ({err_msg}). Alternando para fallback SFTP...")
        return False
    except Exception as e:
        log_callback(f"Aviso na limpeza em lote via OpenSSH ({e}). Alternando para fallback SFTP...")
        return False
    finally:
        if temp_key_file and os.path.exists(temp_key_file):
            try:
                os.remove(temp_key_file)
            except Exception:
                pass


class PostgresBackupStrategy(BackupStrategy):
    def perform_backup(self, server, db_name, backup_filepath, log_callback, **kwargs):
        mode = kwargs.get('mode', 'logical')
        version_to_use = kwargs.get('version_to_use', server.version)
        parallelism = kwargs.get('parallelism', 1)
        compression = kwargs.get('compression', 'gzip')
        task_id = kwargs.get('task_id')
        new_backup = kwargs.get('new_backup')
        instance_path = kwargs.get('instance_path')
        pg_cpu_limit_percent = kwargs.get('pg_cpu_limit_percent')
        total_source_rows_ref = kwargs.get('total_source_rows_ref', {'value': 0})
        deduplication_enabled = kwargs.get('deduplication_enabled', False)
        schemas = kwargs.get('schemas')
        export_format = kwargs.get('export_format', 'directory') # directory, plain
        
        dump_env = os.environ.copy()
        dump_env['PGPASSWORD'] = server.get_password()
        effective_parallelism = _calculate_parallelism(parallelism)
        temp_dump_path = None
        
        # ConfiguraÃ§Ã£o Restic (DeduplicaÃ§Ã£o)
        restic_service = None
        if deduplication_enabled:
            base_backup_dir = get_config('local_backup_path', '/app/backups')
            repo_path = os.path.join(base_backup_dir, 'restic_repo')
            repo_password = current_app.config['ENCRYPTION_KEY']
            restic_service = ResticService(repo_path, repo_password)
            if not restic_service.is_installed():
                log_callback("AVISO: Restic nÃ£o instalado. Revertendo para backup padrÃ£o.")
                deduplication_enabled = False
            else:
                restic_service.init_repo(log_callback)

        if mode == 'physical':
            log_callback(f"Iniciando backup fÃ­sico (pg_basebackup)...")
            update_log(task_id, f'Iniciando backup fÃ­sico (pg_basebackup) do cluster...')
            pg_basebackup_cmd = _get_pg_command('pg_basebackup', version_to_use)

            is_incremental = False
            manifest_path = None
            
            try:
                pg_major = int(version_to_use.split('.')[0])
            except:
                pg_major = 0

            if new_backup and new_backup.backup_type in ['diff', 'incr']:
                if pg_major >= 17:
                    parent_backup = None
                    if new_backup.backup_type == 'diff':
                        parent_backup = Backup.query.filter(
                            Backup.server_id == server.id,
                            Backup.status == 'Success',
                            Backup.mode == 'physical',
                            Backup.backup_type == 'full'
                        ).order_by(Backup.created_at.desc()).first()
                    else:
                        parent_backup = Backup.query.filter(
                            Backup.server_id == server.id,
                            Backup.status == 'Success',
                            Backup.mode == 'physical',
                            Backup.backup_type.in_(['full', 'diff', 'incr'])
                        ).order_by(Backup.created_at.desc()).first()

                    if parent_backup:
                        try:
                            parent_path = os.path.join(parent_backup.destination_path, parent_backup.filename)
                            if not os.path.exists(parent_path):
                                if os.path.exists(parent_path + '.zip'):
                                    parent_path = parent_path + '.zip'
                                elif os.path.exists(parent_path + '.enc'):
                                    parent_path = parent_path + '.enc'
                                elif os.path.exists(parent_path + '.zip.enc'):
                                    parent_path = parent_path + '.zip.enc'

                            # Se o arquivo nÃ£o existir no disco local, tenta baixar da nuvem (se disponÃ­vel)
                            if not os.path.exists(parent_path) and parent_backup.cloud_storage_id:
                                try:
                                    log_callback(f"Backup pai de referÃªncia nÃ£o encontrado no disco local ({os.path.basename(parent_path)}). Baixando da nuvem...")
                                    from app.cloud_service import download_backup_from_cloud
                                    download_dir = os.path.dirname(parent_path)
                                    os.makedirs(download_dir, exist_ok=True)
                                    downloaded = download_backup_from_cloud(parent_backup, download_dir)
                                    if downloaded and os.path.exists(downloaded):
                                        parent_path = downloaded
                                        log_callback(f"Backup pai baixado da nuvem com sucesso: {os.path.basename(parent_path)}")
                                except Exception as cloud_err:
                                    log_callback(f"Aviso ao baixar backup pai da nuvem: {cloud_err}")

                            # Trata arquivo criptografado se necessÃ¡rio
                            if os.path.exists(parent_path) and parent_path.endswith('.enc'):
                                try:
                                    log_callback("Descriptografando backup pai para extrair manifesto...")
                                    from app.services import encrypt_file
                                    from cryptography.fernet import Fernet
                                    dec_path = parent_path[:-4]
                                    enc_key = os.environ.get('BACKUP_ENCRYPTION_KEY', current_app.config['ENCRYPTION_KEY'])
                                    from app.utils import decrypt_file
                                    decrypt_file(parent_path, dec_path, enc_key)
                                    parent_path = dec_path
                                except Exception as enc_err:
                                    log_callback(f"Aviso ao descriptografar backup pai: {enc_err}")

                            if os.path.exists(parent_path):
                                manifest_path = os.path.join(instance_path, 'temp', f"manifest_{task_id}.json")
                                os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
                                
                                if zipfile.is_zipfile(parent_path):
                                    log_callback(f"Extraindo manifesto do backup zip anterior: {os.path.basename(parent_path)}")
                                    with zipfile.ZipFile(parent_path, 'r') as zf:
                                        manifest_member = next((m for m in zf.namelist() if m.endswith('backup_manifest')), None)
                                        if manifest_member:
                                            with open(manifest_path, 'wb') as mf:
                                                mf.write(zf.read(manifest_member))
                                            is_incremental = True
                                            log_callback(f"Manifesto '{manifest_member}' extraÃ­do com sucesso. Executando backup incremental ({new_backup.backup_type}).")
                                        else:
                                            log_callback(f"Aviso: 'backup_manifest' nÃ£o encontrado dentro do arquivo ZIP {os.path.basename(parent_path)}.")
                                elif os.path.isdir(parent_path):
                                    base_tar = None
                                    for f in ['base.tar', 'base.tar.gz', 'base.tar.zst']:
                                        if os.path.exists(os.path.join(parent_path, f)):
                                            base_tar = os.path.join(parent_path, f)
                                            break
                                    
                                    if base_tar:
                                        log_callback(f"Extraindo manifesto do backup anterior: {os.path.basename(parent_path)}")
                                        with tarfile.open(base_tar, 'r') as tar:
                                            member = next((m for m in tar.getnames() if m.endswith('backup_manifest')), None)
                                            if member:
                                                with open(manifest_path, 'wb') as mf:
                                                    mf.write(tar.extractfile(member).read())
                                                is_incremental = True
                                                log_callback(f"Manifesto extraÃ­do com sucesso. Executando backup incremental ({new_backup.backup_type}).")
                                            else:
                                                log_callback("Aviso: 'backup_manifest' nÃ£o encontrado dentro do base.tar.")
                                    elif os.path.exists(os.path.join(parent_path, 'backup_manifest')):
                                        shutil.copy(os.path.join(parent_path, 'backup_manifest'), manifest_path)
                                        is_incremental = True
                                        log_callback(f"Manifesto copiado com sucesso. Executando backup incremental ({new_backup.backup_type}).")
                                    else:
                                        log_callback("Aviso: Arquivo backup_manifest nÃ£o encontrado na pasta do backup anterior. Revertendo para FULL.")
                                else:
                                    log_callback("Aviso: Backup anterior nÃ£o Ã© um arquivo ZIP ou diretÃ³rio vÃ¡lido. Revertendo para FULL.")
                            else:
                                log_callback(f"Aviso: Backup anterior '{parent_path}' nÃ£o encontrado localmente nem na nuvem. Revertendo para FULL.")
                        except Exception as e:
                            log_callback(f"Erro ao processar backup anterior para incremental: {e}. Revertendo para FULL.")
                    else:
                        log_callback("Aviso: Nenhum backup anterior vÃ¡lido encontrado. Revertendo para FULL.")
                else:
                    log_callback(f"Aviso: Backup incremental requer PostgreSQL 17+ (Detectado: {version_to_use}). Revertendo para FULL.")
            
            if is_incremental and parent_backup:
                new_backup.parent_backup_id = parent_backup.id
                db.session.commit()
            elif not is_incremental and new_backup.backup_type != 'full':
                log_callback("Atualizando tipo de backup no banco de dados para 'full' devido ao fallback.")
                new_backup.backup_type = 'full'
                new_backup.parent_backup_id = None
                db.session.commit()
            
            cmd = [pg_basebackup_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-D', backup_filepath, '-Ft', '-X', 'stream', '-c', 'fast', '-v']
            
            if is_incremental and manifest_path:
                cmd.extend(['--incremental', manifest_path])

            if compression == 'zstd':
                cmd.extend(['--compress=client-zstd'])
            elif compression == 'gzip':
                cmd.append('-z')

            log_callback(f"Executando: {' '.join(cmd)}")
            wrapped_cmd = wrap_command_with_cpu_limits(cmd, cpu_limit=pg_cpu_limit_percent)
            db.session.commit()
            
            t_base_start = time.time()
            process = subprocess.Popen(wrapped_cmd, env=dump_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            
            last_errors = []
            
            def read_stderr():
                try:
                    for line in iter(process.stderr.readline, b''):
                        decoded_line = line.decode('utf-8', errors='ignore').strip()
                        if decoded_line:
                            log_callback(decoded_line)
                            if "error" in decoded_line.lower() or "fatal" in decoded_line.lower():
                                last_errors.append(decoded_line)
                except Exception:
                    pass

            stderr_thread = threading.Thread(target=read_stderr)
            stderr_thread.start()

            # For physical mode, pg_basebackup writes directly to disk (-D)
            process.wait()
            stderr_thread.join(timeout=5)
            t_base_dur = time.time() - t_base_start
            
            if process.returncode != 0:
                error_details = " | ".join(last_errors[-2:]) if last_errors else "Verifique o log."
                if is_incremental:
                    log_callback(f"\n⚠️  Aviso: pg_basebackup incremental falhou ({error_details}).")
                    log_callback("Iniciando Fallback automático para Backup Físico FULL para garantir proteção dos dados...")
                    
                    if os.path.exists(backup_filepath):
                        shutil.rmtree(backup_filepath, ignore_errors=True)
                    os.makedirs(backup_filepath, exist_ok=True)
                    
                    new_backup.backup_type = 'full'
                    new_backup.parent_backup_id = None
                    db.session.commit()
                    
                    cmd_full = [pg_basebackup_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-D', backup_filepath, '-Ft', '-X', 'stream', '-c', 'fast', '-v']
                    if compression == 'zstd':
                        cmd_full.extend(['--compress=client-zstd'])
                    elif compression == 'gzip':
                        cmd_full.append('-z')
                    
                    log_callback(f"Executando Backup FULL de Fallback: {' '.join(cmd_full)}")
                    wrapped_full = wrap_command_with_cpu_limits(cmd_full, cpu_limit=pg_cpu_limit_percent)
                    last_errors.clear()
                    
                    t_full_start = time.time()
                    proc_full = subprocess.Popen(wrapped_full, env=dump_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    
                    def read_stderr_full():
                        try:
                            for line in iter(proc_full.stderr.readline, b''):
                                decoded = line.decode('utf-8', errors='ignore').strip()
                                if decoded:
                                    log_callback(decoded)
                                    if "error" in decoded.lower() or "fatal" in decoded.lower():
                                        last_errors.append(decoded)
                        except Exception:
                            pass
                    
                    t_thread = threading.Thread(target=read_stderr_full)
                    t_thread.start()
                    proc_full.wait()
                    t_thread.join(timeout=5)
                    t_base_dur = time.time() - t_full_start
                    
                    if proc_full.returncode != 0:
                        err_full = " | ".join(last_errors[-2:]) if last_errors else "Verifique o log."
                        raise Exception(f"pg_basebackup FULL (Fallback) falhou com Exit Code {proc_full.returncode}: {err_full}")
                    else:
                        process = proc_full
                        log_callback("Backup FULL de Fallback concluído com sucesso!")
                else:
                    raise Exception(f"pg_basebackup falhou com Exit Code {process.returncode}: {error_details}")
            
            mins, secs = divmod(int(t_base_dur), 60)
            hrs, mins = divmod(mins, 60)
            dur_str = f"{hrs}h {mins}m {secs}s" if hrs else (f"{mins}m {secs}s" if mins else f"{secs}s")
            log_callback(f"Backup físico (pg_basebackup) concluído com sucesso em {dur_str}.")
        elif mode == 'wal':
            update_log(task_id, f'Iniciando coleta de logs WAL...')
            
            wal_archive_path = server.wal_archive_path
            conn_string = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}' connect_timeout=10"
            
            try:
                import psycopg
                with psycopg.connect(conn_string) as conn:
                    with conn.cursor() as cur:
                        if not wal_archive_path:
                            log_callback("Caminho WAL nÃ£o definido no painel. Consultando pgconf (archive_command)...")
                            cur.execute("SHOW archive_command")
                            archive_cmd = cur.fetchone()[0]
                            if archive_cmd and archive_cmd != '(disabled)':
                                # Tenta extrair o caminho (Linux ou Windows) antes de /%f ou \%f
                                match = re.search(r'[\'"]?([a-zA-Z]:\\[^\s\'"]+|/[^\s\'"]+)[/\\]%f[\'"]?', archive_cmd)
                                if match:
                                    wal_archive_path = match.group(1)
                                else:
                                    # Fallback genÃ©rico para caminhos absolutos
                                    match = re.search(r'([a-zA-Z]:\\[^\s\'"]+|/[^\s\'"]+)', archive_cmd)
                                    if match:
                                        wal_archive_path = match.group(1)
                                        
                                if wal_archive_path:
                                    log_callback(f"Caminho WAL detectado com sucesso: {wal_archive_path}")

                        log_callback("Forçando rotação de WAL (pg_switch_wal)...")
                        try:
                            cur.execute("SELECT pg_switch_wal()")
                            log_callback("Rotação de WAL executada com sucesso (pg_switch_wal).")
                        except Exception as sw_e:
                            log_callback(f"Aviso ao executar pg_switch_wal (pode exigir privilégio de superusuário ou pg_signal_backend): {sw_e}")
            except Exception as e:
                log_callback(f"Aviso: Falha ao executar pg_switch_wal ou extrair config: {e}")

            if not wal_archive_path:
                raise Exception("Caminho de Arquivamento WAL nÃ£o configurado no servidor e nÃ£o pÃ´de ser extraÃ­do do archive_command do Postgres.")
            if not server.ssh_user:
                raise Exception("UsuÃ¡rio SSH nÃ£o configurado no servidor (necessÃ¡rio para coletar WALs).")

            try:
                import paramiko
                ssh = paramiko.SSHClient()
                ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                
                pkey = None
                ssh_key_content = server.get_ssh_key()
                if ssh_key_content:
                    from io import StringIO
                    for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                        try:
                            pkey = key_class.from_private_key(StringIO(ssh_key_content))
                            break
                        except: continue
                
                ssh.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey)
                if ssh.get_transport():
                    ssh.get_transport().set_keepalive(15)
                sftp = ssh.open_sftp()
                
                remote_wal_path = wal_archive_path.rstrip('/')
                log_callback(f"Listando arquivos em {remote_wal_path}...")
                
                # --- COLETA INCREMENTAL BASEADA EM CONTINUIDADE DE SEQUÊNCIA ---
                # Descobre o último WAL já coletado no backup anterior deste servidor
                last_wal_collected = None
                if new_backup:
                    prev_wal_backup = Backup.query.filter(
                        Backup.server_id == server.id,
                        Backup.mode == 'wal',
                        Backup.status == 'Success',
                        Backup.id != new_backup.id,
                        Backup.last_lsn.isnot(None)
                    ).order_by(Backup.created_at.desc()).first()
                    if prev_wal_backup and prev_wal_backup.last_lsn:
                        last_wal_collected = prev_wal_backup.last_lsn
                        log_callback(f"Retomando coleta a partir do último WAL coletado: {last_wal_collected}")
                    else:
                        log_callback("Primeira coleta de WAL para este servidor (nenhum registro anterior).")
                    # Fecha a transação de leitura imediatamente antes da transferência SSH longa
                    db.session.commit()

                files = sftp.listdir(remote_wal_path)
                if not files:
                    log_callback("Nenhum arquivo de WAL encontrado para coleta.")
                else:
                    self.collected_wal_files = []
                    self.remote_wal_path = remote_wal_path
                    import stat as stat_module

                    # Filtra apenas WALs válidos (24 hex chars), ordena, e aplica continuidade
                    wal_candidates = sorted([
                        f for f in files
                        if len(f) == 24 and all(c in '0123456789abcdefABCDEF' for c in f)
                    ])

                    # Inclui também arquivos de histórico de timeline (.history)
                    history_files = [f for f in files if f.endswith('.history')]

                    # Se há um ponto de retomada, filtra apenas os WALs mais novos
                    if last_wal_collected:
                        wal_to_collect = [f for f in wal_candidates if f > last_wal_collected]
                        if not wal_to_collect:
                            log_callback(f"Nenhum WAL novo encontrado após {last_wal_collected}. Nada a coletar.")
                            if new_backup:
                                new_backup.first_lsn = last_wal_collected
                                new_backup.last_lsn = last_wal_collected
                                db.session.commit()
                            sftp.close()
                            ssh.close()
                            return
                    else:
                        wal_to_collect = wal_candidates

                    # Limite seguro de lote por execução (evita monolitos de centenas de GB após janelas/pausas longas)
                    raw_batch_limit = get_config('wal_max_files_per_batch', '') or os.environ.get('WAL_MAX_FILES_PER_BATCH', '2000')
                    try:
                        max_wal_batch = int(str(raw_batch_limit).strip())
                    except (TypeError, ValueError):
                        max_wal_batch = 2000

                    total_pending_wals = len(wal_to_collect)
                    has_remaining_backlog = False
                    self.has_remaining_wal_backlog = False
                    self.remaining_wal_backlog_count = 0
                    if max_wal_batch > 0 and total_pending_wals > max_wal_batch:
                        remaining_wals = total_pending_wals - max_wal_batch
                        batch_gb = (max_wal_batch * 16.0) / 1024.0
                        log_callback(
                            f"Lote WAL limitado a {max_wal_batch}/{total_pending_wals} arquivo(s) (~{batch_gb:.2f} GB) "
                            f"nesta execução para evitar sobrecarga de disco/tempo. Restam {remaining_wals} arquivo(s) "
                            f"na origem que serão drenados automaticamente em sequência."
                        )
                        wal_to_collect = wal_to_collect[:max_wal_batch]
                        has_remaining_backlog = True
                        self.has_remaining_wal_backlog = True
                        self.remaining_wal_backlog_count = remaining_wals

                    # Valida continuidade da sequência antes de baixar
                    gaps = []
                    from app.utils import get_next_wal_filename
                    for i in range(len(wal_to_collect) - 1):
                        curr_wal = wal_to_collect[i].upper()
                        next_wal = wal_to_collect[i+1].upper()
                        # Se mesma timeline
                        if curr_wal[:8] == next_wal[:8]:
                            expected_next = get_next_wal_filename(curr_wal)
                            if expected_next and next_wal != expected_next:
                                gaps.append((wal_to_collect[i], wal_to_collect[i+1]))

                    if gaps:
                        log_callback(f"AVISO CADEIA WAL: {len(gaps)} gap(s) detectado(s) na sequência a coletar:")
                        for g_start, g_end in gaps[:5]:
                            log_callback(f"  Gap: {g_start} -> {g_end}")
                        log_callback("Os arquivos serão coletados mesmo assim, mas o PITR poderá falhar nesse intervalo.")

                    # Coleta os WALs novos + arquivos de histórico de timeline
                    files_to_download = wal_to_collect + history_files
                    collected_via_native = None
                    use_zstd_inline = (compression != 'none' and bool(shutil.which("zstd")) and bool(shutil.which("tar")))

                    if use_zstd_inline and len(files_to_download) >= 1:
                        # Fecha a sessão SFTP ociosa antes de abrir o stream OpenSSH+ZSTD nativo
                        try:
                            sftp.close()
                        except Exception:
                            pass
                        sftp = None
                        collected_via_native = _collect_wals_via_native_ssh_tar_zst(
                            server,
                            remote_wal_path,
                            files_to_download,
                            backup_filepath,
                            log_callback,
                        )

                    if collected_via_native is None and len(files_to_download) >= 5:
                        # Fallback OpenSSH tar cru (caso zstd não esteja disponível no worker)
                        if sftp is not None:
                            try:
                                sftp.close()
                            except Exception:
                                pass
                            sftp = None
                        collected_via_native = _collect_wals_via_native_ssh_tar(
                            server,
                            remote_wal_path,
                            files_to_download,
                            backup_filepath,
                            log_callback,
                        )

                    if collected_via_native is not None:
                        if has_remaining_backlog:
                            # Mantém arquivos .history na origem enquanto houver backlog pendente de WALs
                            self.collected_wal_files = [f for f in collected_via_native if not f.endswith('.history')]
                        else:
                            self.collected_wal_files = collected_via_native
                    else:
                        # Fallback SFTP (ou lote pequeno < 5 arquivos)
                        if sftp is None:
                            sftp = ssh.open_sftp()
                        verbose_per_file = len(files_to_download) <= 50
                        for idx, f in enumerate(files_to_download, start=1):
                            remote_file = f"{remote_wal_path}/{f}"
                            try:
                                file_stat = sftp.stat(remote_file)
                                if not stat_module.S_ISREG(file_stat.st_mode):
                                    continue
                            except Exception:
                                continue

                            local_file = os.path.join(backup_filepath, f)
                            if os.path.exists(local_file):
                                if verbose_per_file:
                                    log_callback(f"Pulado (já existe): {f}")
                                continue
                            try:
                                sftp.get(remote_file, local_file)
                                if not (has_remaining_backlog and f.endswith('.history')):
                                    self.collected_wal_files.append(f)
                                if verbose_per_file:
                                    log_callback(f"Coletado: {f}")
                                elif idx % 200 == 0 or idx == len(files_to_download):
                                    log_callback(f"[COLETA WAL SFTP] Progresso: {len(self.collected_wal_files)}/{len(files_to_download)} (último: {f})")
                            except Exception as get_err:
                                log_callback(f"Aviso ao coletar {f}: {get_err} (arquivo pode ter sido rotacionado/removido na origem)")

                    # Registra LSN inicial e final no backup para rastreabilidade (prioriza nomes WAL 24-hex)
                    wal_only_collected = [
                        f for f in self.collected_wal_files
                        if len(f) == 24 and all(c in '0123456789abcdefABCDEF' for c in f)
                    ]
                    lsn_source = wal_only_collected or self.collected_wal_files
                    if new_backup and lsn_source:
                        new_backup.first_lsn = lsn_source[0]
                        new_backup.last_lsn = lsn_source[-1]
                        db.session.commit()
                        log_callback(f"Cadeia WAL registrada: {lsn_source[0]} → {lsn_source[-1]} ({len(self.collected_wal_files)} arquivo(s))")
                    elif new_backup and wal_to_collect:
                        new_backup.first_lsn = wal_to_collect[0]
                        new_backup.last_lsn = wal_to_collect[-1]
                        db.session.commit()

                if sftp is not None:
                    try:
                        sftp.close()
                    except Exception:
                        pass
                ssh.close()
                return  # Retorna para não executar o processamento de Popen
            except Exception as e:
                raise Exception(f"Erro na coleta via SSH: {e}")

        else:
            # LÃ³gico (pg_dump)
            last_errors = []
            # Coleta estatÃ­sticas apenas se estiver no contexto de um backup formal (nÃ£o migraÃ§Ã£o)
            if new_backup:
                try:
                    import psycopg
                    update_log(task_id, 'Coletando estatÃ­sticas (Estimativa via Metadados)...')
                    log_callback("\n--- ESTATÃSTICAS PRÃ‰-BACKUP (ESTIMATIVA) ---")
                    conn_string_stats = f"host='{server.host}' port='{server.port}' dbname='{db_name}' user='{server.username}' password='{server.get_password()}'"
                    with psycopg.connect(conn_string_stats, connect_timeout=10) as conn:
                        with conn.cursor() as cur:
                            cur.execute("""
                                SELECT c.relname, c.reltuples::bigint 
                                FROM pg_class c 
                                JOIN pg_namespace n ON n.oid = c.relnamespace 
                                WHERE n.nspname = 'public' AND c.relkind = 'r'
                            """)
                            tables_count = 0
                            for t_name, rc in cur.fetchall():
                                if rc < 0: rc = 0
                                total_source_rows_ref['value'] += rc
                                db.session.add(BackupDetail(backup_id=new_backup.id, table_name=t_name, row_count=rc))
                                log_callback(f"Tabela: {t_name} | Linhas (Est.): {rc}")
                                tables_count += 1
                            log_callback(f"Detalhes de {tables_count} tabelas registrados com sucesso.")
                    db.session.commit()
                    log_callback(f"Total de linhas estimado na origem: {total_source_rows_ref['value']}\n")
                except Exception as e:
                    log_callback(f"Aviso: Falha ao coletar estatÃ­sticas: {e}\n")

            update_log(task_id, f'Iniciando dump lÃ³gico do banco "{db_name}"...')
            pg_dump_cmd = _get_pg_command('pg_dump', version_to_use)
            
            compress_arg = []
            if compression == 'zstd':
                compress_arg = ['-Z', 'zstd:3']
            
            temp_dump_path = f"{backup_filepath}_temp"
            if os.path.exists(temp_dump_path):
                if os.path.isdir(temp_dump_path): shutil.rmtree(temp_dump_path)
                else: os.remove(temp_dump_path)
            
            pg_dump_cmd = _get_pg_command('pg_dump', version_to_use)

            # --- DIAGNÃ“STICO: Verificar a versÃ£o do pg_dump que serÃ¡ executado ---
            try:
                version_check_cmd = [pg_dump_cmd, '--version']
                version_output = subprocess.run(version_check_cmd, capture_output=True, text=True, check=True).stdout.strip()
                log_callback(f"DEBUG: pg_dump a ser executado: {version_output}")
            except Exception as e:
                log_callback(f"AVISO: NÃ£o foi possÃ­vel verificar a versÃ£o do pg_dump em {pg_dump_cmd}: {e}")
            # --- FIM DIAGNÃ“STICO ---

            # Define o formato base do comando pg_dump
            if export_format == 'plain':
                cmd = [pg_dump_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-d', db_name, '-f', temp_dump_path, '-v', '-Fp', '--no-owner', '--no-privileges']
            elif deduplication_enabled:
                # Formato Tar para stream compatÃ­vel com Restic
                cmd = [pg_dump_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-d', db_name, '-Ft']
            else:
                cmd = [pg_dump_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-d', db_name, '-f', temp_dump_path, '-v', '-Fd', '-j', str(effective_parallelism)] + compress_arg

            if schemas:
                for schema in schemas:
                    cmd.extend(['--schema', schema])

            # Exclusão de tabelas transitórias ou temporárias que geram lock conflicts
            excluded_tables = kwargs.get('exclude_tables') or get_config('pg_dump_exclude_tables', '')
            if excluded_tables:
                for tbl_pattern in str(excluded_tables).split(','):
                    tbl_pattern = tbl_pattern.strip()
                    if tbl_pattern:
                        cmd.extend(['--exclude-table', tbl_pattern])

            # Timeout de espera de lock para evitar abortar backups em tabelas ativas/particionadas
            lock_timeout = kwargs.get('lock_wait_timeout') or get_config('pg_dump_lock_wait_timeout', '600000')
            if str(lock_timeout).strip() and str(lock_timeout).strip() != '0':
                cmd.extend(['--lock-wait-timeout', str(lock_timeout).strip()])

            log_callback(f"DEBUG: Comando pg_dump final: {' '.join(shlex.quote(arg) for arg in cmd)}")
            # --- EXECUÃ‡ÃƒO DO PG_DUMP (Modo Simples e Acoplado) ---
            # Removemos a complexidade de `start_new_session=True` e `cpulimit` para garantir confiabilidade.
            stdout_target = subprocess.PIPE if (deduplication_enabled and restic_service) else subprocess.DEVNULL
            process = subprocess.Popen(
                cmd,
                env=dump_env,
                stdout=stdout_target,
                stderr=subprocess.PIPE
            )
            log_callback(f"pg_dump iniciado (PID: {process.pid}).")

            last_errors = []
            
            # Thread para ler stderr em tempo real (evita deadlock de buffer)
            def read_stderr():
                try:
                    for line in iter(process.stderr.readline, b''):
                        decoded_line = line.decode('utf-8', errors='ignore').strip()
                        if decoded_line:
                            log_callback(decoded_line)
                            if "error" in decoded_line.lower() or "fatal" in decoded_line.lower():
                                last_errors.append(decoded_line)
                except Exception as e:
                    pass

            stderr_thread = threading.Thread(target=read_stderr)
            stderr_thread.start()

            # Thread para Keepalives (evita idle_in_transaction timeout em bancos grandes)
            def keepalive_loop():
                try:
                    from app.models import db
                    from sqlalchemy import text
                    with db.engine.connect() as conn:
                        while process.poll() is None:
                            conn.execute(text("SELECT 1"))
                            time.sleep(15)
                except Exception:
                    pass

            keepalive_thread = threading.Thread(target=keepalive_loop)
            keepalive_thread.start()

            # --- PROCESSAMENTO DO STDOUT (DeduplicaÃ§Ã£o ou Disco) ---
            if deduplication_enabled and restic_service:
                try:
                    restic_comp = 'max' if compression == 'zstd' else ('off' if compression == 'none' else 'auto')
                    
                    def progress_callback(p):
                        if new_backup:
                            pct = int(p * 100)
                            if pct > new_backup.percentage and pct % 5 == 0:
                                new_backup.percentage = pct
                                db.session.commit()

                    snapshot_id, size = restic_service.backup_stream(process, f"{db_name}.tar", tags=[server.name, db_name, mode], log_callback=log_callback, progress_callback=progress_callback, backup_id=new_backup.id if new_backup else None, compression_level=restic_comp)
                    
                    process.wait()
                    stderr_thread.join(timeout=5)
                    keepalive_thread.join(timeout=5)
                    
                    if process.returncode != 0:
                         raise Exception(f"pg_dump falhou com cÃ³digo {process.returncode}. Verifique o log para detalhes.")

                    if snapshot_id == "restic_snapshot":
                        raise Exception("Restic finalizou sem retornar ID do snapshot. Verifique o log para detalhes.")

                    log_callback(f"Backup deduplicado concluÃ­do. Snapshot ID: {snapshot_id}")
                    if new_backup:
                        new_backup.backup_format = 'restic'
                        new_backup.checksum = snapshot_id 
                        new_backup.size_bytes = size
                        db.session.commit()
                except Exception as e:
                    process.kill()
                    stderr_thread.join(timeout=2)
                    keepalive_thread.join(timeout=2)
                    if process.returncode != 0:
                        raise Exception(f"pg_dump falhou com cÃ³digo {process.returncode}")
                    raise Exception(f"Falha no backup Restic: {e}")
            else:
                # GravaÃ§Ã£o em disco direta (Sem Restic). O `pg_dump` gerencia a gravaÃ§Ã£o.
                # Como definimos stdout como DEVNULL, podemos apenas fazer wait() sem travar com a thread de stderr.
                process.wait()
                stderr_thread.join(timeout=5)
                keepalive_thread.join(timeout=5)
        
        if 'manifest_path' in locals() and manifest_path and os.path.exists(manifest_path):
            os.remove(manifest_path)

        if process.returncode != 0:
            if temp_dump_path and os.path.exists(temp_dump_path):
                shutil.rmtree(temp_dump_path)
            error_details = " | ".join(last_errors[-2:]) if 'last_errors' in locals() and last_errors else "Verifique o log."
            raise Exception(f"Erro no processo de backup (Exit Code {process.returncode}): {error_details}")
        
        if export_format == 'plain' and temp_dump_path and os.path.exists(temp_dump_path):
            try:
                if shutil.which('sed'):
                    log_callback("Sanitizando dump SQL (removendo 'transaction_timeout')...")
                    pass
            except Exception as e:
                log_callback(f"Aviso: Falha ao sanitizar dump SQL: {e}")
        
        if mode == 'logical' and temp_dump_path and os.path.exists(temp_dump_path):
            log_callback("Movendo arquivos do dump temporÃ¡rio para o diretÃ³rio de backup...")
            
            if os.path.isdir(temp_dump_path):
                os.makedirs(backup_filepath, exist_ok=True)
                for item in os.listdir(temp_dump_path):
                    s = os.path.join(temp_dump_path, item)
                    d = os.path.join(backup_filepath, item)
                    if os.path.isdir(s):
                        shutil.copytree(s, d, dirs_exist_ok=True)
                    else:
                        shutil.copy2(s, d)
                shutil.rmtree(temp_dump_path)
            else:
                if os.path.exists(backup_filepath):
                    try:
                        if os.path.isdir(backup_filepath):
                            shutil.rmtree(backup_filepath)
                        else:
                            os.remove(backup_filepath)
                    except OSError as e:
                        if e.errno == 21: 
                            shutil.rmtree(backup_filepath)
                        else:
                            raise e
                
                os.makedirs(os.path.dirname(backup_filepath), exist_ok=True)
                shutil.move(temp_dump_path, backup_filepath)
    def post_backup_success(self, server, db_name, backup_filepath, log_callback, **kwargs):
        """Remove os arquivos de WAL do servidor de origem apenas se o backup (e upload) foi concluído com sucesso."""
        if hasattr(self, 'collected_wal_files') and self.collected_wal_files:
            log_callback("\n--- LIMPEZA PÓS-BACKUP (WAL) ---")
            log_callback(f"Removendo {len(self.collected_wal_files)} arquivo(s) de WAL da origem ({self.remote_wal_path})...")

            # Caminho rápido: remoção em lote via OpenSSH + xargs -0 rm -f (evita milhares de round-trips SFTP)
            if len(self.collected_wal_files) >= 5:
                if _remove_wals_via_native_ssh_batch(server, self.remote_wal_path, self.collected_wal_files, log_callback):
                    return

            try:
                import paramiko
                ssh = paramiko.SSHClient()
                ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                
                pkey = None
                ssh_key_content = server.get_ssh_key()
                if ssh_key_content:
                    from io import StringIO
                    for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                        try:
                            pkey = key_class.from_private_key(StringIO(ssh_key_content))
                            break
                        except: continue
                
                ssh.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey, timeout=20)
                sftp = ssh.open_sftp()
                
                verbose_per_file = len(self.collected_wal_files) <= 50
                removed_count = 0
                for idx, f in enumerate(self.collected_wal_files, start=1):
                    remote_file = f"{self.remote_wal_path}/{f}"
                    try:
                        sftp.remove(remote_file)
                        removed_count += 1
                        if verbose_per_file:
                            log_callback(f"Removido da origem: {f}")
                        elif idx % 500 == 0 or idx == len(self.collected_wal_files):
                            log_callback(f"[LIMPEZA WAL SFTP] Removidos {removed_count}/{len(self.collected_wal_files)} arquivo(s)...")
                    except Exception as re_err:
                        log_callback(f"Aviso: Não foi possível remover o arquivo WAL {f} da origem: {re_err}")
                
                sftp.close()
                ssh.close()
            except Exception as e:
                log_callback(f"Aviso: Falha ao conectar para limpar arquivos WAL da origem: {e}")
