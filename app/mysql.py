import os
import subprocess
import shutil
import threading
import time
from flask import current_app

try:
    import pymysql
except ImportError:
    pymysql = None

from app.models import db, BackupDetail
from app.services import update_log, ResticService
from .base import BackupStrategy

def _build_mysql_compress_cmd(compression, threads=4):
    """Retorna o comando do compactador para streams MySQL/MariaDB priorizando multi-thread
    (zstd -T4 -1 ou pigz -p 4 -1) para evitar gargalo de 1 núcleo em bancos multi-TB."""
    t = max(1, int(threads or 4))
    if compression == 'zstd':
        return ['zstd', f'-T{t}', '-1']
    if compression == 'gzip':
        if shutil.which('pigz'):
            return ['pigz', '-p', str(t), '-1']
        return ['gzip', '-1']
    return None


def _has_mysql_events_privilege(cursor, server_user, db_name, log_callback):
    """Testa SHOW EVENTS em 1ms antes do mysqldump para evitar perder horas de dump
    com erro 1044 (Access denied) apenas no final da execução."""
    try:
        cursor.execute("SHOW EVENTS")
        cursor.fetchall()
        return True
    except Exception as ev_err:
        err_str = str(ev_err).lower()
        err_code = ev_err.args[0] if getattr(ev_err, 'args', None) else None
        if err_code in (1044, 1142) or 'access denied' in err_str or '1044' in err_str:
            log_callback(
                f"AVISO: Usuário '{server_user}' sem privilégio EVENT no banco '{db_name}' (erro 1044). "
                f"Omitindo '--events' para não abortar o dump ao final. "
                f"Para incluir eventos, execute no MySQL: GRANT EVENT ON *.* TO '{server_user}'@'%';"
            )
            return False
        return True


