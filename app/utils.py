import os
import time
import shutil
import subprocess
import hashlib
import socket
import ipaddress
import threading
from datetime import datetime as dt, timezone
import shlex
from cryptography.fernet import Fernet, MultiFernet
from flask import current_app
from app.config_utils import get_config

def get_fernet_instance(custom_key=None):
    """
    Retorna uma instância MultiFernet aceitando a chave primária atual e chaves históricas rotacionadas.
    Permite descriptografar credenciais e backups criados com chaves anteriores sem invalidar a chave primária.
    """
    keys_list = []
    if custom_key:
        keys_list.append(custom_key if isinstance(custom_key, str) else custom_key.decode())
    
    try:
        primary_key = current_app.config.get('ENCRYPTION_KEY', '') if current_app else os.environ.get('ENCRYPTION_KEY', '')
        if primary_key:
            keys_list.append(primary_key if isinstance(primary_key, str) else primary_key.decode())
        
        old_keys = current_app.config.get('OLD_ENCRYPTION_KEYS', '') if current_app else os.environ.get('OLD_ENCRYPTION_KEYS', '')
        if old_keys:
            if isinstance(old_keys, str):
                keys_list.extend([k.strip() for k in old_keys.split(',') if k.strip()])
    except Exception:
        pass

    seen = set()
    unique_keys = [k for k in keys_list if k and not (k in seen or seen.add(k))]
    
    fernets = []
    for k in unique_keys:
        try:
            fernets.append(Fernet(k.encode() if isinstance(k, str) else k))
        except Exception:
            pass
            
    if not fernets:
        raise RuntimeError("Nenhuma chave de criptografia Fernet válida encontrada (ENCRYPTION_KEY).")
        
    return MultiFernet(fernets)

def run_ssh_checked(ssh_client, command, log_callback=None):
    """
    Executa um comando SSH verificando rigorosamente o código de retorno (exit status).
    Lança RuntimeError se o comando falhar (código != 0).
    """
    if log_callback:
        log_callback(f"[SSH EXEC] {command}")
    stdin, stdout, stderr = ssh_client.exec_command(command)
    exit_status = stdout.channel.recv_exit_status()
    out_str = stdout.read().decode('utf-8', errors='replace').strip()
    err_str = stderr.read().decode('utf-8', errors='replace').strip()
    
    if exit_status != 0:
        err_msg = f"Comando remoto via SSH falhou [Código {exit_status}]: {command}\nErro: {err_str or out_str}"
        if log_callback:
            log_callback(f"ERRO SSH: {err_msg}")
        raise RuntimeError(err_msg)
    
    return out_str


try:
    from zoneinfo import ZoneInfo
except ImportError:
    from dateutil.tz import gettz as ZoneInfo

SUPPORTED_PG_VERSIONS = ['12', '13', '14', '15', '16', '17', '18']

def get_local_datetime(dt_obj):
    """Converte datetime UTC para o timezone configurado (padrão: America/Sao_Paulo)."""
    if not dt_obj: return None
    tz_name = get_config('system_timezone', 'America/Sao_Paulo')
    try:
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=timezone.utc)
        return dt_obj.astimezone(ZoneInfo(tz_name))
    except Exception:
        return dt_obj

def get_ionice_cmd():
    """Retorna comando ionice se disponível no sistema (Linux) para controle de pressão I/O."""
    if os.name == 'posix' and shutil.which('ionice'):
        return ['ionice', '-c2', '-n7']
    return []

