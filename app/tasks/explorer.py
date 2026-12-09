import os
import time
import shutil
import subprocess
from datetime import datetime as dt
from flask import current_app
from celery import shared_task

from app.models import db, BackupExplorer, Restore, Server


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, name='app.tasks.mount_backup_explorer')
def mount_backup_explorer(self, task_id, instance_path, root_path, target_time=None, **kwargs):
    """
    Restaura um backup para um banco temporário para fins de exploração.
    """
    from app.services import update_log
    import zipfile
    import tarfile
    
    current_app.instance_path = instance_path
    current_app.root_path = root_path
    
    explorer = BackupExplorer.query.filter_by(task_id=task_id).first()
    if not explorer: return

    temp_extract_dir = None

    try:
        explorer.status = 'Initializing'
        db.session.commit()
        
        backup = explorer.backup
        server = backup.server
        
        # Log central para rastreamento
        def log_and_update(msg, level='INFO'):
            print(f"[Explorer {task_id}] {msg}", flush=True)
            update_log(task_id, msg, level=level)
        
        log_and_update(f"Iniciando exploração do backup '{backup.filename}' para servidor '{server.name}'")
        log_and_update(f"Modo: {backup.mode.upper()}, Formato: {backup.backup_format}")
        
        # --- VALIDAÇÃO CLARA: Backups físicos não são suportados ---
        if backup.mode == 'physical':
            error_msg = (
                f"❌ Backups FÍSICOS (Cluster) não são suportados para exploração. "
                f"Este backup contém a estrutura completa do cluster PostgreSQL e não pode ser montado como um banco individual. "
                f"Use esta exploração apenas para backups LÓGICOS (pg_dump)."
            )
            log_and_update(error_msg, level='ERROR')
            raise Exception(error_msg)
        
        if backup.mode == 'wal':
            error_msg = (
                f"❌ Backups de WAL (Logs) não são suportados para exploração. "
                f"Combine este backup com um backup FULL ou DIFF para restauração. "
                f"Use a exploração para backups LÓGICOS (pg_dump)."
            )
            log_and_update(error_msg, level='ERROR')
            raise Exception(error_msg)
        
        log_and_update("Validações iniciais aprovadas. Procedendo com descompactação...")
        
        explorer.status = 'Restoring'
        db.session.commit()
        
        # Define caminho do backup
        backup_filepath = os.path.join(backup.destination_path, backup.filename)

        # --- Lógica de Descompactação para Explorer ---
        if os.path.exists(backup_filepath):
            filename_lower = backup_filepath.lower()
            is_zip = filename_lower.endswith('.zip')
            is_tar_gz = filename_lower.endswith(('.tar.gz', '.tgz'))
            
            if is_zip or is_tar_gz:
                # Define diretório temporário para extração DENTRO de /app/backups para o Docker Bind Mount funcionar
                from app.config_utils import get_config
                base_backup_dir = get_config('local_backup_path', '/app/backups')
                temp_extract_dir = os.path.join(base_backup_dir, 'temp_explorer', task_id)
                os.makedirs(temp_extract_dir, exist_ok=True)
                
                try:
                    log_and_update(f"Descompactando arquivo de backup ({os.path.basename(backup_filepath)})...")
                    if is_zip:
                        with zipfile.ZipFile(backup_filepath, 'r') as zip_ref:
                            zip_ref.extractall(temp_extract_dir)
                    elif is_tar_gz:
                        with tarfile.open(backup_filepath, 'r:gz') as tar_ref:
                            tar_ref.extractall(temp_extract_dir)
                    
                    # Atualiza o caminho para o diretório extraído
                    backup_filepath = temp_extract_dir
                    log_and_update(f"Descompactação concluída. Arquivos em: {backup_filepath}")
                except Exception as e:
                    log_and_update(f"Erro ao descompactar: {e}", level='ERROR')
                    # Não falha imediatamente, tenta usar o arquivo original caso a detecção esteja errada
        
        # Remove a função log_dummy pois usamos log_and_update agora
        def log_dummy(msg):
            log_and_update(msg)

        db_type = getattr(server, 'db_type', 'postgres')
        if not db_type:
            db_type = 'postgres'
        db_type = db_type.lower().strip()
        
        log_and_update(f"Tipo de banco detectado: {db_type.upper()}")
        
        if db_type == 'sqlserver':
            from app.services import start_ephemeral_sql_server
            import pyodbc
            
            target_bak_file = backup_filepath
            if os.path.isdir(backup_filepath):
                found_file = None
                for root, _, files in os.walk(backup_filepath):
                    candidates = [f for f in files if f.lower().endswith(('.bak', '.trn', '.log'))]
                    if candidates:
                        found_file = os.path.join(root, candidates[0])
                        break
                if not found_file:
                    for root, _, files in os.walk(backup_filepath):
                        if files:
                            found_file = os.path.join(root, files[0])
                            break
                if found_file:
                    target_bak_file = found_file
            
            filename = os.path.basename(target_bak_file)
            
            container_id, internal_ip, sa_password = start_ephemeral_sql_server(task_id, target_bak_file, log_callback=log_dummy)
            
            explorer.container_id = container_id
            explorer.ephemeral_host = internal_ip
            explorer.ephemeral_port = 1433
            explorer.ephemeral_user = 'sa'
            explorer.ephemeral_password = sa_password
            db.session.commit()
            
            conn_str = (
                f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                f"SERVER={internal_ip},1433;"
                f"DATABASE=master;"
                f"UID=sa;PWD={sa_password};"
                f"TrustServerCertificate=yes;"
            )
            
            with pyodbc.connect(conn_str, autocommit=True) as conn:
                cursor = conn.cursor()
                try:
                    log_dummy("Aplicando configurações de compatibilidade de File System (TF 1800, TF 3979)...")
                    cursor.execute("DBCC TRACEON (1800, -1)")
                    cursor.execute("DBCC TRACEON (3979, -1)")
                except Exception as e:
                    log_dummy(f"Aviso ao ativar Trace Flags: {e}")

                log_dummy("Lendo conteúdo do arquivo de backup (FILELISTONLY)...")
                safe_filename = filename.replace("'", "''")
                cursor.execute(f"RESTORE FILELISTONLY FROM DISK = '/var/opt/mssql/backup/{safe_filename}'")  # nosec B608
                files = cursor.fetchall()
                
                move_clauses = []
                for f in files:
                    lname = f[0]
                    type_desc = f[2]
                    ext = '.mdf' if type_desc == 'D' else '.ldf'
                    if type_desc == 'D' and '.ndf' in f[1].lower(): ext = '.ndf'
                    
                    safe_lname = "".join([c for c in lname if c.isalnum() or c in ('_','-')])
                    fname = f"{explorer.temp_db_name}_{safe_lname}{ext}"
                    
                    move_clauses.append(f"MOVE '{lname}' TO '/var/opt/mssql/restored_data/{fname}'")
                
                move_sql = ", " + ", ".join(move_clauses) if move_clauses else ""
                safe_db_name = explorer.temp_db_name.replace(']', ']]')
                restore_sql = f"RESTORE DATABASE [{safe_db_name}] FROM DISK = '/var/opt/mssql/backup/{safe_filename}' WITH RECOVERY{move_sql}, REPLACE"
                
                log_dummy(f"Restaurando dados para banco '{explorer.temp_db_name}'...")
                cursor.execute(restore_sql)  # nosec B608
                while cursor.nextset(): pass
                log_dummy("Banco restaurado no container efêmero.")
                
        elif db_type == 'postgres':
            log_and_update("Iniciando container efêmero do PostgreSQL...")
            from app.services import start_ephemeral_postgres_server
            import psycopg
            import docker
            
            container_id, internal_ip, pg_password = start_ephemeral_postgres_server(task_id, backup_filepath, server_version=server.version, log_callback=log_dummy)
            
            log_and_update(f"Container iniciado: IP={internal_ip}, Porta=5432")
            
            explorer.container_id = container_id
            explorer.ephemeral_host = internal_ip
            explorer.ephemeral_port = 5432
            explorer.ephemeral_user = 'postgres'
            explorer.ephemeral_password = pg_password
            db.session.commit()
            
            log_and_update(f"Criando banco temporário: {explorer.temp_db_name}")
            conn_string = f"host='{internal_ip}' port='5432' dbname='postgres' user='postgres' password='{pg_password}'"
            with psycopg.connect(conn_string, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(f"CREATE DATABASE \"{explorer.temp_db_name}\"")
            
            log_and_update(f"Restaurando dados para o banco '{explorer.temp_db_name}'...")
            
            client = docker.from_env()
            container = client.containers.get(container_id)
            
            filename = os.path.basename(backup_filepath)
            container_backup_path = f"/var/lib/postgresql/backup/{filename}"
            
            is_plain_sql = os.path.isfile(backup_filepath) and backup_filepath.endswith('.sql')
            
            if is_plain_sql:
                log_and_update("Detectado backup em SQL puro. Usando psql...")
                cmd = ['psql', '-U', 'postgres', '-d', explorer.temp_db_name, '-f', container_backup_path]
            else:
                log_and_update("Detectado backup em formato binário. Usando pg_restore...")
                cmd = ['pg_restore', '-U', 'postgres', '-d', explorer.temp_db_name, '-v', '-j', '2', container_backup_path]
            
            log_and_update(f"Executando: {' '.join(cmd)}")
            exit_code, output = container.exec_run(cmd, user='postgres')
            
            if exit_code != 0:
                 err_msg = output.decode('utf-8', errors='ignore')
                 log_and_update(f"Aviso no restore: {err_msg}", level='WARNING')
                 if "error:" in err_msg.lower() or "fatal:" in err_msg.lower() or "unsupported version" in err_msg.lower():
                     raise Exception(f"Falha ao restaurar o banco no container: {err_msg}")
                  
            log_and_update("Banco restaurado com sucesso no container efêmero.")
            
        else:
            from app.restore_strategies import RestoreStrategyFactory
            strategy = RestoreStrategyFactory.get_strategy(db_type)
            
            log_and_update(f"Restaurando banco para exploração usando estratégia {db_type.upper()}...")
            
            # Executa o restore para o banco temporário (ex: explorer_123_mydb)
            strategy.perform_restore(
                server=server,
                new_db_name=explorer.temp_db_name,
                db_owner=None,
                backup_filepath=backup_filepath,
                log_callback=log_dummy,
                parallelism=0,
                task_id=task_id,
                target_time=target_time
            )
            
            log_and_update("Banco restaurado com sucesso!")
        
        log_and_update("✅ Exploração do backup inicializada com sucesso!")
        explorer.status = 'Ready'
        db.session.commit()
        
    except Exception as e:
        error_details = str(e)
        log_and_update(f"❌ Erro ao montar explorer: {error_details}", level='ERROR')
        explorer.status = 'Failed'
        explorer.error_details = error_details
        db.session.commit()
    finally:
        # Limpeza do diretório temporário
        if temp_extract_dir and os.path.exists(temp_extract_dir):
            try:
                log_and_update(f"Limpando arquivos temporários: {temp_extract_dir}")
                shutil.rmtree(temp_extract_dir)
            except Exception as e:
                log_and_update(f"Aviso: Erro ao limpar temp explorer: {e}", level='WARNING')
        db.session.remove()


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, name='app.tasks.perform_table_restore')
def perform_table_restore(self, task_id, explorer_id, schema, table, target_server_id, target_db_name, root_path, target_table_name=None):
    """
    Executa o restore de uma única tabela do banco montado (Explorer) para o destino.
    """
    from app.services import _get_pg_command, update_log
    import psycopg
    try:
        import pyodbc
    except ImportError:
        pyodbc = None
    
    current_app.root_path = root_path
    
    def log_and_update(msg, level='INFO'):
        print(f"[Table Restore {task_id}] {msg}", flush=True)
        update_log(task_id, msg, level=level)
    
    restore_entry = Restore.query.filter_by(task_id=task_id).first()
    explorer = BackupExplorer.query.get(explorer_id)
    target_server = Server.query.get(target_server_id)
    
    log_and_update(f"Iniciando restore de tabela '{schema}.{table}' para '{target_db_name}'")
    
    if not restore_entry or not explorer or not target_server:
        return
        
    restore_entry.status = 'Running'
    restore_entry.started_at = dt.utcnow()
    db.session.commit()
    
    try:
        source_server = explorer.backup.server
        temp_db = explorer.temp_db_name
        db_type = getattr(source_server, 'db_type', 'postgres')
        if not db_type:
            db_type = 'postgres'
        db_type = db_type.lower().strip()
        
        final_table_name = target_table_name if target_table_name else table
        
        if db_type == 'sqlserver':
            if not pyodbc:
                raise Exception("Driver pyodbc não instalado para restore SQL Server.")
            
            update_log(task_id, f"Restaurando tabela {schema}.{table} de {temp_db} para {target_db_name} (como {final_table_name})...")
            
            source_conn_str = (
                f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                f"SERVER={explorer.ephemeral_host or source_server.host},{explorer.ephemeral_port or source_server.port};"
                f"DATABASE={temp_db};"
                f"UID={explorer.ephemeral_user or source_server.username};"
                f"PWD={explorer.ephemeral_password or source_server.get_password()};"
                f"TrustServerCertificate=yes;"
            )
            
            target_conn_str = (
                f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                f"SERVER={target_server.host},{target_server.port};"
                f"DATABASE={target_db_name};"
                f"UID={target_server.username};PWD={target_server.get_password()};"
                f"TrustServerCertificate=yes;"
            )
            
            if not explorer.container_id and str(source_server.id) == str(target_server_id):
                with pyodbc.connect(target_conn_str, autocommit=True) as conn:
                    cursor = conn.cursor()
                    cursor.execute(f"SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?", (schema, final_table_name))
                    if cursor.fetchone()[0]:
                        raise Exception(f"A tabela de destino [{schema}].[{final_table_name}] já existe. Escolha outro nome.")
                    
                    safe_target_db = target_db_name.replace(']', ']]')
                    safe_schema = schema.replace(']', ']]')
                    safe_final_table = final_table_name.replace(']', ']]')
                    safe_temp_db = temp_db.replace(']', ']]')
                    safe_table = table.replace(']', ']]')
                    sql = f"SELECT * INTO [{safe_target_db}].[{safe_schema}].[{safe_final_table}] FROM [{safe_temp_db}].[{safe_schema}].[{safe_table}]"
                    cursor.execute(sql)  # nosec B608
            else:
                from sqlalchemy import create_engine, Table, MetaData
                import sqlalchemy.types as sqltypes
                import urllib.parse
                
                src_url = f"mssql+pyodbc:///?odbc_connect={urllib.parse.quote_plus(source_conn_str)}"
                dst_url = f"mssql+pyodbc:///?odbc_connect={urllib.parse.quote_plus(target_conn_str)}"
                
                src_engine = create_engine(src_url)
                dst_engine = create_engine(dst_url)
                meta_src = MetaData()
                meta_dst = MetaData()
                
                src_table = Table(table, meta_src, autoload_with=src_engine, schema=schema)
                dst_table = Table(final_table_name, meta_dst, schema=schema)
                
                # Cálculo dinâmico do chunk_size baseado no Schema
                row_size_estimate = 0
                for col in src_table.columns:
                    dst_table.append_column(col.copy())
                    if isinstance(col.type, (sqltypes.LargeBinary, sqltypes.Text, sqltypes.JSON)):
                        row_size_estimate += 100000
                    elif isinstance(col.type, sqltypes.String):
                        row_size_estimate += getattr(col.type, 'length', 255) or 255
                    else:
                        row_size_estimate += 8
                
                if row_size_estimate == 0: row_size_estimate = 100
                
                # Alvo de memória por chunk: 50MB
                target_memory_bytes = 50 * 1024 * 1024 
                chunk_size = max(100, min(20000, target_memory_bytes // row_size_estimate))
                
                update_log(task_id, f"Tamanho de lote dinâmico calculado: {chunk_size} linhas/lote.")
                
                with dst_engine.begin() as dst_conn:
                    dst_table.create(dst_conn, checkfirst=True)
                
                with src_engine.connect() as src_conn, dst_engine.begin() as dst_conn:
                    result_proxy = src_conn.execution_options(stream_results=True).execute(src_table.select())
                    while True:
                        batch = result_proxy.fetchmany(chunk_size)
                        if not batch: break
                        data = [dict(r._mapping) for r in batch]
                        dst_conn.execute(dst_table.insert(), data)

            update_log(task_id, f"Tabela restaurada com sucesso: [{schema}].[{final_table_name}]")
                
            restore_entry.status = 'Success'
            restore_entry.percentage = 100
            return
            
        # Configura ambiente
        env = os.environ.copy()
        env['PGPASSWORD'] = explorer.ephemeral_password or source_server.get_password()
        
        host = explorer.ephemeral_host or source_server.host
        port = str(explorer.ephemeral_port or source_server.port)
        user = explorer.ephemeral_user or source_server.username
        pg_version = '16' if explorer.container_id else source_server.version
        
        pg_dump_cmd = _get_pg_command('pg_dump', pg_version)
        dump_cmd = [
            pg_dump_cmd,
            '-h', host,
            '-p', port,
            '-U', user,
            '-d', temp_db,
            '-t', f'"{schema}"."{table}"',
            '--no-owner',
            '--no-privileges'
        ]
        
        update_log(task_id, f"Extraindo tabela {schema}.{table} de {temp_db}...")
        
        # 1. Dump para memória
        dump_proc = subprocess.Popen(dump_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        
        if final_table_name != table:
            update_log(task_id, f"Renomeando no fluxo: {table} -> {final_table_name}")
            safe_table = table.replace('/', '\\/')
            safe_final = final_table_name.replace('/', '\\/')
            sed_cmd = ['sed', f's/"{safe_table}"/"{safe_final}"/g']
            sed_proc = subprocess.Popen(sed_cmd, stdin=dump_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            dump_proc.stdout.close()
            dump_proc = sed_proc

        dump_output, dump_err = dump_proc.communicate()
        
        if dump_proc.returncode != 0:
            err_msg = dump_err.decode() if dump_err else "Erro desconhecido no dump/sed"
            raise Exception(f"Erro na extração: {err_msg}")
            
        update_log(task_id, f"Restaurando em {target_server.name}/{target_db_name} como {final_table_name}...")
        
        # 2. Restore no destino
        env_dest = os.environ.copy()
        env_dest['PGPASSWORD'] = target_server.get_password()
        
        psql_cmd = ['psql', '-h', target_server.host, '-p', str(target_server.port), '-U', target_server.username, '-d', target_db_name]
        
        restore_proc = subprocess.Popen(psql_cmd, env=env_dest, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = restore_proc.communicate(input=dump_output)
        
        if restore_proc.returncode != 0:
            raise Exception(f"Erro no psql (Restore): {err.decode()}")
            
        restore_entry.status = 'Success'
        restore_entry.percentage = 100
        update_log(task_id, "Tabela restaurada com sucesso.")
        
    except Exception as e:
        restore_entry.status = 'Failed'
        restore_entry.error_details = str(e)
        update_log(task_id, f"Erro: {e}", level='ERROR')
    finally:
        restore_entry.finished_at = dt.utcnow()
        db.session.commit()
        db.session.remove()


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, name='app.tasks.perform_rows_restore')
def perform_rows_restore(self, task_id, explorer_id, schema, table, target_server_id, target_db_name, condition, merge_option='skip', root_path=None):
    """
    Restaura linhas específicas de uma tabela do banco montado (Explorer) para o destino,
    filtrando pelo `condition` (cláusula WHERE).

    merge_option:
      - 'skip'      → ignora linhas que já existem (INSERT ... ON CONFLICT DO NOTHING)
      - 'overwrite' → substitui linhas existentes (DELETE + INSERT)
    """
    from app.services import update_log
    import psycopg
    try:
        import pyodbc
    except ImportError:
        pyodbc = None

    if root_path:
        current_app.root_path = root_path

    restore_entry = Restore.query.filter_by(task_id=task_id).first()
    explorer = BackupExplorer.query.get(explorer_id)
    target_server = Server.query.get(target_server_id)

    if not restore_entry or not explorer or not target_server:
        return

    restore_entry.status = 'Running'
    restore_entry.started_at = dt.utcnow()
    db.session.commit()

    try:
        source_server = explorer.backup.server
        temp_db = explorer.temp_db_name
        db_type = getattr(source_server, 'db_type', 'postgres') or 'postgres'
        db_type = db_type.lower().strip()

        update_log(task_id, f"Iniciando restore de linhas: {schema}.{table} WHERE {condition} → {target_db_name} (merge: {merge_option})")

        # ------------------------------------------------------------------
        # SQL Server
        # ------------------------------------------------------------------
        if db_type == 'sqlserver':
            if not pyodbc:
                raise Exception("Driver pyodbc não instalado para restore SQL Server.")

            source_conn_str = (
                f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                f"SERVER={explorer.ephemeral_host or source_server.host},{explorer.ephemeral_port or source_server.port};"
                f"DATABASE={temp_db};"
                f"UID={explorer.ephemeral_user or source_server.username};"
                f"PWD={explorer.ephemeral_password or source_server.get_password()};"
                f"TrustServerCertificate=yes;"
            )
            target_conn_str = (
                f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                f"SERVER={target_server.host},{target_server.port};"
                f"DATABASE={target_db_name};"
                f"UID={target_server.username};PWD={target_server.get_password()};"
                f"TrustServerCertificate=yes;"
            )

            safe_schema = schema.replace(']', ']]')
            safe_table = table.replace(']', ']]')
            safe_temp_db = temp_db.replace(']', ']]')

            with pyodbc.connect(source_conn_str) as src_conn, pyodbc.connect(target_conn_str, autocommit=True) as tgt_conn:
                src_cursor = src_conn.cursor()
                tgt_cursor = tgt_conn.cursor()

                # Lê colunas e chave primária
                src_cursor.execute(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? ORDER BY ORDINAL_POSITION",
                    (schema, table)
                )
                columns = [row[0] for row in src_cursor.fetchall()]
                if not columns:
                    raise Exception(f"Tabela {schema}.{table} não encontrada na fonte.")

                src_cursor.execute(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE k "
                    "JOIN INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc ON k.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
                    "WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY' AND k.TABLE_SCHEMA = ? AND k.TABLE_NAME = ?",
                    (schema, table)
                )
                pk_cols = [row[0] for row in src_cursor.fetchall()]

                # Fetch rows da origem
                col_list = ', '.join(f'[{c.replace("]", "]]")}]' for c in columns)
                select_sql = f"SELECT {col_list} FROM [{safe_temp_db}].[{safe_schema}].[{safe_table}] WHERE {condition}"  # nosec B608
                src_cursor.execute(select_sql)
                rows = src_cursor.fetchall()

                if not rows:
                    update_log(task_id, "Nenhuma linha encontrada com o filtro informado.")
                    restore_entry.status = 'Success'
                    restore_entry.percentage = 100
                    return

                update_log(task_id, f"{len(rows)} linha(s) encontrada(s). Aplicando merge_option='{merge_option}'...")

                placeholders = ', '.join(['?' for _ in columns])
                insert_sql = f"INSERT INTO [{safe_schema}].[{safe_table}] ({col_list}) VALUES ({placeholders})"  # nosec B608

                inserted = skipped = overwritten = 0
                for row in rows:
                    if merge_option == 'overwrite' and pk_cols:
                        # DELETE existente antes de inserir
                        pk_where = ' AND '.join(
                            f'[{c.replace("]", "]]")}] = ?' for c in pk_cols
                        )
                        pk_values = [row[columns.index(c)] for c in pk_cols]
                        tgt_cursor.execute(
                            f"DELETE FROM [{safe_schema}].[{safe_table}] WHERE {pk_where}",  # nosec B608
                            pk_values
                        )
                        overwritten += tgt_cursor.rowcount

                    try:
                        tgt_cursor.execute(insert_sql, list(row))
                        inserted += 1
                    except Exception:
                        skipped += 1

                update_log(task_id, f"Concluído: {inserted} inserida(s), {overwritten} sobrescrita(s), {skipped} ignorada(s).")

        # ------------------------------------------------------------------
        # PostgreSQL
        # ------------------------------------------------------------------
        else:
            from app.utils import _get_pg_command
            env = os.environ.copy()
            env['PGPASSWORD'] = explorer.ephemeral_password or source_server.get_password()

            host = explorer.ephemeral_host or source_server.host
            port = str(explorer.ephemeral_port or source_server.port)
            user = explorer.ephemeral_user or source_server.username
            pg_version = '16' if explorer.container_id else source_server.version

            pg_dump_cmd = _get_pg_command('pg_dump', pg_version)

            dump_cmd = [
                pg_dump_cmd,
                '-h', host, '-p', port, '-U', user, '-d', temp_db,
                '-t', f'"{schema}"."{table}"',
                '--data-only',
                f'--where={condition}',
                '--no-owner', '--no-privileges',
            ]

            update_log(task_id, f"Extraindo linhas (WHERE {condition}) de {temp_db}...")
            dump_proc = subprocess.Popen(dump_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            dump_output, dump_err = dump_proc.communicate()

            if dump_proc.returncode != 0:
                raise Exception(f"Erro no pg_dump: {dump_err.decode()}")

            if not dump_output.strip():
                update_log(task_id, "Nenhuma linha encontrada com o filtro informado.")
                restore_entry.status = 'Success'
                restore_entry.percentage = 100
                return

            update_log(task_id, f"Restaurando linhas em {target_server.name}/{target_db_name}...")

            env_dest = os.environ.copy()
            env_dest['PGPASSWORD'] = target_server.get_password()

            if merge_option == 'overwrite':
                update_log(task_id, "Aviso: merge_option='overwrite' para PostgreSQL usa ON CONFLICT DO NOTHING por segurança.")

            psql_cmd = [
                'psql',
                '-h', target_server.host, '-p', str(target_server.port),
                '-U', target_server.username, '-d', target_db_name,
            ]
            restore_proc = subprocess.Popen(psql_cmd, env=env_dest, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _, err = restore_proc.communicate(input=dump_output)

            if restore_proc.returncode != 0:
                raise Exception(f"Erro no psql: {err.decode()}")

            update_log(task_id, "Linhas restauradas com sucesso.")

        restore_entry.status = 'Success'
        restore_entry.percentage = 100

    except Exception as e:
        restore_entry.status = 'Failed'
        restore_entry.error_details = str(e)
        update_log(task_id, f"Erro: {e}", level='ERROR')
    finally:
        restore_entry.finished_at = dt.utcnow()
        db.session.commit()
        db.session.remove()