class MySQLBackupStrategy(BackupStrategy):
    def perform_backup(self, server, db_name, backup_filepath, log_callback, **kwargs):
        mode = kwargs.get('mode', 'logical')
        new_backup = kwargs.get('new_backup')
        deduplication_enabled = kwargs.get('deduplication_enabled', False)
        compression = kwargs.get('compression', 'gzip')
        
        log_callback(f"Iniciando backup MySQL/MariaDB para '{db_name}'...")
        
        if not shutil.which('mysqldump'):
             raise Exception("Executável 'mysqldump' não encontrado no sistema.")

        dump_env = os.environ.copy()
        dump_env['MYSQL_PWD'] = server.get_password()
        
        restic_service = None
        if deduplication_enabled:
            from app.routes import get_config
            base_backup_dir = get_config('local_backup_path', '/app/backups')
            repo_path = os.path.join(base_backup_dir, 'restic_repo')
            repo_password = current_app.config['ENCRYPTION_KEY']
            restic_service = ResticService(repo_path, repo_password)
            if not restic_service.is_installed():
                log_callback("AVISO: Restic não instalado. Revertendo para backup padrão.")
                deduplication_enabled = False
            else:
                restic_service.init_repo(log_callback)

        include_events = True
        if new_backup:
            try:
                if not pymysql:
                    log_callback("Aviso: Driver pymysql não instalado. Estatísticas detalhadas indisponíveis.")
                else:
                    log_callback("\n--- ESTATÍSTICAS PRÉ-BACKUP (ESTIMATIVA) ---")
                    conn = pymysql.connect(
                        host=server.host,
                        port=server.port,
                        user=server.username,
                        password=server.get_password(),
                        database=db_name,
                        connect_timeout=10
                    )
                    try:
                        with conn.cursor() as cursor:
                            include_events = _has_mysql_events_privilege(cursor, server.username, db_name, log_callback)
                            sql = """
                                SELECT TABLE_NAME, TABLE_ROWS, (DATA_LENGTH + INDEX_LENGTH) as TABLE_SIZE
                                FROM information_schema.TABLES 
                                WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'
                                ORDER BY TABLE_NAME
                            """
                            cursor.execute(sql, (db_name,))
                            tables = cursor.fetchall()
                            
                            total_rows = 0
                            total_size = 0
                            
                            for row in tables:
                                table_name = row[0]
                                table_rows = row[1] if row[1] is not None else 0
                                table_size = row[2] if row[2] is not None else 0
                                
                                total_rows += table_rows
                                total_size += table_size
                                
                                detail = BackupDetail(
                                    backup_id=new_backup.id,
                                    table_name=table_name,
                                    row_count=table_rows,
                                    table_size_bytes=table_size
                                )
                                db.session.add(detail)
                                
                                size_mb = table_size / (1024 * 1024)
                                log_callback(f"Tabela: {table_name} | Linhas: {table_rows} | Tamanho: {size_mb:.2f} MB")
                            
                            db.session.commit()
                            log_callback(f"Total de tabelas: {len(tables)}")
                            log_callback(f"Total de linhas estimado: {total_rows}")
                            log_callback(f"Tamanho total estimado: {total_size / (1024 * 1024):.2f} MB\n")
                    finally:
                        conn.close()
            except Exception as e:
                log_callback(f"Aviso: Falha ao coletar estatísticas: {e}\n")
        elif pymysql:
            try:
                conn = pymysql.connect(
                    host=server.host,
                    port=server.port,
                    user=server.username,
                    password=server.get_password(),
                    database=db_name,
                    connect_timeout=10
                )
                try:
                    with conn.cursor() as cursor:
                        include_events = _has_mysql_events_privilege(cursor, server.username, db_name, log_callback)
                finally:
                    conn.close()
            except Exception:
                pass

        cmd = [
            'mysqldump',
            '-h', server.host,
            '-P', str(server.port),
            '-u', server.username,
            '--single-transaction', '--quick', '--routines', '--triggers',
            '--hex-blob', '--quote-names',
            '--max-allowed-packet=512M',
            '--net-buffer-length=1048576',
        ]
        if include_events:
            cmd.append('--events')
        
        try:
            client_ver_out = subprocess.check_output(['mysqldump', '--version'], text=True, stderr=subprocess.STDOUT)
            if 'Ver 8' in client_ver_out or 'Distrib 8' in client_ver_out:
                cmd.append('--column-statistics=0')
        except: pass
        
        cmd.append(db_name)
        log_callback(f"DEBUG: Executando comando: {' '.join(cmd)}")
        
        real_output_path = backup_filepath
        if os.path.isdir(backup_filepath):
            real_output_path = os.path.join(backup_filepath, f"{db_name}.sql")

        output_file = None
        process = None
        dump_process = None
        compress_process = None

        dump_stderr_lines = []
        compress_stderr_lines = []

        def _drain_pipe(pipe, collector):
            """Drena stderr em thread dedicada para evitar deadlock de buffer de pipe em dumps longos."""
            try:
                for raw_line in iter(pipe.readline, b''):
                    text = raw_line.decode('utf-8', errors='ignore').strip()
                    if text:
                        collector.append(text)
                        if len(collector) > 200:
                            del collector[:-200]
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        stderr_threads = []
        try:
            if not deduplication_enabled:
                output_file = open(real_output_path, 'wb')

                compress_cmd = _build_mysql_compress_cmd(compression, threads=4)
                if compress_cmd:
                    log_callback(f"Compactação em stream ativada: {' '.join(compress_cmd)}")
                    dump_process = subprocess.Popen(cmd, env=dump_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    compress_process = subprocess.Popen(compress_cmd, stdin=dump_process.stdout, stdout=output_file, stderr=subprocess.PIPE)
                    dump_process.stdout.close()
                    process = compress_process
                else:
                    dump_process = subprocess.Popen(cmd, env=dump_env, stdout=output_file, stderr=subprocess.PIPE)
                    process = dump_process
            else:
                dump_process = subprocess.Popen(cmd, env=dump_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                process = dump_process

            # Inicia threads de dreno de stderr imediatamente
            if dump_process and dump_process.stderr:
                t_dump = threading.Thread(target=_drain_pipe, args=(dump_process.stderr, dump_stderr_lines), daemon=True)
                t_dump.start()
                stderr_threads.append(t_dump)
            if compress_process and compress_process.stderr:
                t_comp = threading.Thread(target=_drain_pipe, args=(compress_process.stderr, compress_stderr_lines), daemon=True)
                t_comp.start()
                stderr_threads.append(t_comp)

            # Monitora execução e emite heartbeat/tamanho em disco a cada 60s para manter visibilidade em dumps multi-TB
            t_start = time.time()
            last_report_ts = t_start
            while process.poll() is None:
                time.sleep(5)
                now_ts = time.time()
                if (now_ts - last_report_ts) >= 60:
                    last_report_ts = now_ts
                    elapsed = int(now_ts - t_start)
                    elapsed_str = f"{elapsed // 3600}h {(elapsed % 3600) // 60}m" if elapsed >= 3600 else f"{elapsed // 60}m {elapsed % 60}s"
                    try:
                        curr_bytes = os.path.getsize(real_output_path) if os.path.exists(real_output_path) else 0
                        curr_gb = curr_bytes / (1024 * 1024 * 1024)
                        log_callback(f"⏳ Backup MySQL em andamento: {curr_gb:.2f} GB gravados | Decorrido: {elapsed_str}")
                        if new_backup and curr_bytes > 0:
                            try:
                                new_backup.size_bytes = curr_bytes
                                db.session.commit()
                            except Exception:
                                db.session.rollback()
                    except Exception:
                        pass

            compress_rc = process.wait()
            dump_rc = dump_process.wait() if (dump_process and dump_process is not process) else compress_rc

            for t in stderr_threads:
                t.join(timeout=5)

            if dump_rc != 0:
                err_msg = "\n".join(dump_stderr_lines[-20:]) or f"mysqldump retornou código {dump_rc}"
                raise Exception(f"Falha no mysqldump (código {dump_rc}): {err_msg}")
            if compress_process and compress_rc != 0:
                err_msg = "\n".join(compress_stderr_lines[-20:]) or f"compactador retornou código {compress_rc}"
                raise Exception(f"Falha na compactação MySQL (código {compress_rc}): {err_msg}")
        finally:
            if output_file:
                try:
                    output_file.close()
                except Exception:
                    pass

        log_callback("Backup MySQL concluído com sucesso.")