def _get_pg_command(command_name, server_version_str):
    """Retorna o caminho para o executável do PostgreSQL (pg_dump, pg_restore)."""
    if not server_version_str:
        return command_name

    try:
        import re
        match = re.search(r'(\d+)', str(server_version_str))
        major_version = match.group(1) if match else ''
    except:
        major_version = ''

    if os.name == 'nt':
        if major_version:
            for pf in [os.environ.get('ProgramFiles', 'C:\\Program Files'), os.environ.get('ProgramFiles(x86)', 'C:\\Program Files (x86)')]:
                win_path = os.path.join(pf, 'PostgreSQL', major_version, 'bin', f'{command_name}.exe')
                if os.path.exists(win_path):
                    return win_path
        for pf in [os.environ.get('ProgramFiles', 'C:\\Program Files'), os.environ.get('ProgramFiles(x86)', 'C:\\Program Files (x86)')]:
            pg_base = os.path.join(pf, 'PostgreSQL')
            if os.path.exists(pg_base):
                for v in ['18', '17', '16', '15', '14']:
                    v_path = os.path.join(pg_base, v, 'bin', f'{command_name}.exe')
                    if os.path.exists(v_path):
                        return v_path
        return f"{command_name}.exe"

    if major_version in SUPPORTED_PG_VERSIONS:
        cmd_path = f'/usr/lib/postgresql/{major_version}/bin/{command_name}'
        if os.path.exists(cmd_path):
            return cmd_path
    
    if major_version and major_version.isdigit() and int(major_version) > int(SUPPORTED_PG_VERSIONS[-1]):
        latest_supported_version = SUPPORTED_PG_VERSIONS[-1]
        cmd_path = f'/usr/lib/postgresql/{latest_supported_version}/bin/{command_name}'
        if os.path.exists(cmd_path):
            return cmd_path

    return command_name


def _get_directory_size(path):
    """Calcula o tamanho total de um diretório somando o tamanho de todos os arquivos."""
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                total_size += os.path.getsize(fp)
    return total_size

def _calculate_parallelism(requested_parallelism):
    """Calcula o paralelismo ideal."""
    if requested_parallelism > 0:
        return requested_parallelism
    try:
        cpu_count = os.cpu_count()
        return max(1, (cpu_count or 1) - 1)
    except:
        return 1

