import shlex
import os
import time
import shutil
import subprocess
import threading
import traceback
import re
import tarfile
import zipfile
from datetime import datetime as dt, timedelta, timezone
from flask import current_app
from celery import shared_task
from celery.exceptions import Retry
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import OperationalError

from app.models import db, Backup, Restore, Migration, Server
from app.cloud_service import download_backup_from_cloud
from app.utils import _get_pg_command, get_local_datetime
from app.config_utils import get_config


def _normalize_preload_lib_name(lib_name):
    """Normaliza nome de biblioteca PostgreSQL removendo aspas, $libdir/ e sufixo .so."""
    cleaned = (lib_name or '').strip().strip("'\"").strip()
    if cleaned.startswith('$libdir/'):
        cleaned = cleaned[len('$libdir/'):]
    if cleaned.endswith('.so'):
        cleaned = cleaned[:-3]
    return os.path.basename(cleaned) if '/' in cleaned else cleaned


def _is_tar_zst_filename(path):
    """Retorna True se o caminho/nome terminar em .tar.zst ou .tar.zstd."""
    return bool(path) and str(path).lower().endswith(('.tar.zst', '.tar.zstd'))


def _extract_tar_zst_local(archive_path, dest_dir):
    """Extrai um arquivo .tar.zst/.tar.zstd localmente em dest_dir usando zstd -dc -T0 | tar -xf -
    com dreno dedicado de stderr. Usa fallback Python zstandard+tarfile se o binário zstd não existir.
    """
    os.makedirs(dest_dir, exist_ok=True)
    if shutil.which("zstd") and shutil.which("tar"):
        zstd_proc = subprocess.Popen(
            ["zstd", "-dc", "-T0", archive_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        tar_proc = subprocess.Popen(
            ["tar", "-xf", "-", "-C", dest_dir],
            stdin=zstd_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        zstd_proc.stdout.close()

        zstd_err = []
        tar_err = []

        def _drain(stream, dest):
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

        t_z = threading.Thread(target=_drain, args=(zstd_proc.stderr, zstd_err), daemon=True)
        t_t = threading.Thread(target=_drain, args=(tar_proc.stderr, tar_err), daemon=True)
        t_z.start()
        t_t.start()

        tar_rc = tar_proc.wait()
        zstd_rc = zstd_proc.wait()
        t_z.join(timeout=5)
        t_t.join(timeout=5)

        if tar_rc != 0 or zstd_rc != 0:
            err_msg = " | ".join((zstd_err + tar_err)[-4:]) or f"zstd_rc={zstd_rc}, tar_rc={tar_rc}"
            raise Exception(f"Erro ao extrair arquivo .tar.zst ({os.path.basename(archive_path)}): {err_msg}")
        return

    import zstandard
    dctx = zstandard.ZstdDecompressor()
    with open(archive_path, 'rb') as fh:
        with dctx.stream_reader(fh) as reader:
            with tarfile.open(fileobj=reader, mode='r|*') as tf:
                tf.extractall(dest_dir)


def _check_remote_has_zstd(ssh):
    """Verifica uma única vez via SSH se o binário zstd está instalado no servidor remoto."""
    try:
        _, stdout, stderr = ssh.exec_command("command -v zstd >/dev/null 2>&1")
        rc = stdout.channel.recv_exit_status()
        try:
            stdout.read()
            stderr.read()
        except Exception:
            pass
        return rc == 0
    except Exception:
        return False


def _stream_wal_package_to_ssh(ssh, wal_file, filename, remote_data_dir, remote_wal_dir, task_id, remote_has_zstd=None):
    """Envia e extrai um pacote WAL (.zip, .tar.zst/.tar.zstd, .tar.gz/.tgz/.tar ou arquivo WAL avulso)
    no servidor remoto via SSH, drenando stderr em thread dedicada para evitar deadlock de pipe.
    Para .tar.zst: usa descompressão remota (zstd -dc | sudo tar -xf -) se zstd existir no destino,
    ou descompressão local on-the-fly (zstd -dc -T0 -> sudo tar -xf -) caso o destino não possua zstd.
    """
    wal_lower = wal_file.lower()
    is_zip = wal_lower.endswith('.zip')
    is_tar_zst = _is_tar_zst_filename(wal_file)
    is_tar = wal_lower.endswith(('.tar.gz', '.tgz', '.tar'))

    local_decompress_zstd = False
    if is_zip:
        remote_temp_zip = f"{remote_data_dir}/pg_wal/temp_sysbkp_wal_{task_id}.zip"
        unzip_cmd = f"sudo tee {remote_temp_zip} > /dev/null && sudo unzip -q -o {remote_temp_zip} -d {remote_wal_dir} && sudo rm -f {remote_temp_zip}"
    elif is_tar_zst:
        if remote_has_zstd is None:
            remote_has_zstd = _check_remote_has_zstd(ssh)
        if remote_has_zstd:
            unzip_cmd = f"zstd -dc | sudo tar -xf - -C {shlex.quote(remote_wal_dir)}"
        else:
            local_decompress_zstd = True
            unzip_cmd = f"sudo tar -xf - -C {shlex.quote(remote_wal_dir)}"
    elif is_tar:
        tar_flag = "xzf" if wal_lower.endswith('.gz') or wal_lower.endswith('.tgz') else "xf"
        unzip_cmd = f"sudo tar -{tar_flag} - -C {remote_wal_dir}"
    else:
        unzip_cmd = f"sudo tee {remote_wal_dir}/{filename} > /dev/null"

    stdin_wal, stdout_wal, stderr_wal = ssh.exec_command(unzip_cmd)
    stderr_chunks = []

    def _drain_remote_stderr():
        try:
            data = stderr_wal.read()
            if data:
                stderr_chunks.append(data.decode('utf-8', errors='ignore'))
        except Exception:
            pass

    t_err = threading.Thread(target=_drain_remote_stderr, daemon=True)
    t_err.start()

    if local_decompress_zstd:
        zstd_err = []
        if shutil.which("zstd"):
            zstd_proc = subprocess.Popen(
                ["zstd", "-dc", "-T0", wal_file],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            def _drain_local_zstd_err():
                try:
                    for raw in iter(zstd_proc.stderr.readline, b''):
                        line = raw.decode('utf-8', errors='ignore').strip()
                        if line and len(zstd_err) < 30:
                            zstd_err.append(line)
                except Exception:
                    pass
                finally:
                    try:
                        zstd_proc.stderr.close()
                    except Exception:
                        pass

            t_zerr = threading.Thread(target=_drain_local_zstd_err, daemon=True)
            t_zerr.start()
            try:
                while True:
                    chunk = zstd_proc.stdout.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    stdin_wal.channel.sendall(chunk)
            finally:
                try:
                    zstd_proc.stdout.close()
                except Exception:
                    pass
                stdin_wal.channel.shutdown_write()
            zstd_rc = zstd_proc.wait()
            t_zerr.join(timeout=5)
            remote_rc = stdout_wal.channel.recv_exit_status()
            t_err.join(timeout=5)
            if zstd_rc != 0:
                raise Exception(f"Erro ao descomprimir pacote WAL local ({filename}): {' | '.join(zstd_err[-3:]) or zstd_rc}")
            if remote_rc != 0:
                raise Exception(f"Erro ao extrair pacote de WAL ({filename}): {''.join(stderr_chunks)}")
            return
        else:
            import zstandard
            dctx = zstandard.ZstdDecompressor()
            with open(wal_file, 'rb') as f_wal:
                with dctx.stream_reader(f_wal) as reader:
                    while True:
                        chunk = reader.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        stdin_wal.channel.sendall(chunk)
            stdin_wal.channel.shutdown_write()
    else:
        with open(wal_file, 'rb') as f_wal:
            while True:
                chunk = f_wal.read(4 * 1024 * 1024)
                if not chunk:
                    break
                stdin_wal.channel.sendall(chunk)
        stdin_wal.channel.shutdown_write()

    remote_rc = stdout_wal.channel.recv_exit_status()
    t_err.join(timeout=5)
    if remote_rc != 0:
        raise Exception(f"Erro ao extrair pacote de WAL ({filename}): {''.join(stderr_chunks)}")


def _extract_missing_preload_library(log_text):
    """
    Extrai o nome da biblioteca ausente a partir de mensagens FATAL do PostgreSQL:
      FATAL: could not access file "pg_cron": No such file or directory
      FATAL: could not load library "/usr/pgsql-18/lib/pg_cron.so": ...
    Retorna None se não houver erro de biblioteca ausente.
    """
    if not log_text:
        return None
    patterns = [
        r'FATAL:\s+could not access file "([^"]+)":\s*No such file or directory',
        r'FATAL:\s+could not load library "([^"]+)":',
    ]
    for pat in patterns:
        match = re.search(pat, log_text)
        if match:
            raw_lib = match.group(1).strip()
            norm = _normalize_preload_lib_name(raw_lib)
            if norm:
                return norm
    return None


def _parse_preload_libraries_value(raw_value):
    """Divide o valor de shared_preload_libraries em uma lista limpa de bibliotecas."""
    if not raw_value:
        return []
    val = raw_value.strip().strip("'\"")
    if not val:
        return []
    return [item.strip().strip("'\"") for item in val.split(',') if item.strip().strip("'\"")]


def _filter_preload_libraries(raw_value, missing_libs):
    """
    Remove de raw_value as bibliotecas presentes em missing_libs (comparação normalizada).
    Retorna (kept_list, removed_list, new_value_str).
    """
    missing_norm = {_normalize_preload_lib_name(m).lower() for m in (missing_libs or []) if m}
    libs = _parse_preload_libraries_value(raw_value)
    kept = []
    removed = []
    for lib in libs:
        if _normalize_preload_lib_name(lib).lower() in missing_norm:
            removed.append(lib)
        else:
            kept.append(lib)
    return kept, removed, ", ".join(kept)


def _read_remote_effective_preload_libraries(ssh, remote_data_dir):
    """Lê o valor efetivo de shared_preload_libraries no PGDATA remoto (conf -> conf.d -> auto.conf)."""
    q_dir = shlex.quote(remote_data_dir)
    read_cmd = (
        f"sudo bash -c '"
        f"for f in {q_dir}/postgresql.conf {q_dir}/conf.d/*.conf {q_dir}/postgresql.auto.conf; do "
        f"  if [ -f \"$f\" ]; then "
        f"    grep -E \"^[[:space:]]*shared_preload_libraries[[:space:]]*=\" \"$f\" 2>/dev/null; "
        f"  fi; "
        f"done'"
    )
    _, stdout, _ = ssh.exec_command(read_cmd)
    lines = [ln.strip() for ln in stdout.read().decode(errors='ignore').splitlines() if ln.strip()]
    if not lines:
        return ""
    last_line = lines[-1]
    # Remove comentário inline após aspas e extrai valor após '='
    if '=' not in last_line:
        return ""
    rhs = last_line.split('=', 1)[1].strip()
    m = re.match(r"^'([^']*)'", rhs)
    if m:
        return m.group(1)
    return rhs.split('#', 1)[0].strip().strip("'\"")


def _write_remote_preload_libraries_override(ssh, remote_data_dir, new_value):
    """Grava override de shared_preload_libraries em postgresql.auto.conf sem corromper postgresql.conf."""
    q_auto = shlex.quote(f"{remote_data_dir}/postgresql.auto.conf")
    safe_val = new_value.replace("'", "''")
    cmd = (
        f"sudo bash -c '"
        f"touch {q_auto} && "
        f"sed -i -E \"/^[[:space:]]*shared_preload_libraries[[:space:]]*=/d\" {q_auto} && "
        f"printf \"\\nshared_preload_libraries = \\x27{safe_val}\\x27\\n\" >> {q_auto} && "
        f"chown postgres:postgres {q_auto}'"
    )
    stdin, stdout, stderr = ssh.exec_command(cmd)
    exit_code = stdout.channel.recv_exit_status()
    if exit_code != 0:
        raise Exception(f"Falha ao atualizar shared_preload_libraries em postgresql.auto.conf: {stderr.read().decode(errors='ignore')}")


def _get_pg_library_package_candidates(lib_name, pg_major_ver):
    """
    Retorna listas de pacotes candidatos (rpm_candidates, deb_candidates) para instalar
    automaticamente uma biblioteca PostgreSQL ausente no servidor de destino.
    """
    norm = _normalize_preload_lib_name(lib_name).lower()
    ver = str(pg_major_ver or '').strip()
    if not norm or not ver or not ver.isdigit():
        return [], []

    norm_dash = norm.replace('_', '-')
    norm_no_pg = norm[3:] if norm.startswith('pg_') else norm
    norm_no_pg_dash = norm_no_pg.replace('_', '-')

    contrib_libs = {
        'pg_stat_statements', 'auto_explain', 'auth_delay', 'passwordcheck',
        'pg_prewarm', 'pg_trgm', 'pgcrypto', 'pg_buffercache', 'sepgsql',
    }
    if norm in contrib_libs:
        return [f"postgresql{ver}-contrib"], [f"postgresql-contrib-{ver}", f"postgresql-{ver}"]

    known_map = {
        'pg_cron': ([f"pg_cron_{ver}"], [f"postgresql-{ver}-cron"]),
        'pgaudit': ([f"pgaudit_{ver}"], [f"postgresql-{ver}-pgaudit"]),
        'pg_repack': ([f"pg_repack_{ver}"], [f"postgresql-{ver}-repack"]),
        'pg_partman': ([f"pg_partman_{ver}"], [f"postgresql-{ver}-partman"]),
        'pg_partman_bgw': ([f"pg_partman_{ver}"], [f"postgresql-{ver}-partman"]),
        'pg_hint_plan': ([f"pg_hint_plan_{ver}"], [f"postgresql-{ver}-pg-hint-plan"]),
        'pg_qualstats': ([f"pg_qualstats_{ver}"], [f"postgresql-{ver}-pg-qualstats"]),
        'pg_stat_kcache': ([f"pg_stat_kcache_{ver}"], [f"postgresql-{ver}-pg-stat-kcache"]),
        'pg_wait_sampling': ([f"pg_wait_sampling_{ver}"], [f"postgresql-{ver}-pg-wait-sampling"]),
        'timescaledb': ([f"timescaledb-2-postgresql-{ver}", f"timescaledb_{ver}"], [f"timescaledb-2-postgresql-{ver}"]),
        'wal2json': ([f"wal2json_{ver}"], [f"postgresql-{ver}-wal2json"]),
        'hypopg': ([f"hypopg_{ver}"], [f"postgresql-{ver}-hypopg"]),
        'pg_squeeze': ([f"pg_squeeze_{ver}"], [f"postgresql-{ver}-squeeze"]),
        'pg_failover_slots': ([f"pg_failover_slots_{ver}"], [f"postgresql-{ver}-pg-failover-slots"]),
        'pgnodemx': ([f"pgnodemx_{ver}"], [f"postgresql-{ver}-pgnodemx"]),
        'set_user': ([f"set_user_{ver}"], [f"postgresql-{ver}-set-user"]),
    }
    if norm in known_map:
        return known_map[norm]

    rpm_cands = [f"{norm}_{ver}", f"{norm_dash}_{ver}", f"postgresql{ver}-{norm_dash}"]
    deb_cands = [f"postgresql-{ver}-{norm_no_pg_dash}", f"postgresql-{ver}-{norm_dash}"]
    return rpm_cands, deb_cands


def _check_remote_pg_library_exists(ssh, pkglibdir, lib_name):
    """Verifica no servidor remoto se o arquivo .so da biblioteca existe no pkglibdir."""
    norm = _normalize_preload_lib_name(lib_name)
    if not norm:
        return False
    candidates = []
    if pkglibdir:
        candidates.extend([f"{pkglibdir}/{norm}.so", f"{pkglibdir}/{norm}"])
    if lib_name.startswith('/'):
        candidates.extend([lib_name, f"{lib_name}.so"])
    if not candidates:
        return False
    check_expr = " || ".join([f"[ -f {shlex.quote(c)} ]" for c in candidates])
    _, stdout_chk, _ = ssh.exec_command(f"sudo bash -c 'if {check_expr}; then echo OK; else echo MISSING; fi'")
    return stdout_chk.read().decode(errors='ignore').strip() == 'OK'


def _detect_remote_pg_version_and_pkglibdir(ssh, remote_data_dir):
    """Detecta a versão major do PostgreSQL e o pkglibdir no servidor remoto."""
    q_dir = shlex.quote(remote_data_dir)
    cmd = (
        f"sudo bash -c '"
        f"PG_VER=$(cat {q_dir}/PG_VERSION 2>/dev/null | tr -d \"[:space:]\"); "
        f"PKGLIB=\"\"; "
        f"if [ -n \"$PG_VER\" ] && [ -d \"/usr/pgsql-$PG_VER/lib\" ]; then PKGLIB=\"/usr/pgsql-$PG_VER/lib\"; "
        f"elif [ -n \"$PG_VER\" ] && [ -d \"/usr/lib/postgresql/$PG_VER/lib\" ]; then PKGLIB=\"/usr/lib/postgresql/$PG_VER/lib\"; "
        f"else "
        f"  for b in $(which pg_config 2>/dev/null) /usr/pgsql-*/bin/pg_config /usr/lib/postgresql/*/bin/pg_config; do "
        f"    if [ -x \"$b\" ]; then PKGLIB=$(\"$b\" --pkglibdir 2>/dev/null); break; fi; "
        f"  done; "
        f"fi; "
        f"echo \"${{PG_VER}}|${{PKGLIB}}\"'"
    )
    _, stdout, _ = ssh.exec_command(cmd)
    out = stdout.read().decode(errors='ignore').strip().splitlines()
    if not out or '|' not in out[0]:
        return "", ""
    pg_ver, pkglibdir = out[0].split('|', 1)
    return pg_ver.strip(), pkglibdir.strip()


def _try_install_remote_pg_library(ssh, remote_data_dir, lib_name, pg_major_ver=None, pkglibdir=None, log_callback=None):
    """
    Tenta instalar automaticamente o pacote da biblioteca PostgreSQL ausente no servidor
    remoto (suporta dnf/yum em RHEL/Rocky/CentOS e apt-get em Debian/Ubuntu).
    Retorna (installed_bool, installed_pkg_name).
    """
    def _log(msg):
        if log_callback:
            try:
                log_callback(msg)
            except Exception:
                pass

    if not pg_major_ver or not pkglibdir:
        det_ver, det_lib = _detect_remote_pg_version_and_pkglibdir(ssh, remote_data_dir)
        pg_major_ver = pg_major_ver or det_ver
        pkglibdir = pkglibdir or det_lib

    rpm_cands, deb_cands = _get_pg_library_package_candidates(lib_name, pg_major_ver)
    if not rpm_cands and not deb_cands:
        return False, None

    # Detecta gerenciador de pacotes remoto
    _, stdout_pm, _ = ssh.exec_command(
        "sudo bash -c 'if command -v dnf >/dev/null 2>&1; then echo dnf; "
        "elif command -v yum >/dev/null 2>&1; then echo yum; "
        "elif command -v apt-get >/dev/null 2>&1; then echo apt; else echo none; fi'"
    )
    pkg_mgr = stdout_pm.read().decode(errors='ignore').strip()

    if pkg_mgr in ('dnf', 'yum'):
        candidates = rpm_cands
    elif pkg_mgr == 'apt':
        candidates = deb_cands
    else:
        return False, None

    _log(f"🔧 Biblioteca '{lib_name}' ausente no destino (PG {pg_major_ver}). Tentando instalação automática via {pkg_mgr}: {', '.join(candidates)}...")

    if pkg_mgr == 'apt':
        try:
            _, stdout_upd, _ = ssh.exec_command("sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq")
            stdout_upd.channel.recv_exit_status()
        except Exception:
            pass

    for pkg in candidates:
        q_pkg = shlex.quote(pkg)
        if pkg_mgr in ('dnf', 'yum'):
            install_cmd = f"sudo {pkg_mgr} install -y {q_pkg}"
        else:
            install_cmd = f"sudo DEBIAN_FRONTEND=noninteractive apt-get install -y {q_pkg}"

        try:
            _, stdout_inst, stderr_inst = ssh.exec_command(install_cmd, timeout=180)
            rc = stdout_inst.channel.recv_exit_status()
            if rc == 0 and _check_remote_pg_library_exists(ssh, pkglibdir, lib_name):
                _log(f"✅ Biblioteca '{lib_name}' instalada automaticamente com sucesso via pacote '{pkg}' ({pkglibdir})!")
                return True, pkg
        except Exception as e_inst:
            _log(f"Aviso ao tentar instalar '{pkg}': {e_inst}")

    _log(f"⚠️ Não foi possível instalar automaticamente a biblioteca '{lib_name}' via {pkg_mgr}. Aplicando fallback seguro em shared_preload_libraries.")
    return False, None


def _ensure_remote_preload_library_included(ssh, remote_data_dir, lib_name):
    """Garante que lib_name esteja presente em shared_preload_libraries no postgresql.auto.conf."""
    effective_val = _read_remote_effective_preload_libraries(ssh, remote_data_dir)
    libs = _parse_preload_libraries_value(effective_val)
    target_norm = _normalize_preload_lib_name(lib_name).lower()
    if any(_normalize_preload_lib_name(l).lower() == target_norm for l in libs):
        return
    libs.append(_normalize_preload_lib_name(lib_name))
    _write_remote_preload_libraries_override(ssh, remote_data_dir, ", ".join(libs))


def _sanitize_remote_preload_libraries(ssh, remote_data_dir, log_callback=None):
    """
    Validação preventiva pré-boot: verifica se todas as bibliotecas listadas em
    shared_preload_libraries existem no pkglibdir do PostgreSQL de destino.
    1. Para cada biblioteca ausente, tenta instalar automaticamente o pacote compatível
       (dnf/yum/apt) e a mantém configurada em shared_preload_libraries.
    2. Apenas se a instalação automática falhar (ex: sem repositório/internet), remove
       a biblioteca ausente via postgresql.auto.conf para evitar FATAL no boot do PITR.
    """
    def _log(msg):
        if log_callback:
            try:
                log_callback(msg)
            except Exception:
                pass

    try:
        effective_val = _read_remote_effective_preload_libraries(ssh, remote_data_dir)
        libs = _parse_preload_libraries_value(effective_val)
        if not libs:
            return []

        pg_ver, pkglibdir = _detect_remote_pg_version_and_pkglibdir(ssh, remote_data_dir)
        if not pkglibdir:
            return []

        still_missing = []
        installed_libs = []
        for lib in libs:
            if _check_remote_pg_library_exists(ssh, pkglibdir, lib):
                continue
            ok_inst, pkg_used = _try_install_remote_pg_library(
                ssh, remote_data_dir, lib, pg_major_ver=pg_ver, pkglibdir=pkglibdir, log_callback=_log
            )
            if ok_inst:
                installed_libs.append(f"{lib} ({pkg_used})")
                _ensure_remote_preload_library_included(ssh, remote_data_dir, lib)
            else:
                still_missing.append(lib)

        if installed_libs:
            _log(f"✅ Biblioteca(s) instalada(s) e mantida(s) no postgresql.auto.conf: {', '.join(installed_libs)}.")

        if still_missing:
            # Re-lê valor efetivo para preservar eventuais bibliotecas recém-instaladas
            current_val = _read_remote_effective_preload_libraries(ssh, remote_data_dir)
            kept, removed, new_val = _filter_preload_libraries(current_val, still_missing)
            _write_remote_preload_libraries_override(ssh, remote_data_dir, new_val)
            kept_str = ', '.join(kept) if kept else 'nenhuma'
            _log(
                f"⚠️ Sanitização preventiva (shared_preload_libraries): Biblioteca(s) indisponível(is) no destino "
                f"({pkglibdir}) removida(s) antes do boot: {', '.join(removed)} | Preservadas: {kept_str}."
            )
            return removed
        else:
            _log(f"Validação pré-boot: todas as bibliotecas de shared_preload_libraries estão prontas no destino ({', '.join(libs)}).")
            return []
    except Exception as e_san:
        _log(f"Aviso na sanitização preventiva de shared_preload_libraries (prosseguindo): {e_san}")
        return []


def _remove_missing_preload_library_remote(ssh, remote_data_dir, missing_lib, log_callback=None):
    """
    Auto-recuperação reativa: primeiro tenta instalar automaticamente a biblioteca ausente
    e garantir sua inclusão em shared_preload_libraries; se não for possível instalar,
    remove-a via postgresql.auto.conf e reinicia o PostgreSQL para retomar o PITR.
    """
    installed, pkg_used = _try_install_remote_pg_library(
        ssh, remote_data_dir, missing_lib, log_callback=log_callback
    )
    if installed:
        _ensure_remote_preload_library_included(ssh, remote_data_dir, missing_lib)
        if log_callback:
            log_callback(
                f"Auto-recuperação: Biblioteca '{missing_lib}' instalada ({pkg_used}) e mantida em "
                f"shared_preload_libraries. Reiniciando PostgreSQL para retomar PITR..."
            )
    else:
        effective_val = _read_remote_effective_preload_libraries(ssh, remote_data_dir)
        kept, removed, new_val = _filter_preload_libraries(effective_val, [missing_lib])
        _write_remote_preload_libraries_override(ssh, remote_data_dir, new_val)
        if log_callback:
            kept_str = ', '.join(kept) if kept else 'nenhuma'
            log_callback(
                f"Auto-recuperação (fallback): Biblioteca '{missing_lib}' removida de shared_preload_libraries "
                f"(preservadas: {kept_str}). Reiniciando PostgreSQL para retomar PITR..."
            )

    restart_cmd = (
        "PG_SERVICE=$(sudo systemctl list-units --type=service --all | grep -Eo 'postgresql(-[0-9]+)?\\.service' | head -n 1); "
        "if [ -n \"$PG_SERVICE\" ]; then sudo systemctl reset-failed $PG_SERVICE && sudo systemctl restart --no-block $PG_SERVICE; "
        "else sudo service postgresql restart; fi"
    )
    _, stdout, stderr = ssh.exec_command(restart_cmd)
    if stdout.channel.recv_exit_status() != 0:
        raise Exception(f"Falha ao reiniciar PostgreSQL após tratar biblioteca '{missing_lib}': {stderr.read().decode(errors='ignore')}")


def get_physical_backup_chain(target_backup, log_callback=None):
    """
    Retorna a cadeia de backups físicos na ordem correta (do Full mais antigo ao target_backup).
    Prioriza o vínculo explícito por parent_backup_id se disponível.
    Garante que APENAS backups físicos (pg_basebackup / FULL_CLUSTER) sejam incluídos na cadeia,
    nunca selecionando dumps lógicos (ex: pg_dump do banco 'postgres' ou dumps 'ALL' lógicos).
    Se o backup for diferencial ou incremental, OBRIGATORIAMENTE exige um FULL base (no banco ou no disco),
    nunca restaurando um incremental isolado para evitar o erro 'FATAL: this is an incremental backup'.
    """
    def _log(msg):
        if log_callback:
            try: log_callback(msg)
            except Exception: pass
        try: current_app.logger.info(msg)
        except Exception: pass

    if target_backup.backup_type == 'full':
        return [target_backup]

    chain = [target_backup]
    current = target_backup
    visited_ids = {target_backup.id}

    is_cluster_backup = bool(target_backup.filename and 'FULL_CLUSTER' in target_backup.filename)
    server_prefix = target_backup.filename.split('_FULL_CLUSTER_')[0] if (target_backup.filename and '_FULL_CLUSTER_' in target_backup.filename) else ''

    def _is_valid_physical(b):
        if not b:
            return False
        # Se o backup alvo for do cluster físico (FULL_CLUSTER), o pai OBRIGATORIAMENTE deve ser FULL_CLUSTER
        if is_cluster_backup:
            return bool(b.filename and 'FULL_CLUSTER' in b.filename)
        # Se tem o marcador FULL_CLUSTER no nome do arquivo, é backup físico do cluster
        if b.filename and 'FULL_CLUSTER' in b.filename:
            return True
        # Se o modo for physical
        if b.mode == 'physical':
            # Rejeita dumps lógicos que possam ter nome típico de banco individual
            if b.database_name not in ['ALL', 'FULL_CLUSTER', 'cluster', '', None]:
                return False
            if b.filename and ('_postgres_' in b.filename or ('_ALL_' in b.filename and 'FULL_CLUSTER' not in b.filename)):
                return False
            return True
        return False

    def _is_zip_full_backup(zip_filepath, cand=None):
        if cand and getattr(cand, 'backup_type', None):
            b_type = str(cand.backup_type).lower()
            if b_type == 'full':
                return True
            if b_type in ['diff', 'incr']:
                return False

        if os.path.exists(zip_filepath) and zipfile.is_zipfile(zip_filepath):
            try:
                with zipfile.ZipFile(zip_filepath, 'r') as zf:
                    for name in zf.namelist():
                        if name.endswith('backup_manifest'):
                            try:
                                manifest_txt = zf.read(name).decode('utf-8', errors='ignore')
                                if '"incremental": true' in manifest_txt.lower() or '"incremental":true' in manifest_txt.lower():
                                    return False
                            except Exception: pass
                        if name.endswith('backup_label'):
                            try:
                                label_txt = zf.read(name).decode('utf-8', errors='ignore')
                                if 'INCREMENTAL FROM LSN' in label_txt:
                                    return False
                            except Exception: pass
                return True
            except Exception: pass
        return False

    visited_filenames = {target_backup.filename} if target_backup.filename else set()

    while current.backup_type != 'full':
        parent = None
        # 1. Tentativa via parent_backup_id explícito
        if getattr(current, 'parent_backup_id', None):
            cand = Backup.query.get(current.parent_backup_id)
            if cand and _is_valid_physical(cand) and str(cand.status).lower() in ['success', 'completed']:
                # Se o atual é um diff, o pai OBRIGATORIAMENTE precisa ser um Full
                if current.backup_type == 'diff' and str(cand.backup_type).lower() != 'full':
                    _log(f"[CHAIN] parent_backup_id ({cand.id}) apontou para backup não-full ({cand.backup_type}). Buscando FULL base...")
                else:
                    parent = cand
                    _log(f"[CHAIN] Pai localizado via parent_backup_id ({cand.id}): {cand.filename}")

        # 2. Busca no banco de dados pelo último FULL físico anterior
        if not parent:
            _log(f"[CHAIN] Buscando backup FULL base no banco de dados para {current.filename}...")
            base_query = Backup.query.filter(
                db.func.lower(Backup.status).in_(['success', 'completed']),
                Backup.created_at < current.created_at
            )
            
            if server_prefix:
                base_query = base_query.filter(
                    db.or_(
                        Backup.server_id == target_backup.server_id,
                        Backup.filename.ilike(f"{server_prefix}%")
                    )
                )
            else:
                base_query = base_query.filter(Backup.server_id == target_backup.server_id)

            if is_cluster_backup:
                base_query = base_query.filter(Backup.filename.ilike('%FULL_CLUSTER%'))
            else:
                base_query = base_query.filter(
                    db.or_(
                        Backup.mode == 'physical',
                        Backup.filename.ilike('%FULL_CLUSTER%')
                    ),
                    db.not_(Backup.filename.ilike('%_postgres_%'))
                )

            # Para DIFF, busca ESTRITAMENTE o último FULL físico
            if current.backup_type == 'diff':
                parent = base_query.filter(
                    db.or_(
                        db.func.lower(Backup.backup_type) == 'full',
                        db.and_(Backup.mode == 'physical', db.not_(Backup.backup_type.in_(['diff', 'incr'])))
                    )
                ).order_by(Backup.created_at.desc()).first()
            else: # incr
                parent = base_query.filter(
                    db.func.lower(Backup.backup_type).in_(['full', 'diff', 'incr'])
                ).order_by(Backup.created_at.desc()).first()

            if parent:
                _log(f"[CHAIN] Backup pai encontrado no banco: {parent.filename} (Tipo: {parent.backup_type}, ID: {parent.id}, Data: {parent.created_at})")

        # 3. Fallback no disco caso o banco não tenha o registro do FULL
        if not parent and is_cluster_backup:
            _log(f"[CHAIN] FULL base não localizado via consulta padrão. Varrendo diretórios locais de backup no disco para {server_prefix}...")
            try:
                base_backup_dir = get_config('local_backup_path', '/app/backups')
                found_disk_files = []
                for root, dirs, files in os.walk(base_backup_dir):
                    if 'migration_temp' in root or 'temp_restores' in root or 'extract_' in root:
                        continue
                    for f in files:
                        if f.endswith('.zip') and 'FULL_CLUSTER' in f:
                            if not server_prefix or f.startswith(server_prefix):
                                if f not in visited_filenames:
                                    f_path = os.path.join(root, f)
                                    mtime = os.path.getmtime(f_path)
                                    found_disk_files.append((f_path, f, mtime))

                # Ordena arquivos pelo mais recente
                found_disk_files.sort(key=lambda x: x[2], reverse=True)
                for f_path, f_name, f_mtime in found_disk_files:
                    disk_cand = Backup.query.filter(Backup.filename.ilike(f"%{f_name}%")).first()

                    # Se estamos procurando o pai de um DIFF, DEVE ser um FULL comprovado
                    if current.backup_type == 'diff':
                        is_full = _is_zip_full_backup(f_path, disk_cand)
                        if not is_full:
                            # Ignora backups diferenciais/incrementais intermediários
                            continue

                    if disk_cand and _is_valid_physical(disk_cand):
                        parent = disk_cand
                        _log(f"[CHAIN] FULL pai localizado no disco com registro no banco: {parent.filename} (Tipo: {parent.backup_type})")
                        break
                    elif not disk_cand:
                        parent = Backup(
                            server_id=target_backup.server_id,
                            database_name=target_backup.database_name,
                            filename=f_name,
                            destination_path=os.path.dirname(f_path),
                            backup_type='full',
                            mode='physical',
                            status='Success',
                            created_at=datetime.datetime.fromtimestamp(f_mtime)
                        )
                        _log(f"[CHAIN] FULL pai localizado no disco (sem registro prévio no banco): {f_name} em {f_path}")
                        break
            except Exception as disk_err:
                _log(f"[CHAIN] Aviso durante busca no disco: {disk_err}")

        # 4. Verificação de segurança: SE É DIFERENCIAL/INCREMENTAL, NÃO PODE RESTAURAR INDEPENDENTE!
        if not parent:
            raise Exception(
                f"[ERRO CRÍTICO DE RESTORE FÍSICO] O backup '{current.filename}' é do tipo '{current.backup_type}' e "
                f"NÃO contém um cluster completo. O PostgreSQL 18 exige obrigatoriamente a combinação com o backup FULL base "
                f"via pg_combinebackup. Nenhum backup FULL de cluster anterior foi localizado para o servidor {server_prefix or target_backup.server_id}."
            )

        if parent.id and parent.id in visited_ids:
            break
        if parent.id:
            visited_ids.add(parent.id)
        if parent.filename:
            visited_filenames.add(parent.filename)

        chain.insert(0, parent)
        current = parent

    return chain

def _extract_tar_stream_to_dir(stream, basename, target_dir):
    """
    Extrai um tar (opcionalmente .zst/.gz/.bz2) lido de um stream para target_dir.
    O stream é consumido uma única vez: em caso de falha a causa real é reportada
    (não há nova tentativa sobre um stream já esgotado).
    """
    os.makedirs(target_dir, exist_ok=True)
    if basename.endswith(('.zst', '.zstd')):
        if shutil.which('zstd') and shutil.which('tar'):
            import tempfile
            # stderr vai para arquivo temporário: evita deadlock caso o tar emita
            # muitos avisos (pipe de stderr cheio enquanto ainda escrevemos no stdin).
            with tempfile.TemporaryFile() as err_file:
                proc = subprocess.Popen(
                    ['tar', '--zstd', '-xf', '-', '-C', target_dir],
                    stdin=subprocess.PIPE, stderr=err_file
                )
                feed_err = None
                try:
                    shutil.copyfileobj(stream, proc.stdin, 16 * 1024 * 1024)
                except BaseException as e_feed:
                    # Ex.: BadZipFile 'Bad CRC-32' (ZIP corrompido), BrokenPipe (tar morreu),
                    # SoftTimeLimitExceeded/KeyboardInterrupt (task abortada).
                    feed_err = e_feed
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                if feed_err is not None and not isinstance(feed_err, BrokenPipeError):
                    # Garante que o tar não fique órfão segurando arquivos abertos
                    # (isso causava 'Directory not empty' na limpeza em volumes NFS/CIFS).
                    try:
                        proc.kill()
                    except Exception:
                        pass
                proc.wait()
                err_file.seek(0)
                tar_stderr = err_file.read().decode('utf-8', errors='replace').strip()

            if feed_err is not None and not isinstance(feed_err, Exception):
                raise feed_err  # interrupções (ex.: KeyboardInterrupt) seguem sem conversão
            if feed_err is None and proc.returncode == 0:
                return

            # O stream já foi consumido (não é possível re-tentar com zstandard sobre ele,
            # o que antes gerava o erro enganoso 'empty file'). Reporta a causa real.
            details = []
            if feed_err is not None:
                details.append(f"erro na leitura/envio do stream: {type(feed_err).__name__}: {feed_err}")
            if proc.returncode not in (0, None) and not (feed_err is not None and proc.returncode < 0):
                details.append(f"tar retornou código {proc.returncode}")
            if tar_stderr:
                details.append(f"stderr do tar: {tar_stderr[-2000:]}")
            if isinstance(feed_err, zipfile.BadZipFile):
                details.append("o arquivo ZIP de origem parece estar corrompido (falha de CRC/estrutura); valide com 'unzip -t'")
            raise Exception(f"Falha ao descompactar tar zstd ({basename}) via tar CLI: " + " | ".join(details or ["motivo desconhecido"]))
        try:
            import zstandard as zstd
            dctx = zstd.ZstdDecompressor()
            with dctx.stream_reader(stream) as reader:
                with tarfile.open(fileobj=reader, mode='r|*') as tar:
                    tar.extractall(path=target_dir)
            return
        except Exception as ez:
            raise Exception(f"Falha ao descompactar tar zstd ({basename}): {type(ez).__name__}: {ez}")

    mode = 'r|gz' if basename.endswith(('.gz', '.tgz')) else ('r|bz2' if basename.endswith('.bz2') else 'r|*')
    with tarfile.open(fileobj=stream, mode=mode) as tar:
        tar.extractall(path=target_dir)

def _manifest_total_size(pgdata_dir):
    """Soma os tamanhos listados no backup_manifest (rápido; evita varrer TBs com os.walk)."""
    import json
    try:
        with open(os.path.join(pgdata_dir, "backup_manifest"), 'r', encoding='utf-8', errors='ignore') as f:
            data = json.load(f)
        total = sum(int(x.get("Size", 0) or 0) for x in data.get("Files", []))
        return total or None
    except Exception:
        return None

def _fmt_bytes(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f"{n:.1f} {unit}"
        n /= 1024.0

class StreamTransferError(Exception):
    def __init__(self, message, bytes_sent=0):
        super().__init__(message)
        self.bytes_sent = bytes_sent

def _stream_directory_to_remote(src_dir, tar_excludes, remote_extract_cmd, log, ssh=None,
                                native_cmd=None, native_env=None, use_zstd=False, total_bytes=None,
                                pct_range=(30, 45), log_interval=60, stall_timeout=1800):
    """
    Empacota src_dir com tar e envia ao destino, onde remote_extract_cmd extrai o stream.
    - native_cmd: argv do OpenSSH até 'user@host' (o comando remoto é anexado). Se None, usa o paramiko (ssh).
    - use_zstd: comprime localmente (zstd -T0 -1); remote_extract_cmd deve descomprimir.
    Loga progresso/ETA, aborta se a transferência ficar parada por stall_timeout segundos e valida o
    código de saída de todas as pontas (tar local, zstd, extração remota).
    """
    import tempfile
    import threading

    tar_err_f = tempfile.TemporaryFile()
    sink_err_f = tempfile.TemporaryFile()
    tar_proc = z_proc = sink_proc = chan = None
    drain_thread = pump_thread = None
    threads = []
    pump_errors = []
    remote_output = bytearray()
    state = {'sent': 0, 'last_progress': time.time(), 'stalled': False, 'done': False}
    t0 = time.time()

    def _kill_all():
        for p in (tar_proc, z_proc, sink_proc):
            if p is not None and p.poll() is None:
                try: p.kill()
                except Exception: pass
        if chan is not None:
            try: chan.close()
            except Exception: pass

    def _watchdog():
        while not state['done']:
            time.sleep(15)
            if state['done']:
                return
            if time.time() - state['last_progress'] > stall_timeout:
                state['stalled'] = True
                _kill_all()
                return

    try:
        tar_proc = subprocess.Popen(['tar', '-cf', '-', '-C', src_dir] + list(tar_excludes) + ['.'],
                                    stdout=subprocess.PIPE, stderr=tar_err_f)
        zstd_cmd = ['zstd', '-T0', '-1', '-q', '-c']
        if native_cmd:
            sink_proc = subprocess.Popen(native_cmd + [remote_extract_cmd], stdin=subprocess.PIPE,
                                         stdout=sink_err_f, stderr=sink_err_f, env=native_env)
            if use_zstd:
                z_proc = subprocess.Popen(zstd_cmd, stdin=subprocess.PIPE, stdout=sink_proc.stdin, stderr=subprocess.DEVNULL)
                sink_proc.stdin.close()  # o zstd herdou o pipe do ssh; fecha a cópia do processo pai
                writer = z_proc.stdin.write
            else:
                writer = sink_proc.stdin.write
        else:
            chan = ssh.get_transport().open_session()
            # stdout+stderr remotos combinados e drenados em thread: sem isso, muitos avisos do tar remoto
            # enchem a janela do canal SSH e a extração remota trava (deadlock silencioso).
            chan.set_combine_stderr(True)
            chan.exec_command(remote_extract_cmd)

            def _drain():
                try:
                    while True:
                        data = chan.recv(65536)
                        if not data:
                            break
                        remote_output.extend(data)
                        if len(remote_output) > 65536:
                            del remote_output[:-65536]
                except Exception:
                    pass
            drain_thread = threading.Thread(target=_drain, daemon=True)
            threads.append(drain_thread)

            if use_zstd:
                z_proc = subprocess.Popen(zstd_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

                def _pump():
                    try:
                        reader = getattr(z_proc.stdout, 'read1', z_proc.stdout.read)
                        while True:
                            c = reader(4 * 1024 * 1024)
                            if not c:
                                break
                            chan.sendall(c)
                    except Exception as pe:
                        pump_errors.append(pe)
                    finally:
                        try: z_proc.stdout.close()
                        except Exception: pass
                pump_thread = threading.Thread(target=_pump, daemon=True)
                threads.append(pump_thread)
                writer = z_proc.stdin.write
            else:
                writer = chan.sendall

        threads.append(threading.Thread(target=_watchdog, daemon=True))
        for th in threads:
            th.start()

        last_log = t0
        while True:
            chunk = tar_proc.stdout.read(8 * 1024 * 1024)
            if not chunk:
                break
            writer(chunk)
            state['sent'] += len(chunk)
            state['last_progress'] = time.time()
            now = state['last_progress']
            if now - last_log >= log_interval:
                last_log = now
                rate = state['sent'] / max(now - t0, 1)
                msg = f"Transferência em andamento: {_fmt_bytes(state['sent'])}"
                pct = None
                if total_bytes:
                    frac = min(state['sent'] / total_bytes, 1.0)
                    eta = max(total_bytes - state['sent'], 0) / rate if rate > 0 else 0
                    msg += f" de ~{_fmt_bytes(total_bytes)} ({frac * 100:.1f}%) | ETA ~{int(eta // 3600)}h{int((eta % 3600) // 60):02d}m"
                    pct = int(pct_range[0] + (pct_range[1] - pct_range[0]) * frac)
                msg += f" | {_fmt_bytes(rate)}/s"
                log(msg, pct=pct)

        # Fim do stream: fecha a escrita em cascata e aguarda cada etapa
        if z_proc is not None:
            z_proc.stdin.close()
        elif sink_proc is not None:
            sink_proc.stdin.close()
        tar_proc.wait()
        if z_proc is not None:
            z_proc.wait()
        if chan is not None:
            if pump_thread is not None:
                pump_thread.join()  # termina ao esgotar o stdout do zstd
            try: chan.shutdown_write()
            except Exception: pass
            # Poll em vez de recv_exit_status() puro: permite ao watchdog abortar se o remoto travar
            while not chan.exit_status_ready() and not state['stalled'] and not chan.closed:
                time.sleep(1)
            remote_status = chan.recv_exit_status() if chan.exit_status_ready() else -1
            drain_thread.join(timeout=30)
        else:
            remote_status = sink_proc.wait()
    except BaseException as e:
        state['done'] = True
        _kill_all()
        if not isinstance(e, Exception):
            raise
        if state['stalled']:
            raise StreamTransferError(f"Transferência parada há mais de {stall_timeout // 60} min (enviados {_fmt_bytes(state['sent'])}). Conexão ou extração remota travada.", state['sent'])
        sink_err_f.seek(0)
        native_out = sink_err_f.read().decode('utf-8', errors='replace').strip()
        remote_txt = (bytes(remote_output).decode('utf-8', errors='replace').strip() or native_out)[-2000:]
        raise StreamTransferError(f"Falha no envio após {_fmt_bytes(state['sent'])}: {type(e).__name__}: {e}" + (f" | saída remota: {remote_txt}" if remote_txt else ""), state['sent'])
    finally:
        state['done'] = True

    tar_err_f.seek(0)
    local_tar_err = tar_err_f.read().decode('utf-8', errors='replace').strip()
    sink_err_f.seek(0)
    native_out = sink_err_f.read().decode('utf-8', errors='replace').strip()
    remote_txt = (bytes(remote_output).decode('utf-8', errors='replace').strip() or native_out)[-2000:]
    tar_err_f.close(); sink_err_f.close()

    errors = []
    if state['stalled']:
        errors.append(f"transferência parada há mais de {stall_timeout // 60} min")
    if tar_proc.returncode != 0:
        errors.append(f"tar local retornou {tar_proc.returncode}: {local_tar_err[-1000:]}")
    if z_proc is not None and z_proc.returncode != 0:
        errors.append(f"zstd local retornou {z_proc.returncode}")
    real_pump = [e for e in pump_errors if not isinstance(e, BrokenPipeError)]
    if real_pump:
        errors.append(f"envio SSH falhou: {type(real_pump[0]).__name__}: {real_pump[0]}")
    if remote_status != 0:
        errors.append(f"extração remota retornou {remote_status}: {remote_txt}")
    if errors:
        raise StreamTransferError("Falha na transferência do cluster: " + " | ".join(errors), state['sent'])

    elapsed = max(time.time() - t0, 1)
    log(f"Transferência concluída: {_fmt_bytes(state['sent'])} em {int(elapsed // 3600)}h{int((elapsed % 3600) // 60):02d}m ({_fmt_bytes(state['sent'] / elapsed)}/s).", pct=pct_range[1])
    return state['sent']

PHYSICAL_CACHE_MARKER = ".sysbkp_cache_complete.json"
PHYSICAL_CACHE_INUSE_PREFIX = ".sysbkp_in_use_"

def _physical_cache_root():
    return os.path.join(get_config('local_backup_path', '/app/backups'), 'migration_temp', 'physical_cache')

def _physical_cache_dir(backup_obj):
    return os.path.join(_physical_cache_root(), f"full_{backup_obj.id}")

def _physical_cache_enabled():
    return str(get_config('physical_full_cache_enabled', 'true')).strip().lower() in ('1', 'true', 'yes', 'sim', 'on')

def _physical_cache_valid(cache_dir, backup_obj):
    """Cache só é válido se a extração terminou (marcador gravado no final) e corresponde ao mesmo backup."""
    import json
    try:
        with open(os.path.join(cache_dir, PHYSICAL_CACHE_MARKER), 'r', encoding='utf-8') as f:
            m = json.load(f)
        return (m.get('backup_id') == backup_obj.id and m.get('filename') == backup_obj.filename
                and os.path.exists(os.path.join(cache_dir, 'PG_VERSION')))
    except Exception:
        return False

def _physical_cache_in_use(cache_dir, max_age=48 * 3600):
    try:
        now = time.time()
        for name in os.listdir(cache_dir):
            if name.startswith(PHYSICAL_CACHE_INUSE_PREFIX):
                if now - os.path.getmtime(os.path.join(cache_dir, name)) < max_age:
                    return True
    except Exception:
        pass
    return False

def _physical_cache_evict(keep_backup, log):
    """
    Remove caches superados por um FULL mais novo do mesmo servidor, extrações parciais abandonadas
    e caches de backups que não existem mais. Nunca remove um cache marcado como em uso.
    """
    import json
    root = _physical_cache_root()
    if not os.path.isdir(root):
        return
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if not os.path.isdir(path) or not name.startswith('full_') or path == _physical_cache_dir(keep_backup):
            continue
        try:
            if '.partial_' in name:
                if time.time() - os.path.getmtime(path) > 24 * 3600:
                    shutil.rmtree(path, ignore_errors=True)
                continue
            if _physical_cache_in_use(path):
                continue
            marker = {}
            try:
                with open(os.path.join(path, PHYSICAL_CACHE_MARKER), 'r', encoding='utf-8') as f:
                    marker = json.load(f)
            except Exception:
                pass
            other = Backup.query.get(marker.get('backup_id')) if marker.get('backup_id') else None
            # Só remove FULL mais ANTIGO do mesmo servidor (restaurar uma cadeia antiga não apaga o cache atual)
            superseded = (other is not None and marker.get('server_id') == keep_backup.server_id
                          and other.created_at and keep_backup.created_at and other.created_at < keep_backup.created_at)
            if superseded or other is None:
                log(f"Cache de FULL removido ({name}): {'substituído por FULL mais recente' if superseded else 'backup não existe mais'}.")
                shutil.rmtree(path, ignore_errors=True)
        except Exception as ev_err:
            log(f"Aviso ao limpar cache de FULL {name}: {ev_err}")

def _get_or_build_full_cache(backup_obj, log, app, task_id):
    """
    Retorna (cache_dir, manifest_path, hit). Na primeira vez extrai o FULL para uma pasta parcial e só a
    publica (rename atômico + marcador) quando a extração termina sem erro. Restores seguintes da mesma
    cadeia reaproveitam a extração e pulam a etapa mais lenta.
    """
    import json
    cache_dir = _physical_cache_dir(backup_obj)
    if _physical_cache_valid(cache_dir, backup_obj):
        mf = os.path.join(cache_dir, 'backup_manifest')
        return cache_dir, (mf if os.path.exists(mf) else None), True

    os.makedirs(_physical_cache_root(), exist_ok=True)
    if os.path.exists(cache_dir):
        # Sobra inválida/incompleta de outra versão: descarta
        shutil.rmtree(cache_dir, ignore_errors=True)

    partial_dir = f"{cache_dir}.partial_{task_id}"
    if os.path.exists(partial_dir):
        shutil.rmtree(partial_dir, ignore_errors=True)
    try:
        m_saved, _ = extract_physical_backup_to_combine_input(backup_obj, partial_dir, log, app, task_id)
        # O pg_wal.tar do FULL não é usado numa cadeia (vale o WAL do último backup): descarta o spool
        shutil.rmtree(os.path.join(_physical_cache_root(), f"wal_spool_{task_id}"), ignore_errors=True)
        with open(os.path.join(partial_dir, PHYSICAL_CACHE_MARKER), 'w', encoding='utf-8') as f:
            json.dump({'backup_id': backup_obj.id, 'filename': backup_obj.filename,
                       'server_id': backup_obj.server_id, 'created_at': time.strftime('%Y-%m-%d %H:%M:%S')}, f)
        try:
            os.rename(partial_dir, cache_dir)
        except OSError:
            # Outro restore concorrente publicou o mesmo cache primeiro: usa o dele
            if _physical_cache_valid(cache_dir, backup_obj):
                shutil.rmtree(partial_dir, ignore_errors=True)
            else:
                raise
    except BaseException:
        shutil.rmtree(partial_dir, ignore_errors=True)
        raise
    mf = os.path.join(cache_dir, 'backup_manifest')
    return cache_dir, (mf if os.path.exists(mf) else None), False

def extract_physical_backup_to_combine_input(backup_obj, extract_path, log_and_flush, app, task_id):
    """
    Extrai um backup físico (ZIP, TAR ou diretório) diretamente para a pasta combine_input.
    Otimizado para extração via STREAM direto do ZIP para economizar I/O e evitar cópias duplas em disco.
    """
    from app.utils import decrypt_file
    from app.cloud_service import download_backup_from_cloud
    from app.config_utils import get_config
    import zipfile
    import tarfile

    base_backup_dir = get_config('local_backup_path', '/app/backups')
    backup_filename = backup_obj.filename
    backup_filepath = os.path.join(base_backup_dir, backup_obj.destination_path or '', backup_filename)

    if not os.path.isdir(backup_filepath) and not os.path.exists(backup_filepath):
        if backup_obj.cloud_storage:
            log_and_flush(f"Backup '{backup_filename}' não encontrado localmente. Baixando da nuvem...")
            download_dir = os.path.dirname(backup_filepath)
            os.makedirs(download_dir, exist_ok=True)
            downloaded_path = download_backup_from_cloud(backup_obj, download_dir)
            if os.path.exists(downloaded_path) and downloaded_path != backup_filepath:
                shutil.move(downloaded_path, backup_filepath)
        else:
            fallback_path = os.path.join(base_backup_dir, backup_filename)
            if os.path.exists(fallback_path):
                backup_filepath = fallback_path
            else:
                raise Exception(f"Arquivo de backup '{backup_filename}' não encontrado localmente e sem nuvem cadastrada.")

    if backup_filepath.endswith('.enc'):
        log_and_flush(f"Descriptografando backup '{backup_filename}'...")
        decrypted_path = backup_filepath[:-4]
        enc_key = os.environ.get('BACKUP_ENCRYPTION_KEY', app.config['ENCRYPTION_KEY'])
        decrypt_file(backup_filepath, decrypted_path, enc_key)
        backup_filepath = decrypted_path

    os.makedirs(extract_path, exist_ok=True)
    target_manifest_saved = None
    target_wal_tar_saved = None

    _extract_tar_stream = _extract_tar_stream_to_dir

    if backup_filepath.endswith('.zip'):
        log_and_flush(f"Otimização de Stream On-The-Fly ATIVADA: Extraindo '{backup_filename}' sem descompactação intermediária no disco...")
        with zipfile.ZipFile(backup_filepath, 'r') as z:
            namelist = z.namelist()
            
            base_tar_candidates = ['base.tar.zst', 'base.tar.zstd', 'base.tar.gz', 'base.tgz', 'base.tar', 'base.tar.bz2']
            base_tar_member = next((m for m in namelist if os.path.basename(m).lower() in base_tar_candidates), None)
            
            if not base_tar_member:
                # Tenta busca flexível por qualquer arquivo contendo 'base' e '.tar'
                base_tar_member = next((m for m in namelist if 'base' in os.path.basename(m).lower() and '.tar' in os.path.basename(m).lower()), None)

            if base_tar_member:
                log_and_flush(f"Extraindo {os.path.basename(base_tar_member)} do backup {backup_filename}...")
                with z.open(base_tar_member) as base_stream:
                    _extract_tar_stream(base_stream, os.path.basename(base_tar_member), extract_path)
            elif any(os.path.basename(m) == 'PG_VERSION' for m in namelist):
                # O próprio ZIP é uma extração direta do diretório PGDATA
                log_and_flush(f"ZIP {backup_filename} contém estrutura de PGDATA diretamente. Extraindo...")
                z.extractall(path=extract_path)
            else:
                raise Exception(f"base.tar não encontrado dentro do arquivo ZIP {backup_filename} (Conteúdo: {namelist[:10]})")

            manifest_member = next((m for m in namelist if os.path.basename(m) == 'backup_manifest'), None)
            if manifest_member:
                manifest_target = os.path.join(extract_path, "backup_manifest")
                with z.open(manifest_member) as m_in, open(manifest_target, 'wb') as m_out:
                    shutil.copyfileobj(m_in, m_out)
                target_manifest_saved = manifest_target

            ts_members = [m for m in namelist if re.match(r'^\d+\.tar(\.gz|\.zst|\.zstd|\.bz2)?$', os.path.basename(m))]
            for ts_member in ts_members:
                ts_filename = os.path.basename(ts_member)
                oid = ts_filename.split('.')[0]
                tblspc_dir = os.path.join(extract_path, "pg_tblspc", oid)
                if os.path.islink(tblspc_dir) or os.path.exists(tblspc_dir):
                    shutil.rmtree(tblspc_dir, ignore_errors=True)
                os.makedirs(tblspc_dir, exist_ok=True)
                
                log_and_flush(f"Extraindo tablespace {oid} para pasta local (pg_tblspc/{oid})...")
                with z.open(ts_member) as ts_stream:
                    _extract_tar_stream(ts_stream, ts_filename, tblspc_dir)

            wal_candidates = ['pg_wal.tar.zst', 'pg_wal.tar.zstd', 'pg_wal.tar.gz', 'pg_wal.tgz', 'pg_wal.tar']
            wal_member = next((m for m in namelist if os.path.basename(m).lower() in wal_candidates), None)
            if wal_member:
                wal_dir_isolated = os.path.join(os.path.dirname(extract_path), f"wal_spool_{task_id}")
                os.makedirs(wal_dir_isolated, exist_ok=True)
                wal_target = os.path.join(wal_dir_isolated, os.path.basename(wal_member))
                with z.open(wal_member) as w_in, open(wal_target, 'wb') as w_out:
                    shutil.copyfileobj(w_in, w_out)
                target_wal_tar_saved = wal_target

    else:
        b_dir = prepare_backup_directory(backup_obj, log_and_flush, app, task_id)
        base_tar = None
        for cand in ["base.tar.zst", "base.tar.zstd", "base.tar.gz", "base.tgz", "base.tar"]:
            p = os.path.join(b_dir, cand)
            if os.path.exists(p):
                base_tar = p
                break
        
        if not base_tar:
            if os.path.exists(os.path.join(b_dir, "PG_VERSION")):
                log_and_flush(f"Diretório {b_dir} contém PGDATA diretamente. Copiando para extração...")
                for itm in os.listdir(b_dir):
                    s_itm = os.path.join(b_dir, itm)
                    d_itm = os.path.join(extract_path, itm)
                    if os.path.isdir(s_itm):
                        shutil.copytree(s_itm, d_itm, dirs_exist_ok=True)
                    else:
                        shutil.copy2(s_itm, d_itm)
            else:
                raise Exception(f"base.tar não encontrado no backup {backup_filename} (caminho: {b_dir})")
        else:
            log_and_flush(f"Extraindo {os.path.basename(base_tar)} do backup {backup_filename}...")
            with open(base_tar, 'rb') as b_stream:
                _extract_tar_stream(b_stream, os.path.basename(base_tar), extract_path)

        manifest_in_b_dir = os.path.join(b_dir, "backup_manifest")
        if os.path.exists(manifest_in_b_dir):
            try: shutil.copy2(manifest_in_b_dir, extract_path)
            except: pass
            target_manifest_saved = os.path.join(extract_path, "backup_manifest")

        target_wal_tar = None
        for cand_wal in ["pg_wal.tar.zst", "pg_wal.tar.zstd", "pg_wal.tar.gz", "pg_wal.tgz", "pg_wal.tar"]:
            p_wal = os.path.join(b_dir, cand_wal)
            if os.path.exists(p_wal):
                target_wal_tar = p_wal
                break
        if target_wal_tar:
            target_wal_tar_saved = target_wal_tar

        ts_files = [f for f in os.listdir(b_dir) if re.match(r'^\d+\.tar(\.gz|\.zst|\.zstd)?$', f)]
        for ts_file in ts_files:
            oid = ts_file.split('.')[0]
            ts_path_local = os.path.join(b_dir, ts_file)
            tblspc_dir = os.path.join(extract_path, "pg_tblspc", oid)
            if os.path.islink(tblspc_dir) or os.path.exists(tblspc_dir):
                shutil.rmtree(tblspc_dir, ignore_errors=True)
            os.makedirs(tblspc_dir, exist_ok=True)
            log_and_flush(f"Extraindo tablespace {oid} para pasta local (pg_tblspc/{oid})...")
            with open(ts_path_local, 'rb') as ts_stream:
                _extract_tar_stream(ts_stream, ts_file, tblspc_dir)

        if b_dir and os.path.exists(b_dir) and 'temp_restores' in b_dir:
            try: shutil.rmtree(b_dir)
            except: pass

    ts_map_file = os.path.join(extract_path, "tablespace_map")
    if os.path.exists(ts_map_file):
        try: os.remove(ts_map_file)
        except: pass

    return target_manifest_saved, target_wal_tar_saved

def prepare_backup_directory(backup_obj, log_and_flush, app, task_id):
    """
    Garante que o backup_obj está disponível localmente como um diretório extraído.
    Retorna o caminho absoluto do diretório extraído.
    """
    from app.utils import decrypt_file
    from app.cloud_service import download_backup_from_cloud
    from app.config_utils import get_config as get_config_service
    import zipfile
    import subprocess
    
    from app.config_utils import get_config
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    
    backup_filename = backup_obj.filename
    backup_filepath = os.path.join(base_backup_dir, backup_obj.destination_path or '', backup_filename)
    
    if os.path.isdir(backup_filepath):
        return backup_filepath

    if not os.path.exists(backup_filepath):
        if backup_obj.cloud_storage:
            log_and_flush(f"Backup pai '{backup_filename}' não encontrado localmente. Baixando da nuvem...")
            download_dir = os.path.dirname(backup_filepath)
            os.makedirs(download_dir, exist_ok=True)
            downloaded_path = download_backup_from_cloud(backup_obj, download_dir)
            
            if os.path.exists(downloaded_path) and downloaded_path != backup_filepath:
                shutil.move(downloaded_path, backup_filepath)
        else:
            fallback_path = os.path.join(base_backup_dir, backup_filename)
            if os.path.exists(fallback_path):
                backup_filepath = fallback_path
            else:
                raise Exception(f"Arquivo de backup '{backup_filename}' não encontrado localmente e sem nuvem cadastrada.")

    if backup_filepath.endswith('.enc'):
        log_and_flush(f"Descriptografando backup pai '{backup_filename}'...")
        decrypted_path = backup_filepath[:-4]
        enc_key = os.environ.get('BACKUP_ENCRYPTION_KEY', app.config['ENCRYPTION_KEY'])
        decrypt_file(backup_filepath, decrypted_path, enc_key)
        backup_filepath = decrypted_path

    if backup_filepath.endswith('.zip') or backup_filepath.lower().endswith(('.tar.gz', '.tgz', '.7z')):
        log_and_flush(f"Descompactando backup pai '{backup_filename}'...")
        temp_base_dir = os.path.join(get_config_service('local_backup_path', '/app/backups'), 'migration_temp', 'temp_restores')
        os.makedirs(temp_base_dir, exist_ok=True)
        extract_dir = os.path.join(temp_base_dir, f"extract_chain_{backup_obj.id}_{int(time.time())}")
        os.makedirs(extract_dir, exist_ok=True)
        
        if backup_filepath.endswith('.zip'):
            with zipfile.ZipFile(backup_filepath, 'r') as zip_ref:
                zip_ref.extractall(extract_dir)
        elif backup_filepath.lower().endswith(('.tar.gz', '.tgz')):
            with tarfile.open(backup_filepath, 'r:gz') as tar_ref:
                tar_ref.extractall(extract_dir)
        else:
            if shutil.which('7z'):
                subprocess.run(['7z', 'x', backup_filepath, f'-o{extract_dir}', '-y'], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            else:
                try:
                    import py7zr
                    with py7zr.SevenZipFile(backup_filepath, mode='r') as z:
                        z.extractall(path=extract_dir)
                except ImportError:
                    raise Exception("Biblioteca 'py7zr' ou comando '7z' necessário para extrair backup .7z da cadeia.")
        
        items = os.listdir(extract_dir)
        if len(items) == 1 and os.path.isdir(os.path.join(extract_dir, items[0])):
            return os.path.join(extract_dir, items[0])
        return extract_dir

    return backup_filepath


# Limites próprios do restore: cadeias de TBs (extração + combine + transferência) podem passar das 23h globais.
# Devem permanecer ABAIXO do visibility_timeout do Redis (48h), senão a task é reentregue e roda em duplicidade.
@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, max_retries=None, name='app.tasks.perform_restore',
             soft_time_limit=144000, time_limit=147600)  # 40h / 41h
def perform_restore(self, task_id, server_id, new_db_name, db_owner, backup_filepath, instance_path, root_path, parallelism, target_time=None, target_action='promote', masking_enabled=False, restic_snapshot_id=None, source_server_id=None, source_db_name=None, restore_mode='clean', move_files=None, **kwargs):
    from app.services import update_log, run_ssh_checked, apply_masking, decrypt_file
    from app.config_utils import get_config
    from app.restore_strategies import RestoreStrategyFactory
    import psycopg

    current_app.root_path = root_path
    current_app.instance_path = instance_path

    # --- VERIFICAÇÃO DE CONCORRÊNCIA (ISOLADA PARA RESTORES) ---
    try:
        db.session.rollback() # Garante sessão limpa
        max_restore_concurrency = int(get_config('max_restore_concurrency', 3))
        active_restores = Restore.query.filter(Restore.status.in_(['Running', 'Restoring']), Restore.task_id != task_id).count()
        
        current_task_status = Restore.query.filter_by(task_id=task_id).with_entities(Restore.status).scalar()
        
        if current_task_status in ['Failed', 'Cancelled', 'Success', 'Completed']:
            pass
        elif current_task_status not in ['Running', 'Restoring'] and active_restores >= max_restore_concurrency:
            print(f"WORKER: Limite de concorrência de restores atingido ({active_restores}/{max_restore_concurrency}). Restore {task_id} reagendado.", flush=True)
            raise self.retry(countdown=10, max_retries=None)

        # Se houver Backup Físico em andamento no servidor de destino, aguarda a conclusão do backup
        if server_id:
            running_physical = Backup.query.filter(
                Backup.server_id == server_id,
                Backup.mode == 'physical',
                Backup.status.in_(['Running', 'Backing up'])
            ).count()
            if running_physical > 0:
                print(f"WORKER: Backup Físico em andamento no servidor destino {server_id}. Restore {task_id} reagendado para após o término do backup.", flush=True)
                raise self.retry(countdown=15, max_retries=None)
    except Exception as e:
        if isinstance(e, Retry): raise e
        print(f"Erro ao verificar concorrência: {e}", flush=True)
        db.session.rollback()

    restore_entry = None
    log_file = None
    extract_dir = None
    skip_base_extraction = kwargs.get('skip_base_extraction', False)
    custom_wal_path = kwargs.get('custom_wal_path')
    
    # Recupera o objeto de backup associado, se houver
    backup_obj = None
    restore_entry_check = Restore.query.filter_by(task_id=task_id).first()
    if restore_entry_check and restore_entry_check.backup_id:
        backup_obj = Backup.query.get(restore_entry_check.backup_id)

    try:
        restore_entry = Restore.query.filter_by(task_id=task_id).first()
        if not restore_entry: return

        if restore_entry.status in ['Failed', 'Cancelled', 'Success', 'Completed']:
            print(f"Restore task {task_id} ignorado no worker pois já está com status {restore_entry.status}.", flush=True)
            return

        restore_entry.status = 'Running'
        restore_entry.started_at = dt.utcnow()
        restore_entry.percentage = 1
        db.session.commit()
        db.session.refresh(restore_entry)

        server = Server.query.get(server_id) if server_id else None
        
        log_dir = os.path.join(current_app.instance_path, 'logs', 'restores')
        os.makedirs(log_dir, exist_ok=True)
        
        # Sanitize DB name for filename to avoid invalid characters
        safe_db_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', new_db_name)
        log_filename = f"restore_{safe_db_name}_{time.strftime('%Y%m%d-%H%M%S')}.log"
        log_filepath = os.path.join(log_dir, log_filename)

        restore_entry.destination_path = log_dir
        restore_entry.log_file = log_filename
        db.session.commit()

        try:
            log_file = open(log_filepath, 'w', encoding='utf-8')
        except Exception as e:
            print(f"ERRO CRÍTICO: Falha ao criar log {log_filepath}: {e}", flush=True)
            restore_entry.status = 'Failed'
            restore_entry.error_details = f"Falha ao criar arquivo de log: {e}"
            db.session.commit()
            return

        def update_progress(pct):
            try:
                if restore_entry.percentage != pct:
                    restore_entry.percentage = pct
                    db.session.commit()
            except Exception as e:
                db.session.rollback()
                print(f"Erro ao atualizar percentual: {e}", flush=True)

        def log_and_flush(message, pct=None):
            now_str = time.strftime("[%Y-%m-%d %H:%M:%S]")
            msg_str = str(message)
            for line in msg_str.splitlines():
                if line.strip():
                    log_file.write(f"{now_str} {line}\n")
                else:
                    log_file.write("\n")
            log_file.flush()
            if pct is not None:
                update_progress(pct)

        # --- RESTIC RESTORE ---
        if restic_snapshot_id:
            log_and_flush(f"Recuperando dados do Snapshot Restic: {restic_snapshot_id}")
            from app.services import ResticService
            
            base_backup_dir = get_config('local_backup_path', '/app/backups')
            repo_path = os.path.join(base_backup_dir, 'restic_repo')
            repo_password = current_app.config['ENCRYPTION_KEY']
            
            restic = ResticService(repo_path, repo_password)
            
            # Define local temporário para o dump extraído
            temp_restore_dir = os.path.join(get_config('local_backup_path', '/app/backups'), 'migration_temp', 'temp_restores')
            os.makedirs(temp_restore_dir, exist_ok=True)
            
            # O nome do arquivo dentro do snapshot é passado em backup_filepath (reutilizado)
            # ou podemos tentar descobrir. Vamos assumir que backup_filepath contém o nome do arquivo (ex: "mydb.tar")
            filename_in_snapshot = os.path.basename(backup_filepath) if backup_filepath else None
            
            if not filename_in_snapshot:
                log_and_flush("Detectando arquivo dentro do snapshot...")
                files = restic.ls_snapshot(restic_snapshot_id)
                if files:
                    filename_in_snapshot = files[0] # Usa o primeiro arquivo encontrado
                    log_and_flush(f"Arquivo detectado: {filename_in_snapshot}")
                else:
                    filename_in_snapshot = "backup.tar" # Fallback

            local_extracted_path = os.path.join(temp_restore_dir, f"{task_id}_{filename_in_snapshot}")
            
            try:
                log_and_flush(f"Extraindo '{filename_in_snapshot}' do repositório...")
                restic.restore_dump(restic_snapshot_id, filename_in_snapshot, local_extracted_path)
                log_and_flush("Extração concluída.")
                
                # Atualiza backup_filepath para o arquivo extraído
                backup_filepath = local_extracted_path
                
            except Exception as e:
                raise Exception(f"Erro ao extrair do Restic: {e}")

        # --- AUTO-RECOVERY: Garante que o arquivo existe localmente (Download da Nuvem) ---
        if backup_filepath and not os.path.exists(backup_filepath):
            log_and_flush(f"Arquivo de backup não encontrado localmente: {backup_filepath}")
            
            if backup_obj and backup_obj.cloud_storage:
                log_and_flush(f"Backup associado a armazenamento em nuvem ({backup_obj.cloud_storage.name}). Tentando baixar...")
                try:
                    download_dir = os.path.dirname(backup_filepath)
                    os.makedirs(download_dir, exist_ok=True)
                    
                    # Download
                    downloaded_path = download_backup_from_cloud(backup_obj, download_dir)
                    log_and_flush(f"Download concluído: {os.path.basename(downloaded_path)}")
                    
                    current_path = downloaded_path
                    
                    # 1. Descriptografar se necessário (.enc)
                    if current_path.endswith('.enc'):
                        log_and_flush("Descriptografando arquivo...")
                        decrypted_path = current_path[:-4]
                        enc_key = os.environ.get('BACKUP_ENCRYPTION_KEY', current_app.config['ENCRYPTION_KEY'])
                        decrypt_file(current_path, decrypted_path, enc_key)
                        try: os.remove(current_path)
                        except: pass
                        current_path = decrypted_path
                    
                    # 2. Descompactar se necessário (.zip)
                    if current_path.endswith('.zip'):
                        log_and_flush("Descompactando arquivo...")
                        import zipfile
                        with zipfile.ZipFile(current_path, 'r') as zip_ref:
                            zip_ref.extractall(download_dir)
                        try: os.remove(current_path)
                        except: pass
                        
                        # Tenta localizar o arquivo extraído se o nome não bater exatamente
                        if not os.path.exists(backup_filepath):
                            files = [f for f in os.listdir(download_dir) if os.path.isfile(os.path.join(download_dir, f))]
                            if files:
                                backup_filepath = os.path.join(download_dir, files[0])
                                log_and_flush(f"Usando arquivo recuperado: {files[0]}")

                    # Se o arquivo baixado/processado tem nome diferente do esperado, ajusta
                    if os.path.exists(current_path) and not os.path.exists(backup_filepath):
                        shutil.move(current_path, backup_filepath)
                        
                except Exception as e:
                    log_and_flush(f"Aviso: Falha ao tentar recuperar backup da nuvem: {e}")

        # --- DESCOMPACTAÇÃO AUTOMÁTICA (ZIP, TAR.GZ, 7Z) ---
        is_zip = False
        is_tar_gz = False
        is_7z = False
        
        if backup_filepath and os.path.exists(backup_filepath):
            filename_lower = backup_filepath.lower()
            is_zip = filename_lower.endswith('.zip')
            is_tar_gz = filename_lower.endswith(('.tar.gz', '.tgz'))
            is_7z = filename_lower.endswith('.7z')
            
            # Check magic bytes if extension doesn't match
            if not (is_zip or is_tar_gz or is_7z):
                try:
                    with open(backup_filepath, 'rb') as f:
                        header = f.read(6)
                        if header.startswith(b'PK\x03\x04'):
                            is_zip = True
                        elif header.startswith(b'\x1f\x8b'):
                            is_tar_gz = True
                        elif header.startswith(b'7z\xbc\xaf\x27\x1c'):
                            is_7z = True
                except: pass

        stream_from_archive = False
        original_archive_path = None

        if is_zip or is_tar_gz or is_7z:
            is_physical_full = False
            # Backups diferenciais/incrementais dependem de cadeia e não podem usar stream direto do zip individual
            if backup_obj and backup_obj.backup_type in ['diff', 'incr']:
                is_physical_full = False
            elif backup_obj and backup_obj.mode in ['physical', 'wal'] and backup_obj.backup_type not in ['diff', 'incr']:
                is_physical_full = True
            elif backup_filepath and 'FULL_CLUSTER' in backup_filepath and not (backup_obj and backup_obj.backup_type in ['diff', 'incr']):
                is_physical_full = True

            if is_physical_full and (is_zip or is_tar_gz) and (server and getattr(server, 'ssh_user', None) and getattr(server, 'remote_path', None)):
                stream_from_archive = True
                original_archive_path = backup_filepath
                log_and_flush(f"Backup Físico FULL detectado no arquivo: {os.path.basename(backup_filepath)}.")
                log_and_flush("Otimização de Stream On-The-Fly ATIVADA: A extração local será evitada para economizar I/O e espaço.")
                # We need to simulate the is_physical flag that normally gets set later based on extracted contents
                is_physical = True
            else:
                if is_physical_full:
                    log_and_flush(f"Backup Físico FULL detectado, mas servidor de destino não possui SSH configurado. Extração local será realizada.")
                elif backup_obj and backup_obj.backup_type in ['diff', 'incr']:
                    log_and_flush(f"Backup Físico DIFERENCIAL/INCREMENTAL detectado: {os.path.basename(backup_filepath)}. Preparando reconstrução da cadeia...")
                else:
                    log_and_flush(f"Arquivo compactado detectado: {os.path.basename(backup_filepath)}. Descompactando localmente...")
                try:
                    import zipfile
                    # Define um diretório de extração seguro e isolado
                    base_dir = os.path.dirname(backup_filepath)
                    extract_dir_name = f"extract_{task_id}_{int(time.time())}"
                    extract_dir = os.path.join(base_dir, extract_dir_name)
                    os.makedirs(extract_dir, exist_ok=True)
                    
                    if is_zip:
                        with zipfile.ZipFile(backup_filepath, 'r') as zip_ref:
                            zip_ref.extractall(extract_dir)
                    elif is_tar_gz:
                        with tarfile.open(backup_filepath, 'r:gz') as tar_ref:
                            tar_ref.extractall(extract_dir)
                    elif is_7z:
                        try:
                            import py7zr
                            with py7zr.SevenZipFile(backup_filepath, mode='r') as z:
                                z.extractall(path=extract_dir)
                        except ImportError:
                            if shutil.which('7z'):
                                subprocess.run(['7z', 'x', backup_filepath, f'-o{extract_dir}', '-y'], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                            else:
                                raise Exception("Formato .7z detectado, mas biblioteca 'py7zr' não instalada e comando '7z' não encontrado.")
                    
                    # O arquivo original (.zip) é preservado aqui.
                    # Analisa o conteúdo para determinar o novo backup_filepath
                    items = os.listdir(extract_dir)
                    
                    if 'toc.dat' in items:
                        backup_filepath = extract_dir
                        log_and_flush(f"Formato Directory Dump detectado em: {backup_filepath}")
                    elif len(items) == 1:
                        single_item_path = os.path.join(extract_dir, items[0])
                        if os.path.isdir(single_item_path):
                            backup_filepath = single_item_path
                            log_and_flush(f"Subdiretório de backup detectado: {items[0]}")
                        else:
                            backup_filepath = single_item_path
                            log_and_flush(f"Arquivo de backup único detectado: {items[0]}")
                    else:
                        backup_filepath = extract_dir
                        log_and_flush(f"Conteúdo extraído em: {backup_filepath}")
    
                except Exception as e:
                    log_and_flush(f"Aviso: Falha ao descompactar arquivo: {e}")

        # --- DETECÇÃO DE BACKUP FÍSICO ---
        # Verifica múltiplos indicadores para identificar backups físicos (pg_basebackup)
        def _has_base_tar(directory):
            """Retorna True se o diretório contém base.tar (.gz/.zst)."""
            return any(
                os.path.exists(os.path.join(directory, cand))
                for cand in ("base.tar", "base.tar.gz", "base.tgz", "base.tar.zst", "base.tar.zstd")
            )

        is_physical = False
        physical_reason = ""

        # 1. Caminho atual contém marcador de backup físico
        if backup_filepath and "FULL_CLUSTER" in backup_filepath:
            is_physical = True
            physical_reason = "marcador FULL_CLUSTER no caminho"

        # 2. Diretório contém base.tar / base.tar.gz diretamente
        elif backup_filepath and os.path.isdir(backup_filepath) and _has_base_tar(backup_filepath):
            is_physical = True
            physical_reason = "base.tar encontrado no diretório raiz"

        # 3. Diretório contém PG_VERSION (PGDATA já extraído)
        elif backup_filepath and os.path.isdir(backup_filepath) and os.path.exists(os.path.join(backup_filepath, "PG_VERSION")):
            is_physical = True
            physical_reason = "PG_VERSION encontrado (PGDATA já extraído)"

        # 4. Busca base.tar em um nível de subdiretório
        elif backup_filepath and os.path.isdir(backup_filepath):
            try:
                for item in os.listdir(backup_filepath):
                    sub = os.path.join(backup_filepath, item)
                    if os.path.isdir(sub) and _has_base_tar(sub):
                        backup_filepath = sub
                        is_physical = True
                        physical_reason = f"base.tar encontrado em subdiretório: {item}"
                        break
            except Exception:
                pass

        # 5. Fallback: nome do arquivo original no banco contém FULL_CLUSTER
        if not is_physical and backup_obj and backup_obj.filename and "FULL_CLUSTER" in backup_obj.filename:
            is_physical = True
            physical_reason = "marcador FULL_CLUSTER no nome do arquivo original"

        db_type = getattr(server, 'db_type', 'postgres') if server else 'postgres'
        if is_physical:
            log_and_flush(f"Backup físico identificado: {physical_reason}.")
            
            if db_type == 'postgres':
                try:
                    from app.utils import parse_backup_label, verify_wal_chain
                    log_and_flush("--- VERIFICAÇÃO DE INTEGRIDADE DA CADEIA DE WAL ---")
                    label_info = parse_backup_label(backup_filepath)
                    if label_info and label_info.get('start_wal_file'):
                        log_and_flush(f"backup_label lido com sucesso: WAL Inicial = {label_info.get('start_wal_file')}, WAL Final = {label_info.get('stop_wal_file')}")
                        
                        base_backup_dir = get_config('local_backup_path', '/app/backups')
                        wal_dir = custom_wal_path or os.path.join(base_backup_dir, getattr(server, 'environment', 'PRD') or 'PRD', 'wal')
                        if os.path.exists(wal_dir):
                            is_valid, missing_files, scanned_cnt, chain_msg = verify_wal_chain(wal_dir, label_info.get('start_wal_file'), label_info.get('stop_wal_file'))
                            log_and_flush(f"Resultado da Verificação da Cadeia: {chain_msg}")
                            
                            if not is_valid:
                                log_and_flush(f"[ALERTA DE CADEIA] Lacunas encontradas no diretório local de WAL! Arquivos ausentes: {missing_files[:5]}")
                                log_and_flush("O PostgreSQL fará o recovery até o último ponto contínuo consistente disponível.")
                        else:
                            log_and_flush(f"Aviso: Diretório de WALs ({wal_dir}) não encontrado no worker.")
                except Exception as val_err:
                    log_and_flush(f"Aviso durante validação da cadeia de WAL: {val_err}")

            # --- PROCESSAMENTO DE CADEIA INCREMENTAL / DIFF (PostgreSQL) ---
            if db_type == 'postgres' and backup_obj and backup_obj.backup_type in ['diff', 'incr']:
                log_and_flush(f"[PATCH-v2.1-FULL_CLUSTER-ONLY] Módulo de cadeia física atualizado ativo. Tipo: {backup_obj.backup_type}")
                
                temp_extract_roots = []
                full_cache_in_use_markers = []
                combined_backup_dir = None
                try:
                    # 1. Obter a cadeia completa de backups físicos (Full + Diff/Incr)
                    chain = get_physical_backup_chain(backup_obj, log_callback=log_and_flush)
                    if len(chain) < 2:
                        raise Exception(
                            f"[ERRO CRÍTICO] O backup '{backup_obj.filename}' é do tipo '{backup_obj.backup_type}' e "
                            f"requer obrigatoriamente um backup FULL base para combinação via pg_combinebackup. "
                            f"Cadeia retornou apenas {len(chain)} item(ns)."
                        )
                    else:
                        log_and_flush(f"Cadeia de backups reconstruída ({len(chain)} itens): {[b.filename for b in chain]}")

                        temp_base_dir = os.path.join(get_config('local_backup_path', '/app/backups'), 'migration_temp', 'temp_restores')
                        os.makedirs(temp_base_dir, exist_ok=True)

                        # --- VERIFICAÇÃO PRE-FLIGHT INSTANTÂNEA (1 segundo) ---
                        if 'migration_temp' not in temp_base_dir:
                            raise Exception(f"[ALERTA CRÍTICO PRE-FLIGHT] O caminho temporário ({temp_base_dir}) não está no volume montado '/app/backups/migration_temp'. Atualize o código no worker remoto!")

                        free_bytes = shutil.disk_usage(temp_base_dir).free
                        free_gb = free_bytes / (1024 ** 3)
                        log_and_flush(f"[PRE-FLIGHT OK] Diretório temporário no volume montado: {temp_base_dir} | Espaço livre real no volume: {free_gb:.2f} GB")

                        if free_gb < 15.0:
                            raise Exception(f"[ERRO PRE-FLIGHT] Espaço livre no volume insuficiente ({free_gb:.2f} GB disponíveis). Restore abortado para evitar falha.")

                        # Limpeza preventiva de pastas temporárias antigas no volume de backup
                        try:
                            for old_item in os.listdir(temp_base_dir):
                                old_path = os.path.join(temp_base_dir, old_item)
                                if os.path.isdir(old_path) and task_id not in old_item:
                                    mtime = os.path.getmtime(old_path)
                                    if (time.time() - mtime) > 1800: # 30 min
                                        try: shutil.rmtree(old_path)
                                        except: pass
                        except Exception: pass

                        combine_inputs = []
                        # Pasta onde extract_physical_backup_to_combine_input guarda o pg_wal.tar do backup final;
                        # o arquivo é copiado para combined_out_dir antes do finally, então pode ser limpa ao final.
                        temp_extract_roots.append(os.path.join(temp_base_dir, f"wal_spool_{task_id}"))
                        target_wal_tar_saved = None
                        target_manifest_saved = None

                        # Cache do FULL extraído: reaproveitado por todos os DIFF/INCR da mesma cadeia.
                        # No modo container local o PGDATA final é usado em escrita pelo Postgres; como o
                        # pg_combinebackup -k cria hard-links, isso alteraria o cache. Nesse modo o cache
                        # não é usado como entrada.
                        ssh_restore_mode = bool(server and getattr(server, 'ssh_user', None) and getattr(server, 'remote_path', None))
                        use_full_cache = _physical_cache_enabled() and ssh_restore_mode

                        # 2. Processar sequencialmente cada backup da cadeia via stream direto on-the-fly
                        for i, b in enumerate(chain):
                            log_and_flush(f"--- Processando item {i+1}/{len(chain)} da cadeia: {b.filename} ---")

                            if i == 0 and b.backup_type == 'full' and use_full_cache:
                                t_cache = time.time()
                                cache_dir, m_saved, cache_hit = _get_or_build_full_cache(
                                    b, log_and_flush, current_app._get_current_object(), task_id
                                )
                                # Marca o cache como em uso para que outro restore não o remova durante este
                                in_use_marker = os.path.join(cache_dir, f"{PHYSICAL_CACHE_INUSE_PREFIX}{task_id}")
                                try:
                                    open(in_use_marker, 'w').close()
                                    full_cache_in_use_markers.append(in_use_marker)
                                except Exception:
                                    pass
                                if cache_hit:
                                    log_and_flush(f"[CACHE] FULL já extraído reaproveitado: {cache_dir} (extração de horas evitada).")
                                else:
                                    el = int(time.time() - t_cache)
                                    log_and_flush(f"[CACHE] FULL extraído em {el // 3600}h{(el % 3600) // 60:02d}m e guardado em cache para os próximos restores: {cache_dir}")
                                _physical_cache_evict(b, log_and_flush)
                                combine_inputs.append(cache_dir)
                                log_and_flush(f"Processamento e extração do item {i+1} concluído.")
                                continue

                            extract_path = os.path.join(temp_base_dir, f"combine_input_{i}_{task_id}")
                            temp_extract_roots.append(extract_path)
                            
                            m_saved, w_saved = extract_physical_backup_to_combine_input(
                                b, extract_path, log_and_flush, current_app._get_current_object(), task_id
                            )
                            combine_inputs.append(extract_path)
                            
                            if i == len(chain) - 1:
                                if m_saved: target_manifest_saved = m_saved
                                if w_saved: target_wal_tar_saved = w_saved
                            log_and_flush(f"Processamento e extração do item {i+1} concluído.")

                        # 3. Verificação de Espaço em Disco Disponível
                        free_bytes = shutil.disk_usage(temp_base_dir).free
                        free_gb = free_bytes / (1024 ** 3)
                        log_and_flush(f"Espaço em disco disponível para pg_combinebackup: {free_gb:.2f} GB")

                        # 4. Pré-validação de Integridade e Compatibilidade da Cadeia (backup_manifest)
                        for idx, inp_dir in enumerate(combine_inputs):
                            mf_path = os.path.join(inp_dir, "backup_manifest")
                            if not os.path.exists(mf_path):
                                # Tenta buscar backup_manifest em subdiretórios se não estiver na raiz
                                found_mf = None
                                for root_dir, _, files in os.walk(inp_dir):
                                    if "backup_manifest" in files:
                                        found_mf = os.path.join(root_dir, "backup_manifest")
                                        break
                                if found_mf:
                                    shutil.copy2(found_mf, mf_path)
                                    log_and_flush(f"backup_manifest reposicionado para a raiz do item {idx+1}.")

                        # Valida System-Identifier e integridade dos manifestos JSON
                        try:
                            import json
                            manifest_system_ids = []
                            for idx, inp_dir in enumerate(combine_inputs):
                                mf_path = os.path.join(inp_dir, "backup_manifest")
                                if os.path.exists(mf_path):
                                    with open(mf_path, 'r', encoding='utf-8', errors='ignore') as mf_f:
                                        mf_data = json.load(mf_f)
                                        sys_id = mf_data.get("System-Identifier")
                                        if sys_id:
                                            manifest_system_ids.append((idx, sys_id))
                            
                            if manifest_system_ids:
                                base_sys_id = manifest_system_ids[0][1]
                                for idx, sys_id in manifest_system_ids[1:]:
                                    if sys_id != base_sys_id:
                                        raise Exception(
                                            f"Incompatibilidade na cadeia: O item {idx+1} foi gerado em um cluster diferente "
                                            f"(System ID {sys_id}) do backup base (System ID {base_sys_id})."
                                        )
                                log_and_flush(f"Pré-validação de compatibilidade da cadeia OK (System ID: {base_sys_id}).")
                        except json.JSONDecodeError:
                            pass

                        # 5. Executar pg_combinebackup
                        version_to_use = '18'
                        if server and server.version:
                            version_to_use = server.version
                        elif backup_obj and backup_obj.server and backup_obj.server.version:
                            version_to_use = backup_obj.server.version
                        pg_combinebackup_cmd = _get_pg_command('pg_combinebackup', version_to_use)
                        combined_out_dir = os.path.join(temp_base_dir, f"combined_out_{task_id}")
                        os.makedirs(combined_out_dir, exist_ok=True)
                        temp_extract_roots.append(combined_out_dir)
                        
                        has_all_manifests = all(os.path.exists(os.path.join(inp, "backup_manifest")) for inp in combine_inputs)
                        
                        # Tenta método de fusão via HARD-LINK (-k / --link / --copy-method=link) para EVITAR DUPLICAR centenas de GB no disco
                        methods_to_try = ['-k', '--copy-method=link', '--link', None]
                        process_combine = None
                        last_stderr = ""

                        for method_flag in methods_to_try:
                            cmd = [pg_combinebackup_cmd]
                            if not has_all_manifests:
                                cmd.append('--no-manifest')
                            if method_flag:
                                cmd.append(method_flag)
                            cmd.extend(combine_inputs + ['-o', combined_out_dir])

                            log_and_flush(f"Mesclando backups da cadeia: {' '.join(cmd)}")
                            process_combine = subprocess.run(cmd, capture_output=True, text=True)
                            if process_combine.returncode == 0:
                                log_and_flush("Cadeia mesclada com sucesso via pg_combinebackup (Modo ultra-rápido hard-link).")
                                break
                            else:
                                last_stderr = process_combine.stderr.strip()
                                if method_flag and any(err_kw in last_stderr.lower() for err_kw in ['unrecognized option', 'unknown option', 'invalid']):
                                    log_and_flush(f"Aviso: Flag '{method_flag}' não reconhecida pelo pg_combinebackup, tentando alternativa...")
                                    if os.path.exists(combined_out_dir):
                                        shutil.rmtree(combined_out_dir, ignore_errors=True)
                                        os.makedirs(combined_out_dir, exist_ok=True)
                                    continue
                                else:
                                    raise Exception(f"pg_combinebackup falhou (Código {process_combine.returncode}): {last_stderr}")

                        if process_combine and process_combine.returncode != 0:
                            raise Exception(f"pg_combinebackup falhou (Código {process_combine.returncode}): {last_stderr}")
                        
                        # 5. Copia o pg_wal.tar do último backup na cadeia para a pasta mesclada
                        if target_wal_tar_saved and os.path.exists(target_wal_tar_saved):
                            dst_wal = os.path.join(combined_out_dir, os.path.basename(target_wal_tar_saved))
                            try:
                                if not (os.path.exists(dst_wal) and os.path.samefile(target_wal_tar_saved, dst_wal)):
                                    shutil.copy2(target_wal_tar_saved, combined_out_dir)
                                    log_and_flush(f"Copiado {os.path.basename(target_wal_tar_saved)} do backup final para a base restaurada.")
                                else:
                                    log_and_flush(f"{os.path.basename(target_wal_tar_saved)} já preservado na base mesclada (link físico).")
                            except shutil.SameFileError:
                                log_and_flush(f"{os.path.basename(target_wal_tar_saved)} já preservado na base mesclada (link físico).")
                            except Exception as copy_wal_err:
                                log_and_flush(f"Aviso ao copiar WAL final: {copy_wal_err}")
                        else:
                            log_and_flush("Aviso: pg_wal.tar não encontrado no backup final da cadeia.")
                        
                        if target_manifest_saved and os.path.exists(target_manifest_saved):
                            dst_manifest = os.path.join(combined_out_dir, os.path.basename(target_manifest_saved))
                            try:
                                if not (os.path.exists(dst_manifest) and os.path.samefile(target_manifest_saved, dst_manifest)):
                                    shutil.copy2(target_manifest_saved, combined_out_dir)
                            except Exception:
                                pass
                        
                        backup_filepath = combined_out_dir
                        stream_from_archive = False
                        original_archive_path = None
                        log_and_flush(f"Redirecionado backup_filepath para o diretório combinado temporário: {backup_filepath}")
                    
                except Exception as chain_err:
                    log_and_flush(f"Erro ao processar cadeia incremental: {chain_err}")
                    raise chain_err
                finally:
                    # Libera o cache do FULL (o diretório combinado usa hard-links, independe do marcador)
                    for marker_path in full_cache_in_use_markers:
                        try: os.remove(marker_path)
                        except Exception: pass
                    # Limpar diretórios intermediários exceto a pasta combinada final
                    for path_to_clean in temp_extract_roots:
                        if path_to_clean != backup_filepath and os.path.exists(path_to_clean):
                            try:
                                if os.path.isdir(path_to_clean):
                                    shutil.rmtree(path_to_clean)
                                else:
                                    os.remove(path_to_clean)
                            except Exception as clean_err:
                                log_and_flush(f"Aviso ao limpar pasta temporária {path_to_clean}: {clean_err}")
        else:
            log_and_flush("Backup lógico identificado (nenhum indicador físico encontrado).")

        # Modo container local: força fluxo físico sem servidor remoto
        if server is None and is_physical:
            log_and_flush("--- MODO CONTAINER LOCAL SELECIONADO ---")
            log_and_flush("Nenhum servidor remoto configurado. O restore será realizado em container efêmero local.")

        # Verifica se temos configuração SSH para restore remoto
        if db_type == 'postgres' and is_physical and server and server.ssh_user and server.remote_path:
            try:
                import paramiko
            except ImportError:
                raise Exception("Biblioteca 'paramiko' não instalada. Necessária para restore via SSH.")

            log_and_flush(f"--- INICIANDO RESTORE FÍSICO REMOTO (SSH) em {server.host} ---")
            
            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            
            try:
                log_and_flush(f"Conectando via SSH em {server.host}:{server.ssh_port}...")
                
                # Tenta carregar chave privada se existir
                pkey = None
                ssh_key_content = server.get_ssh_key()
                if ssh_key_content:
                    from io import StringIO
                    # Tenta identificar o tipo de chave (RSA, Ed25519, etc)
                    for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                        try:
                            pkey = key_class.from_private_key(StringIO(ssh_key_content))
                            break
                        except Exception:
                            continue
                
                ssh.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey)
                if ssh.get_transport():
                    ssh.get_transport().set_keepalive(15)
                
                sftp = ssh.open_sftp()
                remote_data_dir = server.remote_path.rstrip('/')
                
                # 1. Verificar se o serviço PostgreSQL está parado
                log_and_flush("Verificando status do serviço PostgreSQL remoto...")
                check_cmd = (
                    "PG_SERVICE=$(sudo systemctl list-units --type=service --all | grep -Eo 'postgresql(-[0-9]+)?\\.service' | head -n 1); "
                    "if [ -n \"$PG_SERVICE\" ]; then "
                    "  sudo systemctl is-active --quiet $PG_SERVICE; "
                    "  if [ $? -eq 0 ]; then echo \"ACTIVE:$PG_SERVICE\"; exit 1; else exit 0; fi; "
                    "else "
                    "  if pgrep -x \"postgres\" > /dev/null; then echo \"ACTIVE:postgres\"; exit 1; else exit 0; fi; "
                    "fi"
                )
                stdin, stdout, stderr = ssh.exec_command(check_cmd)
                exit_status = stdout.channel.recv_exit_status()
                if exit_status != 0:
                    out = stdout.read().decode().strip()
                    if out.startswith("ACTIVE:"):
                        svc = out.split(":")[1]
                        raise Exception(f"O serviço PostgreSQL ({svc}) está em execução! Por segurança, pare o banco de dados manualmente no servidor de destino antes de iniciar o restore físico.")
                    else:
                        raise Exception(f"Falha ao verificar status do PostgreSQL: {stderr.read().decode()}")
                
                restored_tablespaces_summary = []
                if not skip_base_extraction:
                    # 2. Limpar diretório de dados remoto (Backup de segurança recomendado antes, mas omitido aqui por brevidade)
                    log_and_flush(f"Limpando diretório remoto: {remote_data_dir}", pct=20)
                    run_ssh_checked(ssh, f"sudo rm -rf -- {shlex.quote(remote_data_dir)}/*")
                    
                    def stream_inner_file_to_ssh(archive_path, inner_suffixes, stdin_channel, tar_command, remote_dir, error_msg_prefix):
                        import zipfile
                        import tarfile
                        import gzip
                        import threading
                        
                        run_ssh_checked(ssh, f"sudo mkdir -p {shlex.quote(remote_dir)}")
                        is_zip = archive_path.lower().endswith('.zip')
                        is_tar_gz = archive_path.lower().endswith(('.tar.gz', '.tgz'))
                        
                        def _pipe_chunks_to_stdin(reader_fn, stdin_chan):
                            try:
                                while True:
                                    chunk = reader_fn(4 * 1024 * 1024)
                                    if not chunk: break
                                    try:
                                        stdin_chan.sendall(chunk)
                                    except Exception:
                                        break
                            finally:
                                try:
                                    stdin_chan.shutdown_write()
                                except Exception:
                                    pass

                        def _decompress_and_stream(src_file, is_zstd_mode, is_gz_mode, stdin_c):
                            if is_zstd_mode:
                                try:
                                    import zstandard as zstd_module
                                    dctx = zstd_module.ZstdDecompressor()
                                    with dctx.stream_reader(src_file) as reader:
                                        _pipe_chunks_to_stdin(reader.read, stdin_c)
                                    return
                                except ImportError:
                                    pass

                                zstd_bin = shutil.which('zstd')
                                if not zstd_bin:
                                    # Auto-instalação no worker em execução.
                                    # Apenas falhas de INSTALAÇÃO/IMPORT são toleradas aqui: erros durante a leitura
                                    # do stream (ex.: ZIP corrompido) devem propagar, pois o stream já foi consumido.
                                    zstd_module = None
                                    try:
                                        log_and_flush("Instalando dependência zstandard no worker on-the-fly...")
                                        subprocess.run(['pip', 'install', '--no-cache-dir', 'zstandard'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
                                        import zstandard as zstd_module
                                    except Exception:
                                        zstd_module = None
                                    if zstd_module is not None:
                                        dctx = zstd_module.ZstdDecompressor()
                                        with dctx.stream_reader(src_file) as reader:
                                            _pipe_chunks_to_stdin(reader.read, stdin_c)
                                        return
                                    try:
                                        subprocess.run(['apt-get', 'update'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
                                        subprocess.run(['apt-get', 'install', '-y', '--no-install-recommends', 'zstd'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
                                        zstd_bin = shutil.which('zstd')
                                    except Exception:
                                        pass

                                if zstd_bin:
                                    z_proc = subprocess.Popen([zstd_bin, '-dc'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                                    feed_errors = []
                                    def _feed_bin():
                                        try:
                                            while True:
                                                c = src_file.read(4 * 1024 * 1024)
                                                if not c: break
                                                z_proc.stdin.write(c)
                                        except Exception as fe:
                                            feed_errors.append(fe)
                                        finally:
                                            # Sempre fecha o stdin: sem isso o zstd esperava para sempre (hang)
                                            try: z_proc.stdin.close()
                                            except Exception: pass
                                    t = threading.Thread(target=_feed_bin, daemon=True)
                                    t.start()
                                    try:
                                        _pipe_chunks_to_stdin(z_proc.stdout.read, stdin_c)
                                    finally:
                                        # Se o envio SSH parou antes do fim, fechar stdout faz o zstd sair (SIGPIPE)
                                        try: z_proc.stdout.close()
                                        except Exception: pass
                                        t.join()
                                        z_proc.wait()
                                    real_feed_errors = [e for e in feed_errors if not isinstance(e, BrokenPipeError)]
                                    if real_feed_errors:
                                        fe0 = real_feed_errors[0]
                                        raise Exception(f"Falha ao ler o arquivo de origem durante a descompressão zstd: {type(fe0).__name__}: {fe0}")
                                    if z_proc.returncode not in (0, -13) and not feed_errors:
                                        raise Exception(f"zstd -dc retornou código {z_proc.returncode} (dados comprimidos inválidos ou truncados).")
                                    return

                                raise Exception("Suporte a zstd não encontrado no worker. Execute 'pip install zstandard' ou 'apt-get install -y zstd' no container.")
                            elif is_gz_mode:
                                gz_f = gzip.GzipFile(fileobj=src_file)
                                _pipe_chunks_to_stdin(gz_f.read, stdin_c)
                            else:
                                _pipe_chunks_to_stdin(src_file.read, stdin_c)

                        if is_zip:
                            with zipfile.ZipFile(archive_path, 'r') as zip_ref:
                                namelist = zip_ref.namelist()
                                matched_name = None
                                for suffix in inner_suffixes:
                                    matched_name = next((n for n in namelist if n == suffix or n.endswith('/' + suffix) or os.path.basename(n) == suffix or n.endswith(suffix)), None)
                                    if matched_name: break
                                
                                if matched_name:
                                    is_zstd = matched_name.endswith(('.zst', '.zstd'))
                                    is_gz = matched_name.endswith(('.gz', '.tgz'))
                                    
                                    # Lista de estratégias de comando remoto a tentar
                                    strategies = []
                                    if is_zstd:
                                        strategies = [
                                            (f"{tar_command} --zstd -xf - -C {shlex.quote(remote_dir)}", "tar --zstd"),
                                            (f"sudo zstd -dc | {tar_command} -xf - -C {shlex.quote(remote_dir)}", "zstd pipe"),
                                        ]
                                    elif is_gz:
                                        strategies = [
                                            (f"{tar_command} -xzf - -C {shlex.quote(remote_dir)}", "tar -xzf"),
                                            (f"sudo gzip -dc | {tar_command} -xf - -C {shlex.quote(remote_dir)}", "gzip pipe"),
                                        ]
                                    else:
                                        strategies = [
                                            (f"{tar_command} -xf - -C {shlex.quote(remote_dir)}", "tar -xf")
                                        ]

                                    last_err = ""
                                    success = False
                                    for cmd_str, label in strategies:
                                        try:
                                            stdin, stdout, stderr = ssh.exec_command(cmd_str)
                                            with zip_ref.open(matched_name, 'r') as f:
                                                _pipe_chunks_to_stdin(f.read, stdin.channel)
                                            exit_status = stdout.channel.recv_exit_status()
                                            if exit_status == 0:
                                                success = True
                                                break
                                            else:
                                                last_err = stderr.read().decode('utf-8', errors='ignore').strip()
                                                log_and_flush(f"Aviso: Método de extração remota '{label}' falhou ({last_err}). Tentando estratégia alternativa...")
                                        except Exception as e_strat:
                                            last_err = str(e_strat)
                                            if isinstance(e_strat, zipfile.BadZipFile):
                                                # ZIP corrompido: re-tentar outra estratégia releria o arquivo inteiro
                                                # (horas) e falharia do mesmo jeito. Aborta com a causa real.
                                                raise Exception(f"{error_msg_prefix}: arquivo ZIP de origem corrompido ({type(e_strat).__name__}: {e_strat}). Valide com 'unzip -t {os.path.basename(archive_path)}'.")
                                            log_and_flush(f"Aviso: Método de extração remota '{label}' falhou com exceção ({type(e_strat).__name__}: {last_err}). Tentando estratégia alternativa...")

                                    if not success:
                                        # Fallback universal: Descomprime no worker e envia TAR puro (100% de compatibilidade em qualquer Linux)
                                        log_and_flush("Executando stream com descompressão on-the-fly local no worker para o destino...", pct=35)
                                        stdin, stdout, stderr = ssh.exec_command(f"{tar_command} -xf - -C {shlex.quote(remote_dir)}")
                                        with zip_ref.open(matched_name, 'r') as f:
                                            _decompress_and_stream(f, is_zstd, is_gz, stdin.channel)

                                        if stdout.channel.recv_exit_status() != 0:
                                            raise Exception(f"{error_msg_prefix}: {stderr.read().decode('utf-8', errors='ignore')}")
                                    return

                                # 2. Se for a extração da base e o ZIP contiver o PGDATA diretamente (sem base.tar)
                                if any("base.tar" in s for s in inner_suffixes) and any(n.endswith("PG_VERSION") for n in namelist):
                                    log_and_flush(f"Cluster PGDATA detectado diretamente no arquivo ZIP. Transmitindo via stream para {remote_dir}...")
                                    stdin, stdout, stderr = ssh.exec_command(f"sudo unzip -q -o -d {shlex.quote(remote_dir)} -")
                                    with open(archive_path, 'rb') as f:
                                        _pipe_chunks_to_stdin(f.read, stdin.channel)
                                    if stdout.channel.recv_exit_status() != 0:
                                        raise Exception(f"{error_msg_prefix} (unzip direto): {stderr.read().decode('utf-8', errors='ignore')}")
                                    return

                                raise Exception(f"{inner_suffixes} não encontrado no arquivo {archive_path}. Conteúdo inicial: {namelist[:10]}")

                        elif is_tar_gz:
                            with tarfile.open(archive_path, 'r:gz') as tar_ref:
                                members = tar_ref.getmembers()
                                matched_member = None
                                for suffix in inner_suffixes:
                                    matched_member = next((m for m in members if m.name == suffix or m.name.endswith('/' + suffix) or os.path.basename(m.name) == suffix or m.name.endswith(suffix)), None)
                                    if matched_member: break
                                
                                if not matched_member:
                                    raise Exception(f"{inner_suffixes} não encontrado no arquivo {archive_path}")
                                    
                                is_zstd = matched_member.name.endswith(('.zst', '.zstd'))
                                is_gz = matched_member.name.endswith(('.gz', '.tgz'))
                                
                                strategies = []
                                if is_zstd:
                                    strategies = [
                                        (f"{tar_command} --zstd -xf - -C {shlex.quote(remote_dir)}", "tar --zstd"),
                                        (f"sudo zstd -dc | {tar_command} -xf - -C {shlex.quote(remote_dir)}", "zstd pipe"),
                                    ]
                                elif is_gz:
                                    strategies = [
                                        (f"{tar_command} -xzf - -C {shlex.quote(remote_dir)}", "tar -xzf"),
                                        (f"sudo gzip -dc | {tar_command} -xf - -C {shlex.quote(remote_dir)}", "gzip pipe"),
                                    ]
                                else:
                                    strategies = [
                                        (f"{tar_command} -xf - -C {shlex.quote(remote_dir)}", "tar -xf")
                                    ]

                                last_err = ""
                                success = False
                                for cmd_str, label in strategies:
                                    try:
                                        stdin, stdout, stderr = ssh.exec_command(cmd_str)
                                        f = tar_ref.extractfile(matched_member)
                                        if not f:
                                            raise Exception(f"Não foi possível extrair {matched_member.name} de {archive_path}")
                                        _pipe_chunks_to_stdin(f.read, stdin.channel)
                                        exit_status = stdout.channel.recv_exit_status()
                                        if exit_status == 0:
                                            success = True
                                            break
                                        else:
                                            last_err = stderr.read().decode('utf-8', errors='ignore').strip()
                                            log_and_flush(f"Aviso: Método de extração '{label}' falhou ({last_err}). Tentando alternativa...")
                                    except Exception as e_strat:
                                        last_err = str(e_strat)

                                if not success:
                                    log_and_flush("Executando stream com descompressão on-the-fly local no worker...", pct=35)
                                    stdin, stdout, stderr = ssh.exec_command(f"{tar_command} -xf - -C {shlex.quote(remote_dir)}")
                                    f = tar_ref.extractfile(matched_member)
                                    _decompress_and_stream(f, is_zstd, is_gz, stdin.channel)

                                    if stdout.channel.recv_exit_status() != 0:
                                        raise Exception(f"{error_msg_prefix}: {stderr.read().decode('utf-8', errors='ignore')}")
                        else:
                            raise Exception("Formato de arquivo não suportado para extração on-the-fly.")

                    # 3. Transferir e Extrair BASE via Stream SSH
                    if stream_from_archive and original_archive_path:
                        log_and_flush(f"Enviando e extraindo base.tar diretamente do arquivo {os.path.basename(original_archive_path)} via stream SSH on-the-fly...", pct=30)
                        stream_inner_file_to_ssh(original_archive_path, ["base.tar.zst", "base.tar.zstd", "base.tar.gz", "base.tgz", "base.tar"], stdin, "sudo tar", remote_data_dir, "Erro ao extrair base.tar via stream")
                    elif os.path.exists(os.path.join(backup_filepath, "PG_VERSION")):
                        # Diretório PGDATA já consolidado (ex: pg_combinebackup)
                        log_and_flush("Enviando cluster PostgreSQL consolidado via stream acelerado para o destino...", pct=30)

                        tar_excludes_list = ['--exclude=pg_wal/*', '--exclude=*.tar', '--exclude=*.tar.gz', '--exclude=*.tar.zst', '--exclude=*.tar.zstd']
                        total_cluster_bytes = _manifest_total_size(backup_filepath)

                        # Capacidades do destino (zstd para compressão em trânsito, bash para pipefail)
                        try:
                            _, caps_out, _ = ssh.exec_command("command -v zstd >/dev/null 2>&1 && echo HAS_ZSTD; command -v bash >/dev/null 2>&1 && echo HAS_BASH; true")
                            remote_caps = caps_out.read().decode('utf-8', errors='ignore')
                        except Exception:
                            remote_caps = ""
                        use_zstd_transit = ('HAS_ZSTD' in remote_caps) and bool(shutil.which('zstd'))
                        remote_extract_inner = f"sudo tar -xf - -C {shlex.quote(remote_data_dir)}"
                        if use_zstd_transit:
                            remote_extract_inner = f"zstd -dc | {remote_extract_inner}"
                            if 'HAS_BASH' in remote_caps:
                                remote_extract_inner = f"bash -o pipefail -c {shlex.quote(remote_extract_inner)}"

                        log_and_flush(
                            f"Volume estimado (backup_manifest): {_fmt_bytes(total_cluster_bytes) if total_cluster_bytes else 'desconhecido'} | "
                            f"Compressão zstd em trânsito: {'SIM' if use_zstd_transit else 'NÃO (zstd ausente no worker ou no destino)'}"
                        )

                        stream_success = False
                        temp_key_file = None
                        # 1. OpenSSH nativo (cifra com AES-NI, muito mais rápido que o paramiko em Python)
                        try:
                            native_ok = bool(shutil.which("ssh"))
                            native_env = None
                            if not native_ok:
                                log_and_flush("Aviso: cliente OpenSSH ('ssh') não instalado no worker. Usando paramiko (bem mais lento). Instale 'openssh-client' e 'sshpass' na imagem.")
                            if native_ok:
                                ssh_cmd_prefix = [
                                    "ssh",
                                    "-o", "StrictHostKeyChecking=no",
                                    "-o", "UserKnownHostsFile=/dev/null",
                                    "-o", "Compression=no",
                                    "-o", "TCPKeepAlive=yes",
                                    "-o", "ServerAliveInterval=30",
                                    "-o", "ServerAliveCountMax=10",
                                    "-c", "aes128-gcm@openssh.com,chacha20-poly1305@openssh.com,aes128-ctr",
                                    "-T",
                                    "-p", str(server.ssh_port or 22)
                                ]

                                if ssh_key_content:
                                    import tempfile
                                    temp_key = tempfile.NamedTemporaryFile(mode='w', delete=False)
                                    temp_key.write(ssh_key_content.strip() + '\n')
                                    temp_key.close()
                                    try:
                                        os.chmod(temp_key.name, 0o600)
                                    except Exception:
                                        pass
                                    temp_key_file = temp_key.name
                                    ssh_cmd_prefix.extend(["-i", temp_key_file, "-o", "BatchMode=yes"])
                                elif server.ssh_password and shutil.which("sshpass"):
                                    # Senha via variável de ambiente (não aparece no 'ps')
                                    native_env = dict(os.environ, SSHPASS=server.get_ssh_password())
                                    ssh_cmd_prefix = ["sshpass", "-e"] + ssh_cmd_prefix
                                else:
                                    native_ok = False
                                    log_and_flush("Aviso: sem chave SSH e sem 'sshpass' no worker; OpenSSH nativo indisponível. Usando paramiko (bem mais lento).")

                            if native_ok:
                                log_and_flush("Transferindo cluster usando OpenSSH nativo acelerado (AES-NI)...")
                                try:
                                    _stream_directory_to_remote(
                                        backup_filepath, tar_excludes_list, remote_extract_inner, log_and_flush,
                                        native_cmd=ssh_cmd_prefix + [f"{server.ssh_user}@{server.host}"],
                                        native_env=native_env, use_zstd=use_zstd_transit, total_bytes=total_cluster_bytes
                                    )
                                    stream_success = True
                                except StreamTransferError as e_nat:
                                    # Só cai para o paramiko se falhou logo no início (auth/conexão).
                                    # Depois de enviar volume relevante, repetir levaria horas: aborta com a causa.
                                    if e_nat.bytes_sent > 64 * 1024 * 1024:
                                        raise
                                    log_and_flush(f"Aviso OpenSSH nativo: {e_nat}. Alternando para stream interno (paramiko)...")
                        finally:
                            if temp_key_file and os.path.exists(temp_key_file):
                                try:
                                    os.remove(temp_key_file)
                                except Exception:
                                    pass

                        # 2. Fallback via Paramiko
                        if not stream_success:
                            log_and_flush("Transferindo cluster via paramiko (stream interno)...")
                            _stream_directory_to_remote(
                                backup_filepath, tar_excludes_list, remote_extract_inner, log_and_flush,
                                ssh=ssh, use_zstd=use_zstd_transit, total_bytes=total_cluster_bytes
                            )
                    else:
                        base_tar_local = None
                        for cand in ["base.tar.zst", "base.tar.zstd", "base.tar.gz", "base.tgz", "base.tar"]:
                            cand_p = os.path.join(backup_filepath, cand)
                            if os.path.exists(cand_p):
                                base_tar_local = cand_p
                                break
                        if not base_tar_local:
                            raise Exception(f"base.tar (.zst/.gz) não encontrado em {backup_filepath}.")
                        
                        log_and_flush(f"Enviando e extraindo {os.path.basename(base_tar_local)} via stream SSH on-the-fly para o destino...", pct=30)
                        if base_tar_local.endswith(('.zst', '.zstd')):
                            tar_flag = "--zstd -xf"
                        elif base_tar_local.endswith(('.gz', '.tgz')):
                            tar_flag = "-xzf"
                        else:
                            tar_flag = "-xf"
                        
                        stdin, stdout, stderr = ssh.exec_command(f"sudo tar {tar_flag} - -C {shlex.quote(remote_data_dir)}")
                        with open(base_tar_local, 'rb') as f:
                            while True:
                                chunk = f.read(4 * 1024 * 1024) # 4MB chunks
                                if not chunk: break
                                stdin.channel.sendall(chunk)
                        stdin.channel.shutdown_write()
                        
                        if stdout.channel.recv_exit_status() != 0:
                            raise Exception(f"Erro ao extrair base.tar via stream: {stderr.read().decode()}")

                    # --- Extrair Tablespaces via Stream SSH com Recriação Automática ---
                    ts_files_to_stream = []
                    if stream_from_archive and original_archive_path:
                        import zipfile
                        if original_archive_path.lower().endswith('.zip'):
                            with zipfile.ZipFile(original_archive_path, 'r') as zip_ref:
                                ts_files_to_stream = [n for n in zip_ref.namelist() if re.match(r'^\d+\.tar(\.gz|\.zst|\.zstd)?$', os.path.basename(n))]
                    else:
                        ts_files_to_stream = [f for f in os.listdir(backup_filepath) if re.match(r'^\d+\.tar(\.gz|\.zst|\.zstd)?$', f)]
                    
                    for ts_file in ts_files_to_stream:
                        ts_base_name = os.path.basename(ts_file)
                        oid = ts_base_name.split('.')[0]
                        orig_ts_path = ""
                        
                        # 1. Tentar ler o link simbólico original com sudo (caso o base.tar o tenha criado)
                        symlink_source = f"{remote_data_dir}/pg_tblspc/{oid}"
                        readlink_cmd = f"sudo readlink {shlex.quote(symlink_source)}"
                        _, stdout_link, _ = ssh.exec_command(readlink_cmd)
                        orig_ts_path = stdout_link.read().decode().strip()
                        
                        # 2. Se vazio, verificar no arquivo tablespace_map gerado pelo pg_basebackup
                        if not orig_ts_path:
                            ts_map_cmd = f"sudo cat {shlex.quote(remote_data_dir + '/tablespace_map')} 2>/dev/null"
                            _, stdout_map, _ = ssh.exec_command(ts_map_cmd)
                            for line in stdout_map.read().decode().splitlines():
                                parts = line.strip().split(None, 1)
                                if len(parts) == 2 and parts[0] == oid:
                                    orig_ts_path = parts[1].strip()
                                    break
                        
                        # 3. Definir o diretório de destino da tablespace na estrutura padrão do PostgreSQL
                        # Padrão: {parent_dir}/tablespaces/{oid} (fora do PGDATA, na mesma partição do Postgres)
                        parent_data_dir = os.path.dirname(remote_data_dir.rstrip('/'))
                        standard_ts_dir = f"{parent_data_dir}/tablespaces/{oid}"
                        
                        # Se o caminho original existir no destino, pode ser reutilizado; senão usa a estrutura padrão
                        dest_ts_path = standard_ts_dir
                        if orig_ts_path:
                            test_cmd = f"if [ -d {shlex.quote(orig_ts_path)} ]; then echo 'EXISTS'; fi"
                            _, stdout_test, _ = ssh.exec_command(test_cmd)
                            if stdout_test.read().decode().strip() == 'EXISTS':
                                dest_ts_path = orig_ts_path

                        log_and_flush(f"Tablespace {oid} detectada. Destino configurado: {dest_ts_path} (Origem: {orig_ts_path or 'N/A'})...", pct=40)
                        
                        # Garante a criação do diretório e permissões corretas (0700 postgres:postgres)
                        run_ssh_checked(ssh, f"sudo mkdir -p {shlex.quote(dest_ts_path)}")
                        run_ssh_checked(ssh, f"sudo chown -R postgres:postgres {shlex.quote(dest_ts_path)}")
                        run_ssh_checked(ssh, f"sudo chmod 700 {shlex.quote(dest_ts_path)}")
                        
                        # Garante a criação/atualização do link simbólico pg_tblspc/{oid} -> dest_ts_path
                        tblspc_dir = f"{remote_data_dir}/pg_tblspc"
                        run_ssh_checked(ssh, f"sudo mkdir -p {shlex.quote(tblspc_dir)}")
                        run_ssh_checked(ssh, f"sudo rm -f {shlex.quote(symlink_source)}")
                        run_ssh_checked(ssh, f"sudo ln -s {shlex.quote(dest_ts_path)} {shlex.quote(symlink_source)}")
                        run_ssh_checked(ssh, f"sudo chown -h postgres:postgres {shlex.quote(symlink_source)}")
                        
                        # Extrai o conteúdo da tablespace
                        log_and_flush(f"Enviando e extraindo tablespace {oid} ({ts_base_name}) para {dest_ts_path} via stream...", pct=42)
                        if stream_from_archive and original_archive_path:
                            stream_inner_file_to_ssh(original_archive_path, [ts_file], None, "sudo tar", dest_ts_path, f"Erro ao extrair tablespace {oid} via stream")
                        else:
                            ts_path_local = os.path.join(backup_filepath, ts_file)
                            if ts_file.endswith(('.zst', '.zstd')):
                                tar_flag_ts = "--zstd -xf"
                            elif ts_file.endswith(".gz"):
                                tar_flag_ts = "-xzf"
                            else:
                                tar_flag_ts = "-xf"
                            stdin_ts, stdout_ts, stderr_ts = ssh.exec_command(f"sudo tar {tar_flag_ts} - -C {shlex.quote(dest_ts_path)}")
                            with open(ts_path_local, 'rb') as f:
                                while True:
                                    chunk = f.read(4 * 1024 * 1024)
                                    if not chunk: break
                                    stdin_ts.channel.sendall(chunk)
                            stdin_ts.channel.shutdown_write()
                            if stdout_ts.channel.recv_exit_status() != 0:
                                raise Exception(f"Erro ao extrair tablespace {oid}: {stderr_ts.read().decode()}")
                        
                        run_ssh_checked(ssh, f"sudo chown -R postgres:postgres {shlex.quote(dest_ts_path)}")
                        run_ssh_checked(ssh, f"sudo chmod 700 {shlex.quote(dest_ts_path)}")
                        
                        restored_tablespaces_summary.append({
                            'oid': oid,
                            'orig_path': orig_ts_path or '(não identificado na origem)',
                            'dest_path': dest_ts_path,
                            'symlink': symlink_source
                        })
                        log_and_flush(f"Tablespace {oid} restaurada com sucesso! Link simbólico: {symlink_source} -> {dest_ts_path}", pct=45)
                    
                    # --- Correção Automática de Tablespaces em pg_tblspc (Garante apenas Symlinks e nunca pastas físicas) ---
                    # Executa integralmente dentro de sudo bash -c para permitir leitura de PGDATA 0700
                    # e limpa destino antigo antes do mv para evitar diretórios aninhados ou WARNING de diretório físico.
                    q_data_dir = shlex.quote(remote_data_dir)
                    fix_tblspc_cmd = (
                        f"sudo bash -c '"
                        f"DATA_DIR={q_data_dir}; "
                        f"PARENT_DIR=$(dirname \"$DATA_DIR\"); "
                        f"mkdir -p \"$PARENT_DIR/tablespaces\"; "
                        f"chown postgres:postgres \"$PARENT_DIR/tablespaces\"; "
                        f"if [ -d \"$DATA_DIR/pg_tblspc\" ]; then "
                        f"  shopt -s nullglob; "
                        f"  for item in \"$DATA_DIR/pg_tblspc\"/*; do "
                        f"    if [ -d \"$item\" ] && [ ! -L \"$item\" ]; then "
                        f"      oid=$(basename \"$item\"); "
                        f"      rm -rf \"$PARENT_DIR/tablespaces/$oid\"; "
                        f"      mv \"$item\" \"$PARENT_DIR/tablespaces/$oid\"; "
                        f"      ln -s \"$PARENT_DIR/tablespaces/$oid\" \"$item\"; "
                        f"      chown -h postgres:postgres \"$item\"; "
                        f"      chown -R postgres:postgres \"$PARENT_DIR/tablespaces/$oid\"; "
                        f"      chmod 700 \"$PARENT_DIR/tablespaces/$oid\"; "
                        f"    fi; "
                        f"  done; "
                        f"fi'"
                    )
                    run_ssh_checked(ssh, fix_tblspc_cmd)

                    # Remove o tablespace_map para evitar que o PostgreSQL tente recriar links com caminhos quebrados da origem
                    run_ssh_checked(ssh, f"sudo rm -f {shlex.quote(remote_data_dir + '/tablespace_map')}")
                    # 4. Transferir e Extrair WALs (pg_wal.tar) via Stream SSH
                    wal_dir_remote = os.path.join(remote_data_dir, "pg_wal")
                    run_ssh_checked(ssh, f"sudo mkdir -p {shlex.quote(wal_dir_remote)}")
                    run_ssh_checked(ssh, f"sudo chown -R postgres:postgres {shlex.quote(wal_dir_remote)}")
                    run_ssh_checked(ssh, f"sudo chmod 700 {shlex.quote(wal_dir_remote)}")

                    if stream_from_archive and original_archive_path:
                        log_and_flush(f"Enviando e extraindo pg_wal.tar diretamente do arquivo {os.path.basename(original_archive_path)} via stream SSH on-the-fly...", pct=50)
                        try:
                            stream_inner_file_to_ssh(original_archive_path, ["pg_wal.tar.zst", "pg_wal.tar.zstd", "pg_wal.tar.gz", "pg_wal.tgz", "pg_wal.tar"], stdin, "sudo tar", wal_dir_remote, "Erro ao extrair pg_wal.tar via stream")
                        except Exception as e:
                            if "não encontrado no arquivo" in str(e):
                                raise Exception("Arquivo de WALs (pg_wal.tar) não encontrado no backup físico original. O backup pode estar incompleto.")
                            raise e
                    else:
                        wal_tar_local = None
                        for cand in ["pg_wal.tar.zst", "pg_wal.tar.zstd", "pg_wal.tar.gz", "pg_wal.tgz", "pg_wal.tar"]:
                            cand_p = os.path.join(backup_filepath, cand)
                            if os.path.exists(cand_p):
                                wal_tar_local = cand_p
                                break
                        
                        # Validação: Garante que os WALs existem para um restore físico consistente
                        if not wal_tar_local or not os.path.exists(wal_tar_local):
                            raise Exception("Arquivo de WALs (pg_wal.tar) não encontrado no backup físico. O backup pode estar incompleto ou corrompido.")
                        
                        log_and_flush(f"Enviando e extraindo {os.path.basename(wal_tar_local)} via stream SSH on-the-fly para o destino...", pct=50)
                        if wal_tar_local.endswith(('.zst', '.zstd')):
                            tar_flag_wal = "--zstd -xf"
                        elif wal_tar_local.endswith(('.gz', '.tgz')):
                            tar_flag_wal = "-xzf"
                        else:
                            tar_flag_wal = "-xf"
                        
                        # Obs.: as flags já incluem o hífen (antes gerava 'sudo tar ---zstd -xf', comando inválido)
                        stdin, stdout, stderr = ssh.exec_command(f"sudo tar {tar_flag_wal} - -C {shlex.quote(wal_dir_remote)}")
                        with open(wal_tar_local, 'rb') as f:
                            while True:
                                chunk = f.read(4 * 1024 * 1024)
                                if not chunk: break
                                stdin.channel.sendall(chunk)
                        stdin.channel.shutdown_write()
                        
                        if stdout.channel.recv_exit_status() != 0:
                            raise Exception(f"Erro ao extrair pg_wal.tar via stream: {stderr.read().decode()}")
                    
                    # Garante propriedade recursiva após extração
                    run_ssh_checked(ssh, f"sudo chown -R postgres:postgres {shlex.quote(wal_dir_remote)}")
                else:
                    log_and_flush("Pulando extração da base e do pg_wal base (skip_base_extraction=True). O diretório remoto permanecerá intacto.", pct=65)
                
                # 5. Configurar permissões e Recovery
                log_and_flush("Configurando permissões e recovery...", pct=65)
                run_ssh_checked(ssh, f"sudo chown -R postgres:postgres {shlex.quote(remote_data_dir)}")
                run_ssh_checked(ssh, f"sudo chmod 700 {shlex.quote(remote_data_dir)}")
                
                # Cria recovery.signal
                run_ssh_checked(ssh, f"sudo touch {shlex.quote(remote_data_dir)}/recovery.signal")
                run_ssh_checked(ssh, f"sudo chown postgres:postgres {shlex.quote(remote_data_dir)}/recovery.signal")
                
                # Define o comando de restore: usa o configurado no servidor ou 'false' como fallback
                restore_cmd = server.wal_restore_command or 'false'
                
                # --- LINKED WAL RESTORE LOGIC (REMOTE AUTOMATED CHAIN) ---
                skip_strict_target_time = False
                wal_backups = []
                should_link_wals = bool(target_time or kwargs.get('apply_wals') or kwargs.get('wal_backup_id'))
                if not should_link_wals and backup_obj and backup_obj.mode in ['physical', 'full', 'diff', 'incr']:
                    # Se não informou target_time, mas temos backup físico, verifica se existem WALs arquivados
                    source_s_id = source_server_id or backup_obj.server_id
                    has_wal_archive = Backup.query.filter(
                        Backup.server_id == source_s_id,
                        Backup.mode == 'wal',
                        Backup.status == 'Success',
                        Backup.created_at >= (backup_obj.created_at - timedelta(hours=1))
                    ).first()
                    if has_wal_archive and kwargs.get('apply_wals', True):
                        should_link_wals = True
                        skip_strict_target_time = True

                if should_link_wals and backup_obj and backup_obj.mode in ['physical', 'full', 'diff', 'incr']:
                    log_and_flush(f"\n--- INICIANDO BUSCA AUTOMÁTICA DA CADEIA DE WALS ---")
                    
                    target_dt = dt.now()
                    target_display_dt = get_local_datetime(target_dt) or target_dt
                    
                    if target_time and str(target_time).lower() not in ['latest', 'current', 'ultimo', 'todos']:
                        try:
                            # Tenta parse com fuso horário ISO 8601 (ex: '2026-10-13 21:20:17+00' ou '2026-10-13T18:20:17-03:00')
                            clean_target_str = str(target_time).replace(' ', 'T')
                            target_dt_raw = dt.fromisoformat(clean_target_str)
                            if target_dt_raw.tzinfo is not None:
                                target_dt_local = get_local_datetime(target_dt_raw)
                                # Para consultas no banco de dados (Naive UTC compatível com created_at):
                                target_dt = target_dt_raw.astimezone(timezone.utc).replace(tzinfo=None)
                                target_display_dt = target_dt_local
                            else:
                                tz_name = get_config('system_timezone', 'America/Sao_Paulo')
                                try:
                                    from zoneinfo import ZoneInfo
                                except ImportError:
                                    from dateutil.tz import gettz as ZoneInfo
                                local_tz = ZoneInfo(tz_name)
                                target_dt_aware = target_dt_raw.replace(tzinfo=local_tz)
                                target_dt_local = target_dt_aware
                                # Para consultas no banco de dados (onde created_at está gravado em Naive UTC):
                                target_dt = target_dt_aware.astimezone(timezone.utc).replace(tzinfo=None)
                                target_display_dt = target_dt_local
                        except Exception:
                            try:
                                target_dt_raw = dt.strptime(str(target_time)[:19].replace('T', ' '), '%Y-%m-%d %H:%M:%S')
                            except ValueError:
                                try:
                                    target_dt_raw = dt.strptime(str(target_time)[:16].replace(' ', 'T'), '%Y-%m-%dT%H:%M')
                                except ValueError:
                                    target_dt_raw = dt.now()
                            tz_name = get_config('system_timezone', 'America/Sao_Paulo')
                            try:
                                from zoneinfo import ZoneInfo
                            except ImportError:
                                from dateutil.tz import gettz as ZoneInfo
                            local_tz = ZoneInfo(tz_name)
                            target_dt_aware = target_dt_raw.replace(tzinfo=local_tz)
                            target_dt = target_dt_aware.astimezone(timezone.utc).replace(tzinfo=None)
                            target_display_dt = target_dt_aware
                    else:
                        skip_strict_target_time = True
                    
                    # --- AJUSTE NA DEFINIÇÃO DA DATA BASE DOS WALS ---
                    # Para backups combinados (FULL ou DIFF/INCR via pg_combinebackup), o ponto de partida é o próprio backup_obj restaurado.
                    chain_root_date = backup_obj.created_at if backup_obj else dt.now()
                    
                    # Formata datas para log no fuso horário local configurado (ex: America/Sao_Paulo)
                    chain_root_local = get_local_datetime(chain_root_date)
                    chain_root_str = chain_root_local.strftime('%Y-%m-%d %H:%M:%S') if chain_root_local else str(chain_root_date)
                    
                    target_display_str = target_display_dt.strftime('%Y-%m-%d %H:%M:%S') if target_display_dt else str(target_dt)
                    log_and_flush(f"Buscando pacotes de WAL para cobrir o período de {chain_root_str} até {target_display_str}...")
                    
                    source_s_id = source_server_id or (backup_obj.server_id if backup_obj else server_id)
                    
                    # Filtro de janela de tempo: a partir do início do backup base até o target_time com margem de segurança
                    wal_window_start = chain_root_date - timedelta(hours=2)
                    wal_window_end = max(target_dt, chain_root_date) + timedelta(hours=2)
                    
                    wal_backups = Backup.query.filter(
                        Backup.server_id == source_s_id,
                        Backup.mode == 'wal',
                        Backup.status == 'Success',
                        Backup.created_at >= wal_window_start,
                        Backup.created_at <= wal_window_end
                    ).order_by(Backup.created_at.asc()).all()
                    
                    log_and_flush(f"Seleção de WALs: {len(wal_backups)} pacote(s) encontrado(s) no intervalo relevante.")
                    
                    # Se o usuário mandou um wal_backup_id específico, garante que está incluído
                    manual_wal_id = kwargs.get('wal_backup_id')
                    if manual_wal_id:
                        manual_wal = Backup.query.get(manual_wal_id)
                        if manual_wal and manual_wal not in wal_backups:
                            wal_backups.append(manual_wal)
                            log_and_flush(f"Incluído pacote WAL selecionado manualmente: {manual_wal.filename}")
                            
                    if not wal_backups:
                        log_and_flush("AVISO: Nenhum pacote WAL intermediário encontrado no banco de dados para esse intervalo.")
                    else:
                        def _wal_to_seg(name):
                            try:
                                tli = int(name[0:8], 16)
                                log = int(name[8:16], 16)
                                seg = int(name[16:24], 16)
                                return tli, (log * 256) + seg
                            except Exception:
                                return None, None

                        # Ordena e valida continuidade antes de transferir
                        wal_backups.sort(key=lambda x: x.first_lsn or x.created_at.strftime('%Y%m%d%H%M%S'))
                        
                        # Verifica se há descontinuidade evidente entre o final da base e o início dos WALs
                        base_last_lsn = (backup_obj.last_lsn or '').strip() if backup_obj else ''
                        first_wal_lsn = (wal_backups[0].first_lsn or '').strip() if wal_backups else ''
                        if len(base_last_lsn) == 24 and len(first_wal_lsn) == 24:
                            tli_b, seg_b = _wal_to_seg(base_last_lsn)
                            tli_w, seg_w = _wal_to_seg(first_wal_lsn)
                            if tli_b and tli_w and tli_b == tli_w and seg_w > seg_b + 1:
                                log_and_flush(f"[ALERTA DE GAP PRÉ-RESTORE] O backup base terminou no WAL {base_last_lsn} e os pacotes WAL começam em {first_wal_lsn} (lacuna de {seg_w - seg_b - 1} segmento(s)).")
                                log_and_flush("Para restaurar com sucesso até o ponto do backup, execute o restore sem preencher o campo 'Target Time (PITR)'.")
                                raise Exception(f"Gap detectado na cadeia de WALs: Falta sequência entre {base_last_lsn} e {first_wal_lsn}. Impossível prosseguir com PITR.")

                        latest_wal_obj = wal_backups[-1] if wal_backups else None
                        if latest_wal_obj and target_dt:
                            # Se o target_dt cobrir ou ultrapassar o último WAL disponível:
                            # O usuário deseja restaurar o máximo possível de dados.
                            # Para evitar o erro fatal 'recovery ended before configured recovery target was reached',
                            # NÃO gravamos recovery_target_time no postgresql.auto.conf.
                            # O PostgreSQL consumirá 100% dos WALs disponíveis e fará promote de forma nativa e segura ao esgotar o archive.
                            if target_dt >= (latest_wal_obj.created_at - timedelta(minutes=5)) or not target_time or str(target_time).lower() in ['latest', 'current', 'ultimo', 'todos']:
                                skip_strict_target_time = True
                                log_and_flush(f"🎯 Modo 'Último Log' Ativado: O alvo cobre a cadeia completa de WALs (até {latest_wal_obj.filename}).")
                                log_and_flush("   Todos os WALs serão aplicados até o fim sem travar em recovery_target_time restritivo, garantindo subida 100% limpa.")

                        log_and_flush(f"{len(wal_backups)} pacotes de WAL encontrados para compor a cadeia.")
                        
                        remote_wal_dir = custom_wal_path if custom_wal_path else (server.wal_archive_path if (server and server.wal_archive_path) else f"{remote_data_dir}/pg_wal/wal_archive")
                        ssh.exec_command(f"sudo mkdir -p {remote_wal_dir} && sudo chown $USER {remote_wal_dir}")
                        
                        base_backup_dir = get_config('local_backup_path', '/app/backups')
                        remote_has_zstd = _check_remote_has_zstd(ssh) if any(
                            _is_tar_zst_filename(wb.filename) for wb in wal_backups
                        ) else None

                        for w_idx, w_backup in enumerate(wal_backups, 1):
                            wal_file = os.path.join(base_backup_dir, w_backup.destination_path or '', w_backup.filename)
                            
                            if not os.path.exists(wal_file) and w_backup.cloud_storage:
                                log_and_flush(f"Baixando pacote WAL {w_idx}/{len(wal_backups)} da nuvem: {w_backup.filename}...")
                                wal_file = download_backup_from_cloud(w_backup, os.path.join(base_backup_dir, 'migration_temp', 'temp_restores'))
                                
                            if not os.path.exists(wal_file):
                                log_and_flush(f"AVISO: Arquivo WAL '{wal_file}' não encontrado. Pulando...")
                                continue
                                
                            log_and_flush(f"Enviando pacote WAL {w_idx}/{len(wal_backups)} ({w_backup.filename})...")
                            _stream_wal_package_to_ssh(
                                ssh=ssh,
                                wal_file=wal_file,
                                filename=w_backup.filename,
                                remote_data_dir=remote_data_dir,
                                remote_wal_dir=remote_wal_dir,
                                task_id=task_id,
                                remote_has_zstd=remote_has_zstd,
                            )
                                
                        log_and_flush(f"Todos os pacotes WAL extraídos com sucesso em {remote_wal_dir}.", pct=80)
                        
                        # --- VALIDAÇÃO DE GAPS NA CADEIA DE WALS ---
                        log_and_flush("Validando integridade da cadeia de WALs extraídos...")
                        # Lista arquivos válidos (24 caracteres hexadecimais)
                        stdin_ls, stdout_ls, stderr_ls = ssh.exec_command(f"find {remote_wal_dir} -type f -name '????????????????????????' -exec basename {{}} \\;")
                        wal_files_raw = stdout_ls.read().decode().splitlines()
                        wal_files = [w.strip() for w in wal_files_raw if len(w.strip()) == 24]
                        
                        if not wal_files:
                            log_and_flush("AVISO: Nenhum arquivo WAL válido de 24 caracteres encontrado após extração.")
                        else:
                            def wal_to_seg(name):
                                try:
                                    tli = int(name[0:8], 16)
                                    log = int(name[8:16], 16)
                                    seg = int(name[16:24], 16)
                                    return tli, (log * 256) + seg
                                except ValueError:
                                    return None, None
                                    
                            sorted_wals = sorted(wal_files)
                            gap_idx = None
                            for i in range(len(sorted_wals) - 1):
                                tli1, seg1 = wal_to_seg(sorted_wals[i])
                                tli2, seg2 = wal_to_seg(sorted_wals[i+1])
                                if tli1 is not None and tli2 is not None and tli1 == tli2:
                                    if seg2 != seg1 + 1:
                                        log_and_flush(f"AVISO CRÍTICO: Gap detectado na cadeia de WALs! Falta sequência entre {sorted_wals[i]} e {sorted_wals[i+1]}")
                                        gap_idx = i
                                        break
                            
                            if gap_idx is not None:
                                valid_wals = sorted_wals[:gap_idx+1]
                                orphaned_wals = sorted_wals[gap_idx+1:]
                                log_and_flush(f"Ajuste automático de PITR: O PostgreSQL fará o recovery contínuo até o WAL consistente {valid_wals[-1]}.")
                                log_and_flush(f"Removendo {len(orphaned_wals)} arquivos WAL desconexos posteriores ao gap do diretório de recovery para permitir que o PostgreSQL finalize e suba o cluster...")
                                for ow in orphaned_wals:
                                    ssh.exec_command(f"sudo rm -f {shlex.quote(remote_wal_dir)}/{shlex.quote(ow)}")
                                log_and_flush(f"Cadeia ajustada com sucesso: {valid_wals[0]} → {valid_wals[-1]} ({len(valid_wals)} WALs prontos para aplicação).")
                            else:
                                log_and_flush(f"Validação concluída: {len(sorted_wals)} arquivos WAL perfeitamente sequenciados.")
                        
                        # Ajustar permissões para o postgres poder ler a pasta
                        run_ssh_checked(ssh, f"sudo chown -R postgres:postgres {shlex.quote(remote_wal_dir)}")
                        run_ssh_checked(ssh, f"sudo chmod -R 755 {shlex.quote(remote_wal_dir)}")
                    
                    # Se o backup era um diretório zipado, os arquivos podem estar dentro de um subdiretório
                    # O comando find acha o arquivo e copia.
                    # Mas o mais simples é buscar recursivamente: find {remote_wal_dir} -name '%f' -exec cp {{}} %p \\;
                    # Garante que o diretório de destino exista, mesmo se não enviamos WALs extras
                    remote_wal_dir_cmd = custom_wal_path if custom_wal_path else (server.wal_archive_path if (server and server.wal_archive_path) else f"{remote_data_dir}/pg_wal/wal_archive")
                    run_ssh_checked(ssh, f"sudo mkdir -p {shlex.quote(remote_wal_dir_cmd)}")
                    run_ssh_checked(ssh, f"sudo chown postgres:postgres {shlex.quote(remote_wal_dir_cmd)}")
                    run_ssh_checked(ssh, f"sudo chmod 755 {shlex.quote(remote_wal_dir_cmd)}")
                    
                    # Comando de restore padrão do PostgreSQL (copia o WAL arquivado diretamente para o pg_wal)
                    restore_cmd = f"cp {remote_wal_dir_cmd}/%f %p 2>/dev/null"
                    log_and_flush(f"Estratégia PITR Automática: Usando WALs vinculados. Comando: {restore_cmd}")
                
                elif restore_cmd != 'false':
                    log_and_flush(f"Estratégia PITR: Usando comando externo para buscar WALs: {restore_cmd}")
                else:
                    log_and_flush("Estratégia PITR: Usando apenas WALs contidos no backup (restore_command='false').")
                    if target_time:
                        log_and_flush("AVISO: Se o horário alvo estiver além do fim do backup, o restore irá parar no último WAL disponível.")

                # Configura postgresql.auto.conf remoto com parâmetros PITR e restore_command obrigatório
                config_lines = [
                    "",
                    "# --- CONFIGURAÇÃO DE RESTORE E RECOVERY AUTOMÁTICO (DR) ---",
                    f"restore_command = '{restore_cmd}'",  # Usa comando personalizado ou 'false'
                    "recovery_target_timeline = 'latest'", # Segue a timeline mais recente
                    "archive_mode = 'off'",               # Desativa arquivamento no ambiente restaurado
                    "allow_in_place_tablespaces = 'on'",   # Permite tablespaces em recovery sem PANIC
                    "max_wal_size = '16GB'",               # Reduz checkpoints durante o replay de WAL
                    "checkpoint_timeout = '30min'"        # Minimiza I/O concorrente de checkpoints em recovery
                ]
                
                if target_time and not skip_strict_target_time:
                    clean_time = target_display_dt.strftime('%Y-%m-%d %H:%M:%S-03') if target_display_dt else str(target_time).replace('T', ' ')
                    config_lines.append(f"recovery_target_time = '{clean_time}'")
                    config_lines.append("recovery_target_inclusive = 'true'")
                    config_lines.append(f"recovery_target_action = '{target_action}'")
                    log_and_flush(f"PITR Configurado para data específica: {clean_time} (Inclusive: true, Ação: {target_action})")
                else:
                    config_lines.append(f"recovery_target_action = '{target_action}'")
                    if skip_strict_target_time and wal_backups:
                        log_and_flush(f"PITR Modo Seguro (Último Log): Aplicando todos os {len(wal_backups)} WALs até o fim do archive com promoção automática.")
                    else:
                        log_and_flush("Restore configurado para o fim do backup (sem target time).")
                

                
                # 1. Limpar parâmetros da origem que quebram o destino (como replicação ou caminhos fixos)
                sanitize_conf_cmd = (
                    f"sudo sed -i -E '/^(primary_conninfo|primary_slot_name|archive_mode|archive_command|restore_command|recovery_target.*)/d' "
                    f"{remote_data_dir}/postgresql.auto.conf"
                )
                run_ssh_checked(ssh, sanitize_conf_cmd)
                
                # Usa cat << 'EOF' para escrever no arquivo remoto de forma segura sem avaliar variáveis ou comandos
                config_content = "\n".join(config_lines)
                cmd_append = f"cat << 'EOF' | sudo tee -a {remote_data_dir}/postgresql.auto.conf\n{config_content}\nEOF"
                ssh.exec_command(cmd_append)
                run_ssh_checked(ssh, f"sudo chown postgres:postgres {shlex.quote(remote_data_dir)}/postgresql.auto.conf")

                # Sanitização preventiva de shared_preload_libraries (ex: pg_cron ausente no destino)
                _sanitize_remote_preload_libraries(ssh, remote_data_dir, log_callback=log_and_flush)

                # 6. Iniciar serviço (usando --no-block para evitar timeout do systemd durante restores longos)
                log_and_flush("Iniciar serviço PostgreSQL (modo assíncrono para PITR)...", pct=85)
                pg_start_cmd = "PG_SERVICE=$(sudo systemctl list-units --type=service --all | grep -Eo 'postgresql(-[0-9]+)?\\.service' | head -n 1); if [ -n \"$PG_SERVICE\" ]; then sudo systemctl start --no-block $PG_SERVICE; else sudo systemctl start postgresql || sudo service postgresql start; fi"
                stdin, stdout, stderr = ssh.exec_command(pg_start_cmd)
                if stdout.channel.recv_exit_status() != 0:
                    raise Exception(f"Falha ao iniciar PostgreSQL: {stderr.read().decode()}")
                
                # Polling: Acompanha o progresso real da aplicação dos WALs lendo o log do PostgreSQL no destino
                log_and_flush("Monitorando a aplicação dos WALs no servidor de destino em tempo real...")
                max_retries = 720   # 2 horas (10s * 720)
                retry_count = 0
                recovery_finished = False

                # Conta total de WALs no diretório de archive para calcular progresso
                total_wals = 0
                try:
                    _, stdout_cnt, _ = ssh.exec_command(
                        f"find {remote_wal_dir} -type f -name '????????????????????????' 2>/dev/null | wc -l"
                    )
                    total_wals = int(stdout_cnt.read().decode().strip() or 0)
                    if total_wals:
                        log_and_flush(f"Total de arquivos WAL disponíveis para aplicação: {total_wals}")
                except Exception:
                    pass

                # Detecta o caminho do log do PostgreSQL no destino
                pg_log_path_cmd = (
                    "sudo -u postgres psql -t -c \"SHOW log_directory\" 2>/dev/null | tr -d ' ' | head -1"
                )
                _, stdout_logdir, _ = ssh.exec_command(pg_log_path_cmd)
                pg_log_dir = stdout_logdir.read().decode().strip()
                if not pg_log_dir or pg_log_dir == 'pg_log' or not pg_log_dir.startswith('/'):
                    # Tenta detectar via PGDATA
                    pg_log_dir = f"{remote_data_dir}/log"

                t_start_recovery = time.time()
                last_wal_seen = None
                last_wal_count = 0
                last_log_time = None
                consecutive_no_progress = 0
                logged_errors = set()
                auto_removed_preload_libs = set()

                while retry_count < max_retries:
                    # 1. Verifica se o serviço falhou
                    check_fail_cmd = "PG_SERVICE=$(sudo systemctl list-units --type=service --all | grep -Eo 'postgresql(-[0-9]+)?\\.service' | head -n 1); if [ -n \"$PG_SERVICE\" ]; then sudo systemctl is-failed $PG_SERVICE; fi"
                    _, stdout_fail, _ = ssh.exec_command(check_fail_cmd)
                    if stdout_fail.read().decode().strip() == "failed":
                        check_recent_logs_cmd = (
                            "PG_SERVICE=$(sudo systemctl list-units --type=service --all | grep -Eo 'postgresql(-[0-9]+)?\\.service' | head -n 1); "
                            f"(if [ -n \"$PG_SERVICE\" ]; then sudo journalctl -u $PG_SERVICE -n 50 --no-pager 2>/dev/null; fi; "
                            f"sudo tail -n 50 {pg_log_dir}/$(sudo ls -t {pg_log_dir}/ 2>/dev/null | head -1) 2>/dev/null)"
                        )
                        _, stdout_recent_err, _ = ssh.exec_command(check_recent_logs_cmd)
                        recent_err_text = stdout_recent_err.read().decode(errors='ignore')

                        has_target_err = bool(re.search(
                            r'recovery ended before configured recovery target was reached|requested recovery stop point is before consistent recovery point',
                            recent_err_text
                        ))
                        missing_lib_fail = _extract_missing_preload_library(recent_err_text)

                        if missing_lib_fail and missing_lib_fail not in auto_removed_preload_libs:
                            auto_removed_preload_libs.add(missing_lib_fail)
                            log_and_flush(f"⚠️ AVISO BOOT POSTGRES: Biblioteca '{missing_lib_fail}' configurada em shared_preload_libraries não existe no servidor de destino.")
                            _remove_missing_preload_library_remote(ssh, remote_data_dir, missing_lib_fail, log_callback=log_and_flush)
                            time.sleep(5)
                            continue
                        elif has_target_err:
                            log_and_flush("AVISO PITR: O horário alvo solicitado é inválido ou ultrapassa a última transação gravada nos WALs arquivados.")
                            log_and_flush("Auto-recuperação: Removendo recovery_target_time e recovery_target_inclusive do postgresql.auto.conf e promovendo o cluster até a última transação consistente disponível...")
                            fix_target_cmd = (
                                f"sudo sed -i -E '/^recovery_target_(time|inclusive)/d' {shlex.quote(remote_data_dir)}/postgresql.auto.conf && "
                                "PG_SERVICE=$(sudo systemctl list-units --type=service --all | grep -Eo 'postgresql(-[0-9]+)?\\.service' | head -n 1); "
                                "if [ -n \"$PG_SERVICE\" ]; then sudo systemctl reset-failed $PG_SERVICE && sudo systemctl start --no-block $PG_SERVICE; else sudo service postgresql restart; fi"
                            )
                            run_ssh_checked(ssh, fix_target_cmd)
                            target_time = None
                            time.sleep(5)
                            continue
                        else:
                            raise Exception("O serviço PostgreSQL falhou durante a inicialização (verifique os logs do SO ou do Postgres para detalhes da falha no WAL).")

                    # 2. Coleta progresso real do log do PostgreSQL (a cada iteração)
                    try:
                        # Lê as últimas linhas do log do Postgres via journalctl e arquivo de log combinados
                        log_tail_cmd = (
                            "PG_SERVICE=$(sudo systemctl list-units --type=service --all | grep -Eo 'postgresql(-[0-9]+)?\\.service' | head -n 1); "
                            f"(if [ -n \"$PG_SERVICE\" ]; then sudo journalctl -u $PG_SERVICE -n 30 --no-pager 2>/dev/null; fi; "
                            f"sudo tail -n 30 {pg_log_dir}/$(sudo ls -t {pg_log_dir}/ 2>/dev/null | head -1) 2>/dev/null)"
                        )
                        _, stdout_log, _ = ssh.exec_command(log_tail_cmd)
                        pg_log_lines = stdout_log.read().decode(errors='ignore').splitlines()

                        # Extrai o último WAL restaurado do log
                        restored_wal = None
                        last_txn_time = None
                        fatal_lines = []
                        for line in reversed(pg_log_lines):
                            if 'restored log file' in line and not restored_wal:
                                import re as _re
                                m = _re.search(r'restored log file "([0-9A-Fa-f]{24})"', line)
                                if m:
                                    restored_wal = m.group(1)
                            if 'last completed transaction was at log time' in line and not last_txn_time:
                                import re as _re
                                m = _re.search(r'last completed transaction was at log time (.+)', line)
                                if m:
                                    last_txn_time = m.group(1).strip()
                            if any(kw in line for kw in ['FATAL', 'PANIC', 'invalid record', 'unexpected pageaddr']):
                                err_key = line[-80:]
                                if err_key not in logged_errors:
                                    fatal_lines.append(line.strip())
                                    logged_errors.add(err_key)

                        # Loga erros novos detectados no log do Postgres
                        for err_line in fatal_lines:
                            log_and_flush(f"⚠️  LOG POSTGRES: {err_line}")

                        # 2.0 Auto-recuperação direta se faltar biblioteca em shared_preload_libraries (ex: pg_cron)
                        missing_lib_stream = _extract_missing_preload_library("\n".join(pg_log_lines))
                        if missing_lib_stream and missing_lib_stream not in auto_removed_preload_libs:
                            auto_removed_preload_libs.add(missing_lib_stream)
                            log_and_flush(f"⚠️ AVISO BOOT POSTGRES: Biblioteca '{missing_lib_stream}' não encontrada no destino (detectada no stream de log).")
                            _remove_missing_preload_library_remote(ssh, remote_data_dir, missing_lib_stream, log_callback=log_and_flush)
                            time.sleep(5)
                            continue

                        # 2.1 Auto-recuperação direta se recovery_target_time ultrapassar o último WAL arquivado
                        target_err_detected = any(
                            ('recovery ended before configured recovery target was reached' in line or
                             'requested recovery stop point is before consistent recovery point' in line)
                            for line in pg_log_lines
                        )
                        if target_err_detected:
                            target_label = target_time if target_time else 'configurado'
                            log_and_flush(f"⚠️ AVISO PITR: O horário alvo ({target_label}) ultrapassa a última transação gravada nos WALs arquivados ({last_txn_time or 'último WAL disponível'}).")
                            log_and_flush("Auto-recuperação imediata: Removendo recovery_target_time e recovery_target_inclusive do postgresql.auto.conf e promovendo o cluster até a última transação consistente disponível...")
                            fix_target_cmd = (
                                f"sudo sed -i -E '/^recovery_target_(time|inclusive)/d' {shlex.quote(remote_data_dir)}/postgresql.auto.conf && "
                                "PG_SERVICE=$(sudo systemctl list-units --type=service --all | grep -Eo 'postgresql(-[0-9]+)?\\.service' | head -n 1); "
                                "if [ -n \"$PG_SERVICE\" ]; then sudo systemctl reset-failed $PG_SERVICE && sudo systemctl restart --no-block $PG_SERVICE; else sudo service postgresql restart; fi"
                            )
                            run_ssh_checked(ssh, fix_target_cmd)
                            target_time = None
                            time.sleep(5)
                            continue

                    except Exception:
                        restored_wal = None
                        last_txn_time = None

                    # 3. Verifica se o banco já saiu do recovery via psql
                    connect_db = "postgres" if (is_physical or not new_db_name or new_db_name.upper() == "ALL") else new_db_name
                    check_cmd = f"sudo -u postgres psql -d {connect_db} -t -c 'SELECT pg_is_in_recovery();' 2>/dev/null"
                    _, stdout_check, _ = ssh.exec_command(check_cmd)
                    status_output = stdout_check.read().decode().strip()

                    if status_output == 'f':
                        recovery_finished = True
                        break

                    # 4. Loga progresso detalhado a cada ~1 minuto (retry_count % 6)
                    if retry_count % 6 == 0:
                        elapsed = int(time.time() - t_start_recovery)
                        elapsed_str = f"{elapsed // 3600}h {(elapsed % 3600) // 60}m {elapsed % 60}s" if elapsed >= 3600 else f"{elapsed // 60}m {elapsed % 60}s"

                        if restored_wal:
                            # Calcula WALs aplicados e estimativa de tempo restante
                            wal_applied = 0
                            if total_wals > 0:
                                try:
                                    sorted_wals_list = sorted([restored_wal, last_wal_seen or '0' * 24])
                                    # Conta via find quantos WALs já passaram pelo restore
                                    _, stdout_applied, _ = ssh.exec_command(
                                        f"find {remote_wal_dir} -type f -name '????????????????????????' 2>/dev/null | sort | grep -c '' "
                                    )
                                    total_in_dir = int(stdout_applied.read().decode().strip() or 0)
                                    # Estima progresso pelo nome do último WAL (ordem lexicográfica = ordem cronológica)
                                    wals_list_cmd = f"find {remote_wal_dir} -type f -name '????????????????????????' 2>/dev/null | sort | head -1"
                                    _, stdout_first_wal, _ = ssh.exec_command(wals_list_cmd)
                                    first_wal_in_dir = os.path.basename(stdout_first_wal.read().decode().strip() or '0' * 24)
                                    if first_wal_in_dir and restored_wal >= first_wal_in_dir and total_wals > 0:
                                        # Heurística: posição relativa do WAL atual no intervalo total
                                        first_int = int(first_wal_in_dir[8:], 16) if len(first_wal_in_dir) == 24 else 0
                                        curr_int  = int(restored_wal[8:], 16)
                                        total_int = total_wals
                                        progress_pct = min(99, int((curr_int - first_int) / max(total_int, 1) * 100)) if curr_int >= first_int else 0
                                        
                                        # Estima tempo restante
                                        if last_wal_seen and last_wal_seen != restored_wal:
                                            wal_rate = (curr_int - int(last_wal_seen[8:], 16)) / max(elapsed, 1)
                                            wals_remaining = total_int - (curr_int - first_int)
                                            eta_secs = int(wals_remaining / max(wal_rate, 0.001))
                                            eta_str = f"{eta_secs // 3600}h {(eta_secs % 3600) // 60}m" if eta_secs >= 3600 else f"{eta_secs // 60}m {eta_secs % 60}s"
                                            log_and_flush(
                                                f"⏳ WAL em aplicação: {restored_wal} | Decorrido: {elapsed_str} | ETA: ~{eta_str} | Progresso estimado: {progress_pct}%",
                                                pct=min(99, 85 + progress_pct // 7)
                                            )
                                        else:
                                            log_and_flush(
                                                f"⏳ WAL em aplicação: {restored_wal} | Decorrido: {elapsed_str} | Progresso estimado: {progress_pct}%",
                                                pct=min(99, 85 + progress_pct // 7)
                                            )
                                except Exception:
                                    log_and_flush(f"⏳ WAL em aplicação: {restored_wal} | Decorrido: {elapsed_str}", pct=90)
                            else:
                                log_and_flush(f"⏳ WAL em aplicação: {restored_wal} | Decorrido: {elapsed_str}", pct=90)

                            if last_txn_time:
                                log_and_flush(f"   Última transação aplicada: {last_txn_time}")

                            # Detecta loop (WAL não avança há mais de 5 minutos)
                            if restored_wal == last_wal_seen:
                                consecutive_no_progress += 1
                                if consecutive_no_progress >= 5:  # ~5 minutos sem avanço
                                    log_and_flush(f"⚠️  ALERTA: WAL não avançou nos últimos {consecutive_no_progress} minutos ({restored_wal}). Verifique erros no log do Postgres no destino.")
                            else:
                                consecutive_no_progress = 0

                            last_wal_seen = restored_wal

                        elif status_output == 't':
                            log_and_flush(f"⏳ PostgreSQL em modo recovery (aplicando WALs) | Decorrido: {elapsed_str}", pct=90)
                        else:
                            log_and_flush(f"⏳ Aguardando PostgreSQL iniciar no destino | Decorrido: {elapsed_str}", pct=87)

                    time.sleep(10)
                    retry_count += 1

                if not recovery_finished:
                    log_and_flush("ERRO CRÍTICO: Tempo limite esgotado aguardando a finalização da recuperação do PostgreSQL no destino.", pct=99)
                    raise Exception("Tempo limite esgotado aguardando a recuperação do PostgreSQL. O cluster permaneceu em modo recovery ou em crash-loop e não ficou disponível.")
                else:
                    elapsed_total = int(time.time() - t_start_recovery)
                    elapsed_str = f"{elapsed_total // 3600}h {(elapsed_total % 3600) // 60}m {elapsed_total % 60}s" if elapsed_total >= 3600 else f"{elapsed_total // 60}m {elapsed_total % 60}s"
                    log_and_flush(f"✅ Recuperação finalizada em {elapsed_str}! Banco de dados online e pronto para escrita.", pct=100)
                    try:
                        from app.utils import validate_restored_database
                        validate_db = "postgres" if (is_physical or not new_db_name or new_db_name.upper() == "ALL") else new_db_name
                        validate_restored_database(server.host, server.port, server.username, validate_db, server.get_password(), log_and_flush)
                    except Exception as smoke_err:
                        log_and_flush(f"Aviso no Smoke Test pós-restore remoto: {smoke_err}")

                if restored_tablespaces_summary:
                    log_and_flush("\n=======================================================")
                    log_and_flush("RELATÓRIO DE TABLESPACES RESTAURADAS NO DESTINO:")
                    for ts_info in restored_tablespaces_summary:
                        log_and_flush(f"  • Tablespace OID:  {ts_info['oid']}")
                        log_and_flush(f"    - Origem:         {ts_info['orig_path']}")
                        log_and_flush(f"    - Destino Atual:  {ts_info['dest_path']}")
                        log_and_flush(f"    - Link Simbólico: {ts_info['symlink']}")
                        log_and_flush(f"    - Status:         Restaurada e vinculada com sucesso")
                    log_and_flush("=======================================================\n")

                log_and_flush("Restore remoto concluído com sucesso via SSH.", pct=100)
                
            finally:
                ssh.close()
 
        elif db_type == 'postgres' and is_physical and (server is None or not (server.ssh_user and server.remote_path)):
            # --- RESTORE FÍSICO (PITR / Container Local) ---
            log_and_flush("--- INICIANDO RESTORE FÍSICO (PITR) ---")
            log_and_flush(f"Backup de origem: {backup_filepath}")

            # Detecta se o diretório já está extraído (contém PG_VERSION diretamente)
            # Isso acontece quando o zip foi extraído e o subdiretório já é o PGDATA completo
            already_extracted = os.path.isdir(backup_filepath) and os.path.exists(os.path.join(backup_filepath, "PG_VERSION"))

            if already_extracted:
                log_and_flush("Dados já extraídos (PG_VERSION detectado). Usando diretório diretamente como PGDATA.")
                restore_dir = backup_filepath
            else:
                # Precisa extrair os tars (base.tar + pg_wal.tar) para um novo diretório
                restore_dir = os.path.join(os.path.dirname(backup_filepath), f"restored_{new_db_name}_{int(time.time())}")
                os.makedirs(restore_dir, exist_ok=True)
                log_and_flush(f"Extraindo arquivos para: {restore_dir}")

            try:
                if not already_extracted:
                    # Extrai base.tar
                    base_tar = os.path.join(backup_filepath, "base.tar")
                    if not os.path.exists(base_tar): base_tar += ".gz"

                    if os.path.exists(base_tar):
                        with tarfile.open(base_tar, 'r') as tar:
                            tar.extractall(path=restore_dir)
                        log_and_flush("base.tar extraído.")
                    else:
                        raise Exception("base.tar não encontrado no diretório do backup físico.")

                    # Extrai pg_wal.tar
                    wal_tar = os.path.join(backup_filepath, "pg_wal.tar")
                    if not os.path.exists(wal_tar): wal_tar += ".gz"

                    if not os.path.exists(wal_tar):
                        raise Exception("Arquivo de WALs (pg_wal.tar) não encontrado no backup físico. O backup pode estar incompleto ou corrompido.")

                    wal_dir = os.path.join(restore_dir, "pg_wal")
                    os.makedirs(wal_dir, exist_ok=True)

                    with tarfile.open(wal_tar, 'r') as tar:
                        tar.extractall(path=wal_dir)
                    log_and_flush("pg_wal.tar extraído.")
                    log_and_flush(f"WALs validados e copiados para: {wal_dir}")
                else:
                    # Valida que pg_wal existe no PGDATA já extraído
                    wal_dir = os.path.join(restore_dir, "pg_wal")
                    if not os.path.isdir(wal_dir):
                        log_and_flush("Aviso: diretório pg_wal não encontrado no PGDATA extraído. O restore pode ser incompleto.")
                
                # Configuração PITR
                log_and_flush("Configurando parâmetros de recuperação...")
                
                # Cria recovery.signal para indicar que é um restore
                with open(os.path.join(restore_dir, "recovery.signal"), "w") as f:
                    pass
                
                # Adiciona configurações ao postgresql.auto.conf
                with open(os.path.join(restore_dir, "postgresql.auto.conf"), "a") as f:
                    f.write("\n# --- CONFIGURAÇÃO DE RESTORE AUTOMÁTICO ---\n")
                    
                    restore_cmd = (server.wal_restore_command if server else None) or 'false'
                    
                    # --- LINKED WAL RESTORE LOGIC (LOCAL CONTAINER) ---
                    if kwargs.get('wal_backup_id'):
                        wal_b_id = kwargs.get('wal_backup_id')
                        log_and_flush(f"\n--- INICIANDO VÍNCULO DE WALS LOCAL (Backup ID: {wal_b_id}) ---")
                        wal_backup_obj = Backup.query.get(wal_b_id)
                        if not wal_backup_obj:
                            raise Exception("Backup de WALs vinculado não foi encontrado no banco de dados.")
                        
                        wal_file = os.path.join(get_config('local_backup_path', '/app/backups'), wal_backup_obj.destination_path or '', wal_backup_obj.filename)
                        if not os.path.exists(wal_file) and wal_backup_obj.cloud_storage:
                            log_and_flush("Baixando backup de WALs da nuvem para restore local...")
                            wal_file = download_backup_from_cloud(wal_backup_obj, os.path.join(get_config('local_backup_path', '/app/backups'), 'migration_temp', 'temp_restores'))
                            
                        if not os.path.exists(wal_file):
                            raise Exception(f"Arquivo de WALs '{wal_file}' não encontrado.")
                            
                        local_wal_dir = os.path.join(get_config('local_backup_path', '/app/backups'), 'migration_temp', 'temp_restores', f"sysbkp_wals_{task_id}")
                        os.makedirs(local_wal_dir, exist_ok=True)
                        
                        log_and_flush(f"Extraindo arquivos de WAL ({wal_backup_obj.filename}) em {local_wal_dir}...")
                        
                        if wal_file.lower().endswith('.zip'):
                            with zipfile.ZipFile(wal_file, 'r') as zip_ref:
                                zip_ref.extractall(local_wal_dir)
                        elif _is_tar_zst_filename(wal_file):
                            _extract_tar_zst_local(wal_file, local_wal_dir)
                        elif wal_file.lower().endswith(('.tar.gz', '.tgz', '.tar')):
                            with tarfile.open(wal_file, 'r') as tar_ref:
                                tar_ref.extractall(local_wal_dir)
                        else:
                            shutil.copy2(wal_file, os.path.join(local_wal_dir, wal_backup_obj.filename))
                            
                        log_and_flush("Extração concluída.")
                        restore_cmd = f"find {local_wal_dir} -type f -name '%f' -exec cp {{}} %p \\;"
                        log_and_flush(f"Estratégia PITR Automática: Comando: {restore_cmd}")
                    
                    f.write(f"restore_command = '{restore_cmd}'\n")
                    f.write("archive_mode = 'off'\n")
                    
                    if target_time:
                        # Formato PITR: '2026-01-20 16:02:06-03'
                        clean_time = target_display_dt.strftime('%Y-%m-%d %H:%M:%S-03') if target_display_dt else str(target_time).replace('T', ' ')
                        f.write(f"recovery_target_time = '{clean_time}'\n")
                        f.write(f"recovery_target_action = '{target_action}'\n")
                        log_and_flush(f"PITR Configurado para: {clean_time} (Ação: {target_action})")
                    else:
                        f.write(f"recovery_target_action = '{target_action}'\n")
                        log_and_flush("Restore configurado para o fim do backup (sem target time).")

                log_and_flush(f"\nSUCESSO: Os arquivos foram preparados em '{restore_dir}'.")
                log_and_flush("Iniciando subida automática do container de validação...")

                # --- AUTO-START CONTAINER EPHEMERAL (USANDO FUNÇÃO ROBUSTA) ---
                try:
                    from app.services import start_ephemeral_postgres_for_physical_restore
                    
                    container_id, host_ip, port, db_user, db_pass = \
                        start_ephemeral_postgres_for_physical_restore(
                            task_id=task_id,
                            restore_data_dir=restore_dir,
                            log_callback=log_and_flush
                        )
                    
                    # Registra as credenciais no objeto de restore para rastreamento
                    restore_entry.ephemeral_host = host_ip
                    restore_entry.ephemeral_port = port
                    restore_entry.ephemeral_user = db_user
                    restore_entry.ephemeral_password = db_pass
                    restore_entry.ephemeral_container_id = container_id
                    if not restore_entry.server_id and host_ip:
                        srv = Server.query.filter_by(host=host_ip).first()
                        if srv:
                            restore_entry.server_id = srv.id
                    db.session.commit()
                    
                except ImportError as ie:
                    log_and_flush(f"\n⚠️  Aviso: Biblioteca 'docker' não disponível. {ie}")
                    log_and_flush("Container efêmero não foi iniciado automaticamente.")
                except Exception as ce:
                    log_and_flush(f"\n⚠️  Aviso ao iniciar container efêmero: {ce}")
                    log_and_flush("Você pode iniciar o container manualmente apontando PGDATA para o diretório restaurado.")

            except Exception as e:
                raise Exception(f"Erro na extração/preparação física: {e}")

        else:
            # --- RESTORE LÓGICO (Strategy Pattern) ---
            if server is None:
                raise Exception("Servidor de destino não encontrado. Para restore lógico, selecione um servidor remoto.")
            
            update_log(task_id, f'Executando estratégia de restore para {db_type}...')
            log_and_flush(f"\n--- INICIANDO RESTORE ({db_type.upper()}) ---")
            
            strategy = RestoreStrategyFactory.get_strategy(db_type)
            strategy.perform_restore(
                server=server,
                new_db_name=new_db_name,
                db_owner=db_owner,
                backup_filepath=backup_filepath,
                log_callback=log_and_flush,
                parallelism=parallelism,
                version_to_use=server.version,
                task_id=task_id,
                target_time=target_time,
                target_action=target_action,
                source_server_id=source_server_id,
                source_db_name=source_db_name,
                restore_mode=restore_mode,
                move_files=move_files,
                schemas=kwargs.get('schemas')
            )
            
            # 4. Aplicar Mascaramento (Se configurado no servidor de destino)
            if db_type == 'postgres' and masking_enabled and server and server.masking_policy_id:
                if server.environment == 'Development':
                    apply_masking(server.id, new_db_name, server.masking_policy_id, log_callback=log_and_flush)
                else:
                    log_and_flush(f"AVISO: Mascaramento ignorado. O servidor de destino '{server.name}' não é de Desenvolvimento (Ambiente: {server.environment}).")

        restore_entry.status = 'Success'
        restore_entry.percentage = 100
        update_log(task_id, "Restore concluído com sucesso!")

    except InvalidToken:
        error_message = "A chave de criptografia mudou. Edite o servidor no painel e salve a senha novamente."
        print(f"ERRO DE CRIPTOGRAFIA NA TASK {task_id}: {error_message}", flush=True)
        if log_file: 
            try: log_and_flush(f"\n--- ERRO ---\n{error_message}")
            except: pass
        if restore_entry:
            restore_entry.status = 'Failed'
            restore_entry.error_details = error_message
            update_log(task_id, error_message, level='ERROR')

    except (OperationalError, psycopg.OperationalError) as e:
        print(f"Erro de conexão (OperationalError) na task {task_id}: {e}. Abortando...", flush=True)
        db.session.rollback()
        if restore_entry:
            try:
                restore_entry.status = 'Failed'
                restore_entry.error_details = f"Falha de conexão com o banco de dados: {str(e)}"
                db.session.commit()
            except: pass

    except Exception as e:
        db.session.rollback()
        error_message = str(e)
        print(f"ERRO FATAL NA TASK DE RESTORE {task_id}: {error_message}", flush=True)
        traceback.print_exc()
        if log_file: log_and_flush(f"\n--- ERRO ---\n{error_message}")
        if restore_entry:
            restore_entry.status = 'Failed'
            restore_entry.error_details = error_message
            update_log(task_id, f"Erro crítico: {error_message}", level='ERROR')
    finally:
        if log_file: log_file.close()
        
        # Limpeza da pasta de extração temporária (remove as pastas descompactadas)
        if extract_dir and os.path.exists(extract_dir):
            try: shutil.rmtree(extract_dir)
            except: pass

        try:
            if restore_entry:
                now = dt.utcnow()
                if restore_entry.started_at and now < restore_entry.started_at:
                    now = restore_entry.started_at
                restore_entry.finished_at = now
                db.session.commit()
        except Exception as e:
            print(f"Erro ao finalizar task de restore {task_id}: {e}", flush=True)
            db.session.rollback()
        
        # Limpeza robusta de arquivos temporários (arquivos ou diretórios)
        if backup_filepath and ('uploads' in backup_filepath or 'temp_restores' in backup_filepath or 'extract_' in backup_filepath) and os.path.exists(backup_filepath):
            if os.path.isdir(backup_filepath):
                shutil.rmtree(backup_filepath)
            else:
                os.remove(backup_filepath)
        db.session.remove()
