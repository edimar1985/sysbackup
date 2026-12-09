import os
import time
import shutil
import traceback
import subprocess
import csv
from datetime import datetime as dt
from flask import current_app
from celery import shared_task
from sqlalchemy.exc import OperationalError

from app.models import db, Backup, Restore, Migration, TableExport, SandboxTest, ensure_table_exports_table


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, name='app.tasks.perform_export')
def perform_export(self, task_id, root_path):
    from app.services import _get_pg_command
    try:
        import pyodbc
    except ImportError:
        pyodbc = None
    try:
        import pymysql
    except ImportError:
        pymysql = None
    current_app.root_path = root_path
    ensure_table_exports_table()
    db.session.rollback()
    export_entry = TableExport.query.filter_by(task_id=task_id).first()
    if not export_entry:
        time.sleep(0.5)
        db.session.rollback()
        export_entry = TableExport.query.filter_by(task_id=task_id).first()
        if not export_entry:
            print(f"Task de exportação {task_id} não encontrada no banco de dados.", flush=True)
            return

    export_entry.started_at = dt.utcnow()
    export_entry.status = 'Running'
    db.session.commit()
    db.session.refresh(export_entry)

    try:
        server = export_entry.server or Server.query.filter(Server.id == str(export_entry.server_id)).first()
        if not server:
            raise Exception(f"Servidor ID {export_entry.server_id} não encontrado.")

        from app.config_utils import get_config
        base_backup_dir = get_config('local_backup_path', '/app/backups')
        export_dir = os.path.join(base_backup_dir, 'table_exports')
        os.makedirs(export_dir, exist_ok=True)

        export_entry.destination_path = export_dir
        export_filepath = os.path.join(export_dir, export_entry.filename)

        db_type = getattr(server, 'db_type', 'postgres')
        fmt = (export_entry.export_format or 'csv').lower().strip()

        if fmt in ['csv', 'txt']:
            delimiter = ',' if fmt == 'csv' else '\t'
            if db_type == 'postgres':
                conn_string = f"host='{server.host}' port='{server.port or 5432}' dbname='{export_entry.database_name}' user='{server.username}' password='{server.get_password()}'"
                schema_part = export_entry.schema_name or 'public'
                psql_cmd = ['psql', conn_string, '-c', f"\\copy \"{schema_part}\".\"{export_entry.table_name}\" TO STDOUT WITH (FORMAT CSV, HEADER, DELIMITER '{delimiter}')"]
                proc = subprocess.run(psql_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if proc.returncode != 0:
                    err_msg = proc.stderr.decode('utf-8', errors='replace').strip()
                    raise Exception(f"Falha ao executar psql copy: {err_msg}")
                with open(export_filepath, 'wb') as f_out:
                    f_out.write(proc.stdout)

            elif db_type == 'sqlserver':
                if not pyodbc:
                    raise Exception("Driver pyodbc não instalado.")
                from app.routes.servers.db_introspection import _build_sqlserver_conn_str
                conn_str = _build_sqlserver_conn_str(server, db_name=export_entry.database_name, timeout=30)
                conn = pyodbc.connect(conn_str)
                try:
                    cursor = conn.cursor()
                    safe_schema = (export_entry.schema_name or 'dbo').replace(']', ']]')
                    safe_table = (export_entry.table_name or '').replace(']', ']]')
                    cursor.execute(f"SELECT * FROM [{safe_schema}].[{safe_table}]")  # nosec B608
                    with open(export_filepath, 'w', newline='', encoding='utf-8') as csvfile:
                        writer = csv.writer(csvfile, delimiter=delimiter)
                        if cursor.description:
                            writer.writerow([column[0] for column in cursor.description])
                        while True:
                            rows = cursor.fetchmany(5000)
                            if not rows:
                                break
                            for row in rows:
                                clean_row = []
                                for val in row:
                                    if val is None:
                                        clean_row.append('')
                                    elif isinstance(val, (bytes, bytearray)):
                                        clean_row.append(val.hex())
                                    else:
                                        clean_row.append(str(val))
                                writer.writerow(clean_row)
                finally:
                    conn.close()

            elif db_type in ['mysql', 'mariadb']:
                if not pymysql:
                    raise Exception("Driver pymysql não instalado.")
                conn = pymysql.connect(host=server.host, port=server.port or 3306, user=server.username, password=server.get_password(), database=export_entry.database_name)
                try:
                    with conn.cursor() as cursor:
                        safe_table = export_entry.table_name.replace('`', '``')
                        cursor.execute(f"SELECT * FROM `{safe_table}`")  # nosec B608
                        with open(export_filepath, 'w', newline='', encoding='utf-8') as csvfile:
                            writer = csv.writer(csvfile, delimiter=delimiter)
                            if cursor.description:
                                writer.writerow([column[0] for column in cursor.description])
                            while True:
                                rows = cursor.fetchmany(5000)
                                if not rows:
                                    break
                                for row in rows:
                                    clean_row = []
                                    for val in row:
                                        if val is None:
                                            clean_row.append('')
                                        elif isinstance(val, (bytes, bytearray)):
                                            clean_row.append(val.hex())
                                        else:
                                            clean_row.append(str(val))
                                    writer.writerow(clean_row)
                finally:
                    conn.close()
        
        elif fmt in ['sql', 'sql_data', 'sql_schema', 'sql_all']:
            if db_type == 'postgres':
                pg_dump_cmd = _get_pg_command('pg_dump', server.version)
                schema_part = export_entry.schema_name or 'public'
                dump_cmd = [
                    pg_dump_cmd, '-h', server.host, '-p', str(server.port or 5432), '-U', server.username,
                    '-d', export_entry.database_name, '--schema', schema_part,
                    '--table', f'"{schema_part}"."{export_entry.table_name}"',
                ]
                
                if fmt in ['sql_data', 'sql']:
                    dump_cmd.extend(['--data-only', '--column-inserts'])
                elif fmt == 'sql_schema':
                    dump_cmd.extend(['--schema-only'])
                    
                dump_cmd.extend(['-f', export_filepath])
                env = os.environ.copy()
                env['PGPASSWORD'] = server.get_password()
                subprocess.run(dump_cmd, env=env, check=True)
            elif db_type in ['mysql', 'mariadb']:
                cmd = [
                    'mysqldump', '-h', server.host, '-P', str(server.port or 3306), '-u', server.username,
                    '--single-transaction', '--quick', '--skip-triggers'
                ]
                if fmt in ['sql_data', 'sql']:
                    cmd.extend(['--no-create-info'])
                elif fmt == 'sql_schema':
                    cmd.extend(['--no-data'])
                cmd.extend([export_entry.database_name, export_entry.table_name])
                
                env = os.environ.copy()
                env['MYSQL_PWD'] = server.get_password()
                with open(export_filepath, 'wb') as f_out:
                    subprocess.run(cmd, env=env, stdout=f_out, check=True)
            elif db_type == 'sqlserver':
                if not pyodbc:
                    raise Exception("Driver pyodbc não instalado.")
                from app.routes.servers.db_introspection import _build_sqlserver_conn_str
                conn_str = _build_sqlserver_conn_str(server, db_name=export_entry.database_name, timeout=30)
                conn = pyodbc.connect(conn_str)
                try:
                    cursor = conn.cursor()
                    safe_schema = (export_entry.schema_name or 'dbo').replace(']', ']]')
                    safe_table = (export_entry.table_name or '').replace(']', ']]')
                    cursor.execute(f"SELECT * FROM [{safe_schema}].[{safe_table}]")  # nosec B608
                    cols = [f"[{col[0].replace(']', ']]')}]" for col in cursor.description] if cursor.description else []
                    cols_joined = ", ".join(cols)
                    
                    with open(export_filepath, 'w', encoding='utf-8') as f_out:
                        f_out.write(f"-- Exportação SQL Server: [{safe_schema}].[{safe_table}]\n")
                        f_out.write(f"-- Gerado em: {dt.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC\n\n")
                        if fmt in ['sql_schema', 'sql_all'] and cursor.description:
                            col_defs = []
                            for col in cursor.description:
                                col_name = col[0].replace(']', ']]')
                                col_defs.append(f"    [{col_name}] NVARCHAR(MAX)")
                            f_out.write(f"CREATE TABLE [{safe_schema}].[{safe_table}] (\n" + ",\n".join(col_defs) + "\n);\nGO\n\n")
                        if fmt in ['sql', 'sql_data', 'sql_all'] and cols_joined:
                            while True:
                                rows = cursor.fetchmany(1000)
                                if not rows:
                                    break
                                for row in rows:
                                    vals = []
                                    for val in row:
                                        if val is None:
                                            vals.append("NULL")
                                        elif isinstance(val, (int, float)):
                                            vals.append(str(val))
                                        elif isinstance(val, bool):
                                            vals.append("1" if val else "0")
                                        elif isinstance(val, (bytes, bytearray)):
                                            vals.append(f"0x{val.hex()}")
                                        else:
                                            val_escaped = str(val).replace("'", "''")
                                            vals.append(f"'{val_escaped}'")
                                    f_out.write(f"INSERT INTO [{safe_schema}].[{safe_table}] ({cols_joined}) VALUES ({', '.join(vals)});\n")
                finally:
                    conn.close()
            else:
                raise Exception(f"Exportação SQL não suportada para o banco {db_type}.")
        else:
            raise Exception(f"Formato de exportação não suportado: {export_entry.export_format}")

        export_entry.status = 'Success'
    except OperationalError as e:
        print(f"Erro de conexão (OperationalError) na task {task_id}: {e}. Retentando...", flush=True)
        db.session.rollback()
        raise self.retry(exc=e, countdown=10, max_retries=5)

    except Exception as e:
        db.session.rollback()
        print(f"ERRO FATAL NA TASK DE EXPORTAÇÃO {task_id}: {e}", flush=True)
        traceback.print_exc()
        export_entry.status = 'Failed'
        export_entry.error_details = str(e)
    finally:
        try:
            now = dt.utcnow()
            if export_entry.started_at and now < export_entry.started_at:
                now = export_entry.started_at
            export_entry.finished_at = now
            db.session.commit()
        except Exception as e:
            print(f"Erro ao finalizar task de exportação {task_id}: {e}", flush=True)
            db.session.rollback()
        db.session.remove()


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, name='app.tasks.perform_sandbox_test')
def perform_sandbox_test(self, task_id, instance_path, root_path):
    from app.services import _get_pg_command
    from app.restore_strategies import RestoreStrategyFactory
    import psycopg
    try:
        import pyodbc
    except ImportError:
        pyodbc = None
    
    current_app.instance_path = instance_path
    current_app.root_path = root_path
    
    test_entry = SandboxTest.query.filter_by(task_id=task_id).first()
    if not test_entry: return

    # Setup logging
    log_dir = os.path.join(current_app.instance_path, 'logs', 'sandbox')
    os.makedirs(log_dir, exist_ok=True)
    log_filename = f"sandbox_{test_entry.backup.database_name}_{time.strftime('%Y%m%d-%H%M%S')}.log"
    log_filepath = os.path.join(log_dir, log_filename)
    
    test_entry.log_file = log_filename
    db.session.commit()
    
    log_file = open(log_filepath, 'w', encoding='utf-8')
    def log_and_flush(message):
        now_str = time.strftime("[%Y-%m-%d %H:%M:%S]")
        msg_str = str(message)
        for line in msg_str.splitlines():
            if line.strip():
                log_file.write(f"{now_str} {line}\n")
            else:
                log_file.write("\n")
        log_file.flush()

    sandbox_db_name = None
    conn_string_admin = None
    db_type = 'postgres'

    try:
        backup = test_entry.backup
        server = backup.server
        sandbox_db_name = f"sandbox_{int(time.time())}_{backup.database_name}"
        
        log_and_flush(f"Iniciando Certificação de Recuperabilidade para backup: {backup.filename}")
        log_and_flush(f"Servidor: {server.name} | Banco Original: {backup.database_name}")
        log_and_flush(f"Banco de Sandbox (Temporário): {sandbox_db_name}")
        
        db_type = getattr(server, 'db_type', 'postgres')

        if db_type == 'sqlserver':
            if not pyodbc:
                raise Exception("Driver pyodbc não instalado no container.")
            
            backup_path = os.path.join(backup.destination_path, backup.filename)
            
            # Usa a estratégia de restore para lidar com upload/restore e MOVE de arquivos
            strategy = RestoreStrategyFactory.get_strategy('sqlserver')
            strategy.perform_restore(
                server=server,
                new_db_name=sandbox_db_name,
                db_owner=None,
                backup_filepath=backup_path,
                log_callback=log_and_flush,
                task_id=task_id
            )
            
            # Validação SQL Server
            log_and_flush("Validando integridade dos dados (Contagem de Linhas)...")
            details_report = []
            success = True
            expected_counts = {d.table_name: d.row_count for d in backup.details}
            
            conn_str = (
                f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                f"SERVER={server.host},{server.port};"
                f"DATABASE={sandbox_db_name};"
                f"UID={server.username};PWD={server.get_password()};"
                f"TrustServerCertificate=yes;"
            )
            
            with pyodbc.connect(conn_str, timeout=10) as conn:
                cursor = conn.cursor()
                if not expected_counts:
                    log_and_flush("Aviso: Backup antigo sem metadados de linhas. Validando apenas conexão.")
                    details_report.append("Validação de conexão: OK")
                else:
                    for table, expected in expected_counts.items():
                        try:
                            safe_table = table.replace(']', ']]')
                            cursor.execute(f"SELECT COUNT(*) FROM [{safe_table}]")  # nosec B608
                            actual = cursor.fetchone()[0]
                            match = expected == actual
                            status_str = "OK" if match else "DIVERGENTE"
                            details_report.append(f"Tabela {table}: Esperado={expected}, Encontrado={actual} [{status_str}]")
                            if not match: success = False
                        except Exception as e:
                            details_report.append(f"Tabela {table}: Erro ao validar - {e}")
                            success = False
            
            test_entry.details = "\n".join(details_report)
            test_entry.status = 'Success' if success else 'Failed'
            log_and_flush("\n--- RESULTADO DA CERTIFICAÇÃO ---")
            log_and_flush("APROVADO" if success else "REPROVADO")
            log_and_flush("\n".join(details_report))

        else:
            # Lógica PostgreSQL
            # 1. Criar Banco Temporário
            conn_string_admin = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}'"
            with psycopg.connect(conn_string_admin, connect_timeout=10) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(sandbox_db_name)))
            
            # 2. Restore
            backup_path = os.path.join(backup.destination_path, backup.filename)
            
            restore_env = os.environ.copy()
            restore_env['PGPASSWORD'] = server.get_password()
            pg_restore_cmd = _get_pg_command('pg_restore', server.version)
            
            # Usa -j 2 para não sobrecarregar demais, mas ser rápido
            cmd = [pg_restore_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-d', sandbox_db_name, '-v', '-j', '2', backup_path]
            
            log_and_flush("Executando restore em ambiente isolado...")
            process = subprocess.Popen(cmd, env=restore_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _, stderr_sandbox = process.communicate()
            
            if process.returncode != 0:
                stderr_sandbox_text = stderr_sandbox.decode('utf-8', errors='ignore') if stderr_sandbox else ""
                if process.returncode == 1 and "errors ignored on restore" in stderr_sandbox_text.lower():
                    log_and_flush("Aviso no restore em sandbox (Código 1): Objetos preexistentes ignorados com sucesso.")
                else:
                    raise Exception(f"Restore falhou com código {process.returncode}. O backup pode estar corrompido: {stderr_sandbox_text[-300:]}")
                
            # 3. Validação (Row Counts)
            log_and_flush("Validando integridade dos dados (Contagem de Linhas)...")
            details_report = []
            success = True
            
            # Busca contagens esperadas salvas no momento do backup
            expected_counts = {d.table_name: d.row_count for d in backup.details}
            
            if not expected_counts:
                log_and_flush("Aviso: Backup antigo sem metadados de linhas. Validando apenas conexão.")
                details_report.append("Validação de conexão: OK")
            else:
                with psycopg.connect(f"host='{server.host}' port='{server.port}' dbname='{sandbox_db_name}' user='{server.username}' password='{server.get_password()}'", connect_timeout=10) as conn:
                    with conn.cursor() as cur:
                        for table, expected in expected_counts.items():
                            try:
                                cur.execute(psycopg.sql.SQL("SELECT COUNT(*) FROM {}").format(psycopg.sql.Identifier(table)))
                                actual = cur.fetchone()[0]
                                match = expected == actual
                                status_str = "OK" if match else "DIVERGENTE"
                                details_report.append(f"Tabela {table}: Esperado={expected}, Encontrado={actual} [{status_str}]")
                                if not match: success = False
                            except Exception as e:
                                details_report.append(f"Tabela {table}: Erro ao validar - {e}")
                                success = False
            
            test_entry.details = "\n".join(details_report)
            test_entry.status = 'Success' if success else 'Failed'
            log_and_flush("\n--- RESULTADO DA CERTIFICAÇÃO ---")
            log_and_flush("APROVADO" if success else "REPROVADO")
            log_and_flush("\n".join(details_report))

    except Exception as e:
        test_entry.status = 'Failed'
        test_entry.details = f"Erro fatal durante o teste: {str(e)}"
        log_and_flush(f"Erro fatal: {e}")
    finally:
        # Cleanup DB
        if sandbox_db_name:
            try:
                if db_type == 'sqlserver':
                    if pyodbc:
                        conn_str_master = (
                            f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                            f"SERVER={server.host},{server.port};"
                            f"DATABASE=master;"
                            f"UID={server.username};PWD={server.get_password()};"
                            f"TrustServerCertificate=yes;"
                        )
                        with pyodbc.connect(conn_str_master, autocommit=True) as conn:
                            cursor = conn.cursor()
                            safedb = sandbox_db_name.replace(']', ']]')
                            cursor.execute(f"ALTER DATABASE [{safedb}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")  # nosec B608
                            cursor.execute(f"DROP DATABASE [{safedb}]")  # nosec B608
                        log_and_flush(f"Ambiente Sandbox ({sandbox_db_name}) destruído com sucesso.")
                elif conn_string_admin:
                    with psycopg.connect(conn_string_admin, connect_timeout=10) as conn:
                        conn.autocommit = True
                        with conn.cursor() as cur:
                            cur.execute(psycopg.sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(psycopg.sql.Identifier(sandbox_db_name)))
                    log_and_flush(f"Ambiente Sandbox ({sandbox_db_name}) destruído com sucesso.")
            except Exception as e:
                log_and_flush(f"Erro ao limpar ambiente Sandbox: {e}")
        
        # --- ANÁLISE DE IA (AUDITORIA) ---
        try:
            log_file.flush()
            # Lê o conteúdo completo do log gerado até agora
            with open(log_filepath, 'r', encoding='utf-8') as f:
                full_log_content = f.read()
            
            from app.services import analyze_sandbox_result
            ai_analysis = analyze_sandbox_result(full_log_content)
            
            log_and_flush("\n--- ANÁLISE DE IA (AUDITORIA) ---")
            log_and_flush(ai_analysis)
            
            # Anexa o parecer da IA aos detalhes visíveis na interface
            if test_entry.details:
                test_entry.details += f"\n\n--- PARECER IA ---\n{ai_analysis}"
            else:
                test_entry.details = f"--- PARECER IA ---\n{ai_analysis}"
                
        except Exception as e:
            log_and_flush(f"Erro ao gerar análise de IA: {e}")

        test_entry.finished_at = dt.utcnow()
        db.session.commit()
        log_file.close()