def encrypt_file(input_path, output_path, password):
    """Criptografa um arquivo usando OpenSSL AES-256-CBC."""
    if not password: raise Exception("Senha de criptografia não fornecida.")
    enc_env = os.environ.copy()
    enc_env['ENC_PASS'] = password
    cmd = ['openssl', 'enc', '-aes-256-cbc', '-salt', '-pbkdf2', '-in', input_path, '-out', output_path, '-pass', 'env:ENC_PASS']
    subprocess.run(cmd, env=enc_env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

def decrypt_file(input_path, output_path, password):
    """Descriptografa um arquivo usando OpenSSL AES-256-CBC."""
    if not password: raise Exception("Senha de criptografia não fornecida.")
    enc_env = os.environ.copy()
    enc_env['ENC_PASS'] = password
    cmd = ['openssl', 'enc', '-d', '-aes-256-cbc', '-salt', '-pbkdf2', '-in', input_path, '-out', output_path, '-pass', 'env:ENC_PASS']
    subprocess.run(cmd, env=enc_env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

def calculate_file_hash(filepath):
    """Calcula o hash SHA256 de um arquivo."""
    sha256_hash = hashlib.sha256()
    with open(filepath, "rb") as f:
        for byte_block in iter(lambda: f.read(4096), b""):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()

def set_linux_immutability(filepath, immutable=True, log_callback=None):
    """Define ou remove o atributo imutável (+i) em Linux ou Read-Only (+R) em Windows."""
    if log_callback is None:
        def log_callback(msg): print(msg, flush=True)

    try:
        if not os.path.exists(filepath): return True

        if os.name == 'nt':
            flag = '+R' if immutable else '-R'
            cmd = ['attrib', flag, filepath]
            if os.path.isdir(filepath):
                cmd.extend(['/S', '/D'])
            result = subprocess.run(cmd, check=False, capture_output=True, text=True)
            if result.returncode != 0:
                log_callback(f"Aviso: Falha ao alterar atributos Windows ({filepath}). Erro: {result.stderr.strip()}")
                return False
            return True

        if os.name != 'posix': return True
        flag = '+i' if immutable else '-i'
        if not shutil.which('chattr'):
            log_callback("Aviso: Comando 'chattr' não encontrado.")
            return not immutable
        
        if os.path.isdir(filepath):
             cmd = ['chattr', '-R', flag, filepath]
        else:
             cmd = ['chattr', flag, filepath]
             
        result = subprocess.run(cmd, check=False, capture_output=True, text=True)
        if result.returncode != 0:
            log_callback(f"Aviso: Falha ao alterar imutabilidade ({filepath}). Erro: {result.stderr.strip()}")
            return False
        return True
    except Exception as e:
        log_callback(f"Aviso: Falha ao alterar imutabilidade ({filepath}): {e}")
        return False


def is_safe_url(url):
    """
    Valida URLs para prevenir Server-Side Request Forgery (SSRF).

    Rejeita URLs com esquema inválido, sem hostname, com IPs link-local/multicast,
    ou com IPs de loopback apontando para portas de serviços internos sensíveis.
    """
    if not url:
        return False
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ['http', 'https']:
            return False

        hostname = parsed.hostname
        if not hostname:
            return False

        ip = socket.gethostbyname(hostname)
        ip_obj = ipaddress.ip_address(ip)

        if ip_obj.is_link_local or ip_obj.is_multicast:
            return False

        # Bloqueia acesso a serviços internos via loopback
        if ip_obj.is_loopback and parsed.port in [6379, 5432, 1433, 3306, 22]:
            return False

        return True
    except Exception:
        return False


def parse_backup_label(backup_dir_or_file):
    """
    Lê e analisa o arquivo backup_label contido no backup físico do PostgreSQL.
    Retorna um dicionário com start_wal_file, stop_wal_file, start_lsn, stop_lsn e start_time.
    """
    label_path = None
    if os.path.isdir(backup_dir_or_file):
        for candidate in ['backup_label', 'backup_label.old']:
            p = os.path.join(backup_dir_or_file, candidate)
            if os.path.isfile(p):
                label_path = p
                break
            # Verifica em subdiretórios
            for root, _, files in os.walk(backup_dir_or_file):
                if candidate in files:
                    label_path = os.path.join(root, candidate)
                    break
            if label_path: break
    elif os.path.isfile(backup_dir_or_file) and (backup_dir_or_file.endswith('backup_label') or backup_dir_or_file.endswith('backup_label.old')):
        label_path = backup_dir_or_file

    if not label_path or not os.path.exists(label_path):
        return None

    res = {}
    try:
        with open(label_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()

        import re
        start_match = re.search(r'START WAL LOCATION:\s*([0-9A-Fa-f/]+)\s*\(file\s+([0-9A-Fa-f]{24})\)', content)
        if start_match:
            res['start_lsn'] = start_match.group(1)
            res['start_wal_file'] = start_match.group(2)

        stop_match = re.search(r'STOP WAL LOCATION:\s*([0-9A-Fa-f/]+)\s*\(file\s+([0-9A-Fa-f]{24})\)', content)
        if stop_match:
            res['stop_lsn'] = stop_match.group(1)
            res['stop_wal_file'] = stop_match.group(2)

        checkpoint_match = re.search(r'CHECKPOINT LOCATION:\s*([0-9A-Fa-f/]+)', content)
        if checkpoint_match:
            res['checkpoint_lsn'] = checkpoint_match.group(1)

        time_match = re.search(r'START TIME:\s*([^\n]+)', content)
        if time_match:
            res['start_time'] = time_match.group(1).strip()
    except Exception as e:
        print(f"Erro ao ler backup_label: {e}")

    return res


def get_next_wal_filename(wal_file):
    """
    Calcula o nome do próximo arquivo de WAL na sequência matemática do PostgreSQL.
    Formato: TTTTTTTT LLLLLLLL SSSSSSSS (8 + 8 + 8 = 24 caracteres hex)
    """
    if not wal_file or len(wal_file) != 24:
        return None

    try:
        timeline = int(wal_file[:8], 16)
        log_id = int(wal_file[8:16], 16)
        seg_id = int(wal_file[16:24], 16)

        seg_id += 1
        if seg_id > 0xFF:
            seg_id = 0
            log_id += 1

        return f"{timeline:08X}{log_id:08X}{seg_id:08X}"
    except Exception:
        return None


def verify_wal_chain(wal_dir_or_files, start_wal_file, stop_wal_file=None):
    """
    Valida a continuidade matemática da cadeia de WAL a partir de start_wal_file.
    Retorna (is_valid: bool, missing_files: list, scanned_count: int, message: str)
    """
    if not start_wal_file:
        return True, [], 0, "Nenhum WAL inicial informado para validação."

    available_files = set()
    if isinstance(wal_dir_or_files, (list, set)):
        available_files = set(os.path.basename(f).upper() for f in wal_dir_or_files)
    elif isinstance(wal_dir_or_files, str) and os.path.isdir(wal_dir_or_files):
        for root, _, files in os.walk(wal_dir_or_files):
            for f in files:
                if len(f) == 24 and all(c in '0123456789ABCDEFabcdef' for c in f):
                    available_files.add(f.upper())

    missing = []
    current_wal = start_wal_file.upper()
    scanned_count = 0
    max_scan = 10000

    while scanned_count < max_scan:
        scanned_count += 1

        if current_wal not in available_files:
            # Tenta verificar se houve transição de timeline
            timeline = int(current_wal[:8], 16)
            next_timeline_wal = f"{timeline+1:08X}{current_wal[8:]}"
            if next_timeline_wal in available_files:
                current_wal = next_timeline_wal
            else:
                missing.append(current_wal)

        if stop_wal_file and current_wal == stop_wal_file.upper():
            break

        if len(missing) >= 3 and not stop_wal_file:
            break

        next_wal = get_next_wal_filename(current_wal)
        if not next_wal:
            break
        current_wal = next_wal

    is_valid = (len(missing) == 0)
    if is_valid:
        msg = f"Cadeia de WAL 100% contínua ({scanned_count} segmentos validados sem lacunas)."
    else:
        msg = f"Lacuna de WAL detectada! {len(missing)} arquivo(s) ausente(s) na sequência (Ex: {missing[0]})."

    return is_valid, missing, scanned_count, msg


def compress_directory_with_logging(source_dir, output_zip_base, log_callback, heartbeat_interval=30):
    """
    Compacta um diretório em formato ZIP com cálculo prévio de arquivos/tamanho,
    heartbeat periódico em thread em segundo plano e estatísticas de duração/tamanho final.
    """
    start_time = time.time()
    total_bytes = 0
    file_count = 0

    for root, _, files in os.walk(source_dir):
        for f in files:
            file_count += 1
            fp = os.path.join(root, f)
            if not os.path.islink(fp):
                try:
                    total_bytes += os.path.getsize(fp)
                except Exception:
                    pass

    size_mb = total_bytes / (1024 * 1024)
    size_str = f"{size_mb / 1024:.2f} GB" if size_mb >= 1024 else f"{size_mb:.2f} MB"

    log_callback(f"Iniciando compactação ZIP do diretório '{os.path.basename(source_dir)}' ({file_count} arquivos, {size_str})...")

    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.wait(heartbeat_interval):
            elapsed = int(time.time() - start_time)
            mins, secs = divmod(elapsed, 60)
            hrs, mins = divmod(mins, 60)
            time_str = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs else f"{mins:02d}:{secs:02d}"
            log_callback(f"[COMPACTAÇÃO EM ANDAMENTO] Tempo decorrido: {time_str}...")

    hb_thread = threading.Thread(target=heartbeat, daemon=True)
    hb_thread.start()

    try:
        import zipfile
        already_compressed_exts = ('.zst', '.zstd', '.gz', '.bz2', '.xz', '.lz4', '.zip')
        zip_filepath = f"{output_zip_base}.zip"
        with zipfile.ZipFile(zip_filepath, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for root, _, files in os.walk(source_dir):
                for f in files:
                    fp = os.path.join(root, f)
                    if os.path.islink(fp):
                        continue
                    arcname = os.path.relpath(fp, source_dir)
                    comp_type = zipfile.ZIP_STORED if f.lower().endswith(already_compressed_exts) else zipfile.ZIP_DEFLATED
                    zf.write(fp, arcname=arcname, compress_type=comp_type)
        elapsed = time.time() - start_time
        mins, secs = divmod(int(elapsed), 60)
        hrs, mins = divmod(mins, 60)
        dur_str = f"{hrs}h {mins}m {secs}s" if hrs else (f"{mins}m {secs}s" if mins else f"{secs}s")

        compressed_size_mb = os.path.getsize(zip_filepath) / (1024 * 1024)
        c_size_str = f"{compressed_size_mb / 1024:.2f} GB" if compressed_size_mb >= 1024 else f"{compressed_size_mb:.2f} MB"
        log_callback(f"Compactação concluída com sucesso em {dur_str}. Arquivo gerado: {os.path.basename(zip_filepath)} ({c_size_str}).")
        return zip_filepath
    except Exception as e:
        elapsed = time.time() - start_time
        log_callback(f"ERRO durante a compactação (tempo decorrido: {int(elapsed)}s): {e}")
        raise e
    finally:
        stop_heartbeat.set()
        hb_thread.join(timeout=2)


def compress_directory_tar_zst_with_logging(source_dir, output_tar_zst_path, log_callback, heartbeat_interval=30, compression_level=3):
    """
    Compacta um diretório em formato .tar.zst usando tar + zstd multi-thread (-T0),
    com dreno dedicado de stderr, heartbeat periódico e estatísticas de duração/tamanho final.
    """
    start_time = time.time()
    total_bytes = 0
    file_count = 0

    for root, _, files in os.walk(source_dir):
        for f in files:
            file_count += 1
            fp = os.path.join(root, f)
            if not os.path.islink(fp):
                try:
                    total_bytes += os.path.getsize(fp)
                except Exception:
                    pass

    size_mb = total_bytes / (1024 * 1024)
    size_str = f"{size_mb / 1024:.2f} GB" if size_mb >= 1024 else f"{size_mb:.2f} MB"

    log_callback(
        f"Iniciando compactação TAR+ZSTD multi-thread (-T0 -{compression_level}) do diretório "
        f"'{os.path.basename(source_dir)}' ({file_count} arquivos, {size_str})..."
    )

    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.wait(heartbeat_interval):
            elapsed = int(time.time() - start_time)
            mins, secs = divmod(elapsed, 60)
            hrs, mins = divmod(mins, 60)
            time_str = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs else f"{mins:02d}:{secs:02d}"
            cur_mb = 0.0
            try:
                if os.path.exists(output_tar_zst_path):
                    cur_mb = os.path.getsize(output_tar_zst_path) / (1024 * 1024)
            except OSError:
                pass
            cur_str = f"{cur_mb / 1024:.2f} GB" if cur_mb >= 1024 else f"{cur_mb:.1f} MB"
            log_callback(f"[COMPACTAÇÃO ZSTD EM ANDAMENTO] Tempo decorrido: {time_str} | Gravado: {cur_str}...")

    hb_thread = threading.Thread(target=heartbeat, daemon=True)
    hb_thread.start()

    tar_proc = None
    zstd_proc = None
    try:
        tar_proc = subprocess.Popen(
            ["tar", "-C", source_dir, "-cf", "-", "."],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        zstd_proc = subprocess.Popen(
            ["zstd", "-T0", f"-{int(compression_level)}", "-f", "-q", "-o", output_tar_zst_path],
            stdin=tar_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        # Fecha stdout de tar no processo pai para propagação correta de SIGPIPE
        tar_proc.stdout.close()

        tar_err_lines = []
        zstd_err_lines = []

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

        t_tar = threading.Thread(target=drain_err, args=(tar_proc.stderr, tar_err_lines), daemon=True)
        t_zstd = threading.Thread(target=drain_err, args=(zstd_proc.stderr, zstd_err_lines), daemon=True)
        t_tar.start()
        t_zstd.start()

        zstd_rc = zstd_proc.wait()
        tar_rc = tar_proc.wait()
        t_tar.join(timeout=5)
        t_zstd.join(timeout=5)

        if tar_rc != 0 or zstd_rc != 0 or not os.path.isfile(output_tar_zst_path):
            err_msg = " | ".join((tar_err_lines + zstd_err_lines)[-4:]) or f"tar_rc={tar_rc}, zstd_rc={zstd_rc}"
            raise RuntimeError(f"Falha na compactação TAR+ZSTD: {err_msg}")

        elapsed = max(time.time() - start_time, 0.01)
        mins, secs = divmod(int(elapsed), 60)
        hrs, mins = divmod(mins, 60)
        dur_str = f"{hrs}h {mins}m {secs}s" if hrs else (f"{mins}m {secs}s" if mins else f"{secs}s")

        compressed_size_mb = os.path.getsize(output_tar_zst_path) / (1024 * 1024)
        c_size_str = f"{compressed_size_mb / 1024:.2f} GB" if compressed_size_mb >= 1024 else f"{compressed_size_mb:.2f} MB"
        raw_mb_s = size_mb / elapsed if size_mb > 0 else 0.0
        log_callback(
            f"Compactação TAR+ZSTD concluída com sucesso em {dur_str} ({raw_mb_s:.1f} MB/s). "
            f"Arquivo gerado: {os.path.basename(output_tar_zst_path)} ({c_size_str})."
        )
        return output_tar_zst_path
    except Exception as e:
        elapsed = time.time() - start_time
        for proc in (zstd_proc, tar_proc):
            if proc and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        if os.path.isfile(output_tar_zst_path):
            try:
                os.remove(output_tar_zst_path)
            except OSError:
                pass
        log_callback(f"ERRO durante a compactação TAR+ZSTD (tempo decorrido: {int(elapsed)}s): {e}")
        raise
    finally:
        stop_heartbeat.set()
        hb_thread.join(timeout=2)


def validate_restored_database(host, port, username, dbname, password, log_callback=None):
    """
    Executa Smoke Test de validação pós-restore no PostgreSQL:
    1. Conecta à base recém-restaurada.
    2. Valida se a base saiu do modo recovery.
    3. Conta as tabelas de usuário (pg_tables).
    4. Registra o LSN final de replay.
    """
    if log_callback is None:
        def log_callback(msg): print(msg, flush=True)

    if not dbname or dbname.upper() == 'ALL':
        actual_db = 'postgres'
        is_cluster = True
    else:
        actual_db = dbname
        is_cluster = False

    log_callback(f"\n--- INICIANDO VALIDAÇÃO ATÔMICA PÓS-RESTORE (SMOKE TEST: {actual_db.upper()}) ---")
    try:
        import psycopg
        conn_str = f"host={host} port={port} dbname={actual_db} user={username} password={password} connect_timeout=15"
        with psycopg.connect(conn_str) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_is_in_recovery();")
                in_recovery = cur.fetchone()[0]
                if in_recovery:
                    raise RuntimeError(f"O PostgreSQL ainda está em modo de recuperação (recovery mode).")
                
                if is_cluster:
                    cur.execute("SELECT datname FROM pg_database WHERE datistemplate = false ORDER BY datname;")
                    dbs = [r[0] for r in cur.fetchall()]
                    log_callback(f"Smoke Test (Cluster FULL): {len(dbs)} bases de dados ativas identificadas no cluster: {', '.join(dbs)}")
                else:
                    cur.execute("SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema');")
                    table_count = cur.fetchone()[0]
                    log_callback(f"Smoke Test: {table_count} tabelas de usuário validadas com sucesso no banco '{actual_db}'.")
                
                try:
                    cur.execute("SELECT pg_last_wal_replay_lsn();")
                    lsn = cur.fetchone()[0]
                    log_callback(f"LSN de conclusão de replay: {lsn}")
                except Exception:
                    try:
                        cur.execute("SELECT pg_current_wal_lsn();")
                        lsn = cur.fetchone()[0]
                        log_callback(f"LSN atual do PostgreSQL: {lsn}")
                    except Exception:
                        pass
        log_callback("--- SMOKE TEST CONCLUÍDO COM SUCESSO: BANCO ÍNTEGRO E PRONTO ---")
        return True
    except Exception as e:
        err_msg = f"Falha na Validação Pós-Restore (Smoke Test): {e}"
        log_callback(f"ERRO DE VALIDAÇÃO: {err_msg}")
        raise RuntimeError(err_msg)


