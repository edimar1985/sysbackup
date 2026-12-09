import os
import time
import shutil
import traceback
import re
import tarfile
from datetime import datetime as dt
from flask import current_app
from celery import shared_task
from celery.exceptions import Retry

from app.models import db, Backup, Restore, Migration, Server


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, max_retries=None, name='app.tasks.perform_migration')
def perform_migration(self, task_id, instance_path, root_path, parallelism, source_version_override, dest_version_override, masking_enabled=False, backup_filename=None):
    from app.services import _get_pg_command, update_log, _calculate_parallelism, apply_masking
    from app.restore_strategies import RestoreStrategyFactory
    from app.backup_strategies import BackupStrategyFactory
    from app.config_utils import get_config
    import psycopg
    from psycopg import OperationalError as PsycopgOperationalError
    from sqlalchemy.exc import OperationalError
    current_app.root_path = root_path
    
    # Workaround: Decode masking flag from dest_version_override if passed via string
    if dest_version_override and '|MASKING' in str(dest_version_override):
        masking_enabled = True
        dest_version_override = str(dest_version_override).replace('|MASKING', '')
        if not dest_version_override: dest_version_override = None

    # --- VERIFICAÇÃO DE CONCORRÊNCIA (ISOLADA PARA MIGRAÇÕES) ---
    try:
        db.session.rollback() # Garante sessão limpa
        max_mig_concurrency = int(get_config('max_concurrency', 2))
        active_migrations = Migration.query.filter(Migration.status.in_(['Running', 'Backing up', 'Restoring']), Migration.task_id != task_id).count()
        
        current_task_status = Migration.query.filter_by(task_id=task_id).with_entities(Migration.status).scalar()
        
        if current_task_status in ['Failed', 'Cancelled', 'Cancelling', 'Success', 'Completed']:
            pass
        elif current_task_status not in ['Running', 'Backing up', 'Restoring'] and active_migrations >= max_mig_concurrency:
            print(f"WORKER: Limite de concorrência de migrações atingido ({active_migrations}/{max_mig_concurrency}). Migração {task_id} reagendada.", flush=True)
            raise self.retry(countdown=20, max_retries=None)
    except Exception as e:
        if isinstance(e, Retry): raise e
        print(f"Erro ao verificar concorrência: {e}", flush=True)
        db.session.rollback()

    log_file = None
    log_filepath = None
    backup_filepath = None
    migration = None
    
    try:
        migration = Migration.query.filter_by(task_id=task_id).first()
        if not migration: return

        if migration.status in ['Failed', 'Cancelled', 'Cancelling', 'Success', 'Completed']:
            print(f"Migration task {task_id} ignorado no worker pois já está com status {migration.status}.", flush=True)
            return

        migration.status = 'Backing up'
        migration.started_at = dt.utcnow()
        db.session.commit()
        db.session.refresh(migration)
        
        log_dir = os.path.join(current_app.instance_path, 'logs', 'migrations')
        os.makedirs(log_dir, exist_ok=True)
        
        safe_db_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', migration.new_db_name)
        log_filename = f"migration_{safe_db_name}_{time.strftime('%Y%m%d-%H%M%S')}.log"
        log_filepath = os.path.join(log_dir, log_filename)
        migration.log_file = log_filename
        migration.log_path = log_dir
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

        # --- ETAPA 1: BACKUP ---
        migration.percentage = 5
        db.session.commit()
        log_and_flush("--- INÍCIO DA MIGRAÇÃO ---")
        log_and_flush(f"Origem: {migration.source_server.name}/{migration.source_database_name}")
        log_and_flush(f"Destino: {migration.destination_server.name}/{migration.new_db_name}")
        log_and_flush("\n--- ETAPA 1: BACKUP ---")

        source_server = migration.source_server
        if not source_server:
            raise Exception("Servidor de origem não encontrado.")
        
        db_name = migration.source_database_name
        
        # Tenta detectar a versão do servidor se não estiver definida
        if not source_version_override and not source_server.version:
            try:
                conn_string_detect = f"host='{source_server.host}' port='{source_server.port}' dbname='postgres' user='{source_server.username}' password='{source_server.get_password()}' connect_timeout=5"
                with psycopg.connect(conn_string_detect) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SHOW server_version")
                        full_version = cur.fetchone()[0]
                        source_server.version = full_version.split(' ')[0].split('.')[0]
                        db.session.commit()
            except Exception as e:
                print(f"Aviso: Falha ao detectar versão do servidor de origem: {e}")
        
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        base_filename = f"migration_{source_server.name}_{db_name}_{timestamp}"

        base_backup_dir = get_config('local_backup_path', '/app/backups')
        migration_dump_dir = os.path.join(base_backup_dir, migration.backup_share_path or "migration_temp")
        os.makedirs(migration_dump_dir, exist_ok=True)
        
        # Se já temos um backup_filename (de uma tentativa anterior), usamos ele
        # Validação: só reutiliza se o arquivo sentinela (.done) confirmar conclusão do dump.
        # Arquivo parcial (dump em andamento) não terá o sentinela e será descartado.
        if backup_filename:
            backup_filepath = os.path.join(migration_dump_dir, backup_filename)
            sentinel_file = backup_filepath + '.done'
            if os.path.exists(backup_filepath) and os.path.exists(sentinel_file):
                log_and_flush(f"Reutilizando backup concluído (confirmado pelo arquivo sentinela): {backup_filename}")
                skip_backup = True
            elif os.path.exists(backup_filepath) and not os.path.exists(sentinel_file):
                log_and_flush(f"Aviso: Arquivo de backup {backup_filename} encontrado mas incompleto (sem sentinela .done). Descartando e iniciando novo backup.")
                # Remove o arquivo parcial corrompido antes de recomeçar
                try:
                    if os.path.isdir(backup_filepath):
                        shutil.rmtree(backup_filepath)
                    else:
                        os.remove(backup_filepath)
                except Exception as e_rm:
                    log_and_flush(f"Aviso ao remover arquivo parcial: {e_rm}")
                skip_backup = False
                backup_filepath = os.path.join(migration_dump_dir, base_filename)
            else:
                log_and_flush(f"Aviso: Arquivo de backup {backup_filename} não encontrado. Iniciando novo backup.")
                skip_backup = False
                backup_filepath = os.path.join(migration_dump_dir, base_filename)
        else:
            backup_filepath = os.path.join(migration_dump_dir, base_filename)
            skip_backup = False
        
        # Configuração de Formato
        export_format = 'directory'
        
        valid_schemas = [s.strip().strip('"').strip("'") for s in migration.schemas.split(',') if s.strip() and s.strip().lower() not in ('null', 'undefined', 'none')] if migration.schemas else []

        if not skip_backup and getattr(source_server, 'db_type', 'postgres') == 'postgres' and valid_schemas:
            log_and_flush("Modo de Migração por Schema detectado: Usando formato SQL Plano (Plain Text) para compatibilidade entre versões.")
            export_format = 'plain'
            backup_filepath += '.sql'

        # --- LÓGICA DE BACKUP (Polimórfica) ---
        source_db_type = getattr(source_server, 'db_type', 'postgres')
        
        # Otimização: Reaproveitar backup de tentativa anterior que falhou apenas no Restore
        if not skip_backup and migration.backup_filename:
            possible_backup_path = os.path.join(migration_dump_dir, migration.backup_filename)
            sentinel_file = possible_backup_path + '.done'
            # Se for um diretório (formato directory do pg_dump -Fd), os.path.exists funciona igual
            if os.path.exists(possible_backup_path) and os.path.exists(sentinel_file):
                log_and_flush(f"Backup anterior encontrado e intacto ({migration.backup_filename}). Reaproveitando para o restore e pulando a etapa 1!")
                backup_filepath = possible_backup_path
                skip_backup = True
        
        if not skip_backup:
            # Verifica se usa Agente (Lógica espelhada de perform_backup para consistência)
            if source_server.use_agent and source_server.agent_url:
                from app.utils import is_safe_url
                if not is_safe_url(source_server.agent_url):
                    raise Exception("URL do Agente de origem insegura bloqueada (Prevenção SSRF).")

                log_and_flush(f"Usando Agente de Backup na Origem: {source_server.agent_url}")
                import requests
                
                # Garante que o destino local é um diretório para receber o arquivo
                if not os.path.exists(os.path.dirname(backup_filepath)):
                    os.makedirs(os.path.dirname(backup_filepath), exist_ok=True)
                
                ext = '.bak' if source_db_type == 'sqlserver' else '.dump'
                if source_db_type == 'postgres' and getattr(source_server, 'mode', 'logical') == 'physical':
                        ext = '.tar.gz'
                
                filename_agent = f"{base_filename}{ext}"
                final_local_path = os.path.join(migration_dump_dir, filename_agent)
                backup_filepath = final_local_path # Atualiza para o restore usar depois
                
                agent_token = source_server.get_agent_token()
                headers = {'X-Agent-Token': agent_token}
                payload = {
                    'db_name': db_name,
                    'db_type': source_db_type,
                    'mode': 'full' if source_db_type == 'sqlserver' else 'logical',
                    'compression': 'gzip',
                    'options': {
                        'username': source_server.username,
                        'password': source_server.get_password(),
                        'host': 'localhost',
                        'port': source_server.port
                    }
                }
                
                try:
                    log_and_flush("TÚNEL NATIVO (Veeam-Style): Solicitando backup ao agente via API HTTP (requests)...")
                    
                    with requests.post(f"{source_server.agent_url.rstrip('/')}/backup", json=payload, headers=headers, stream=True, timeout=(10, None)) as r:
                        r.raise_for_status()
                        last_commit = time.time()
                        with open(final_local_path, 'wb') as f:
                            for chunk in r.iter_content(chunk_size=8192):
                                if chunk:
                                    f.write(chunk)
                                    if time.time() - last_commit > 30:
                                        db.session.commit()
                                        last_commit = time.time()
                        
                    log_and_flush(f"Backup recebido do agente com sucesso (Túnel Nativo).")
                except Exception as e:
                    raise Exception(f"Falha no backup via Agente: {e}")
            else:
                if source_server.use_agent:
                    log_and_flush("Aviso: Configuração de Agente incompleta (URL ausente). Tentando método padrão (Direct/SSH)...")

                log_and_flush(f"Usando estratégia de backup (Direct/SSH) para: {source_db_type}")
                backup_strategy = BackupStrategyFactory.get_strategy(source_db_type)

                # Ajuste de extensão para SQL Server via Strategy
                if source_db_type == 'sqlserver' and not backup_filepath.endswith('.bak'):
                    backup_filepath += '.bak'

                # Commit a transação antes de rodar um backup longo para liberar conexões ociosas
                db.session.commit()
                backup_strategy.perform_backup(
                    server=source_server,
                    db_name=db_name,
                    backup_filepath=backup_filepath,
                    log_callback=log_and_flush,
                    mode='full' if source_db_type == 'sqlserver' else 'logical',
                    version_to_use=source_version_override or source_server.version,
                    parallelism=parallelism,
                    task_id=self.request.id,
                    new_backup=None,
                    instance_path=instance_path,
                    schemas=valid_schemas if valid_schemas else None,
                    export_format=export_format
                )
            
            # Salva o nome do arquivo no banco para futuras retentativas
            migration.backup_filename = os.path.basename(backup_filepath)
            db.session.commit()
            log_and_flush("Backup de origem concluído com sucesso.")
            # Cria o arquivo sentinela para confirmar que o dump foi concluído com sucesso
            # Este arquivo é verificado na próxima tentativa para distinguir dumps completos de parciais
            sentinel_file = backup_filepath + '.done'
            try:
                with open(sentinel_file, 'w') as sf:
                    sf.write(time.strftime("%Y-%m-%d %H:%M:%S"))
                log_and_flush(f"Arquivo sentinela criado: {os.path.basename(sentinel_file)}")
            except Exception as e_sentinel:
                log_and_flush(f"Aviso: Falha ao criar arquivo sentinela: {e_sentinel}")
        else:
            log_and_flush("Etapa de backup pulada (Arquivo reutilizado).")
        
        # --- ETAPA 2: RESTORE ---
        migration.status = 'Restoring'
        migration.percentage = 50
        db.session.commit()
        log_and_flush("\n--- ETAPA 2: RESTORE ---")

        dest_server = migration.destination_server
        dest_db_type = getattr(dest_server, 'db_type', 'postgres')
        
        if dest_server.use_agent and not dest_server.agent_url:
             log_and_flush("Aviso: Agente de destino ativo mas sem URL. O restore pode falhar se não houver SSH.")

        log_and_flush(f"Usando estratégia de restore para: {dest_db_type}")
        restore_strategy = RestoreStrategyFactory.get_strategy(dest_db_type)

        # Ajusta o caminho do backup para o restore, especialmente para SQL Server
        path_for_restore = backup_filepath
        if source_db_type == 'sqlserver':
            if os.path.isdir(backup_filepath):
                bak_files = [f for f in os.listdir(backup_filepath) if f.lower().endswith('.bak')]
                if not bak_files:
                    raise Exception("Arquivo .bak da migração não encontrado após o backup do SQL Server.")
                path_for_restore = os.path.join(backup_filepath, bak_files[0])
                log_and_flush(f"Arquivo de backup para restore localizado: {path_for_restore}")
            # Se for Postgres Plain Text (.sql), o backup_filepath já aponta para o arquivo correto
            elif source_db_type == 'postgres' and export_format == 'plain':
                path_for_restore = backup_filepath
                
            # Se não for diretório, assume que backup_filepath já é o arquivo (caso do agente)

        # Escolhe a maior versão de utilitários PostgreSQL disponível entre a origem e o destino
        src_ver = source_version_override or (source_server.version if source_server else None)
        dst_ver = dest_version_override or (dest_server.version if dest_server else None)
        
        def _get_major_version_num(v):
            try:
                match = re.search(r'(\d+)', str(v))
                return int(match.group(1)) if match else 0
            except:
                return 0
                
        best_version = src_ver if _get_major_version_num(src_ver) >= _get_major_version_num(dst_ver) else dst_ver

        # Commit a transação antes de rodar um restore longo para liberar conexões ociosas
        db.session.commit()
        restore_strategy.perform_restore(
            server=dest_server,
            new_db_name=migration.new_db_name,
            db_owner=migration.new_db_owner,
            backup_filepath=path_for_restore,
            log_callback=log_and_flush,
            parallelism=parallelism,
            version_to_use=best_version,
            task_id=self.request.id
        )

        # --- ETAPA 3: MASCARAMENTO ---
        if masking_enabled and dest_server.masking_policy_id:
            if dest_server.environment == 'Development':
                apply_masking(dest_server.id, migration.new_db_name, dest_server.masking_policy_id, log_callback=log_and_flush)
            else:
                log_and_flush(f"AVISO: Mascaramento ignorado. O servidor de destino '{dest_server.name}' não é de Desenvolvimento (Ambiente: {dest_server.environment}).")

        # --- ETAPA 4: OTIMIZAÇÃO PÓS-MIGRAÇÃO (VACUUM ANALYZE) ---
        if dest_db_type == 'postgres':
            log_and_flush("\n--- OTIMIZAÇÃO PÓS-MIGRAÇÃO ---")
            log_and_flush(f"Executando VACUUM ANALYZE no banco '{migration.new_db_name}'...")
            try:
                conn_string_new_db = f"host='{dest_server.host}' port='{dest_server.port}' dbname='{migration.new_db_name}' user='{dest_server.username}' password='{dest_server.get_password()}'"
                with psycopg.connect(conn_string_new_db, connect_timeout=10) as conn:
                    conn.autocommit = True
                    with conn.cursor() as cur:
                        cur.execute("VACUUM ANALYZE")
                log_and_flush("VACUUM ANALYZE concluído com sucesso.")
            except Exception as e:
                log_and_flush(f"Aviso: Falha ao executar VACUUM ANALYZE: {e}")

        migration.status = 'Success'
        migration.percentage = 100
        log_and_flush("\n--- MIGRAÇÃO CONCLUÍDA COM SUCESSO ---")

    except (OperationalError, psycopg.OperationalError) as e:
        print(f"Erro de conexão (OperationalError) na task {task_id}: {e}. Abortando migração...", flush=True)
        try: db.session.rollback()
        except: pass
        if migration:
            migration.status = 'Failed'
            migration.error_details = f"Falha de conexão (o servidor banco de dados pode ter reiniciado ou caído): {str(e)}"
            try: db.session.commit()
            except: pass
        if log_file: 
            try: log_file.write(f"\n--- ERRO FATAL DE CONEXÃO ---\n{e}\n")
            except: pass
    
    except Exception as e:
        db.session.rollback()
        print(f"ERRO FATAL NA TASK DE MIGRAÇÃO {task_id}: {e}", flush=True)
        traceback.print_exc()
        if migration:
            migration.status = 'Failed'
            migration.error_details = str(e)
            try: db.session.commit()
            except: pass
        if log_file: log_and_flush(f"Erro: {e}")
    finally:
        if log_file: 
            log_file.close()
        
        # Salva o log completo no banco de dados para evitar perda em caso de reinicialização do container
        try:
            if migration and log_filepath and os.path.exists(log_filepath):
                with open(log_filepath, 'r', encoding='utf-8', errors='ignore') as f:
                    f.seek(0, os.SEEK_END)
                    file_size = f.tell()
                    # Limite elevado para 20MB no banco de dados
                    max_db_log_bytes = 20 * 1024 * 1024
                    if file_size > max_db_log_bytes:
                        f.seek(file_size - max_db_log_bytes)
                        full_log_content = "... [LOG TRUNCADO NO BANCO (>20MB)] ...\n" + f.read()
                    else:
                        f.seek(0)
                        full_log_content = f.read()
                if full_log_content.strip():
                    update_log(task_id, full_log_content, level='INFO')
                    db.session.commit()
        except Exception as log_err:
            print(f"WORKER: Erro ao salvar log de migração {task_id} no banco: {log_err}", flush=True)

        try:
            if migration:
                now = dt.utcnow()
                if migration.started_at and now < migration.started_at:
                    now = migration.started_at
                migration.finished_at = now
                db.session.commit()
        except Exception as e:
            print(f"Erro ao finalizar task de migração {task_id}: {e}", flush=True)
            db.session.rollback()
        # Limpeza robusta: Só remove o arquivo se a migração foi um SUCESSO.
        # Se falhou, mantemos para o botão 'Retentar' reutilizar.
        if migration and migration.status == 'Success' and backup_filepath and os.path.exists(backup_filepath):
            if os.path.isdir(backup_filepath):
                shutil.rmtree(backup_filepath)
            else:
                os.remove(backup_filepath)
            # Remove o arquivo sentinela junto com o backup
            sentinel_file = backup_filepath + '.done'
            if os.path.exists(sentinel_file):
                try:
                    os.remove(sentinel_file)
                except Exception:
                    pass
        db.session.remove()


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, name='app.tasks.perform_data_migration')
def perform_data_migration(self, task_id, source_server_id, source_db, dest_server_id, new_db_name, instance_path, root_path, source_schema=None, dest_schema=None, selected_tables=None, convert_empty_to_null=False, truncate_dest=False, column_mapping=None, ignore_duplicates=False, ai_type_mapping=None):
    from app.services import _get_sqlalchemy_uri, update_log
    from app.migration_strategies import HeterogeneousMigrationStrategy
    import psycopg
    
    current_app.instance_path = instance_path
    current_app.root_path = root_path
    
    migration = None
    log_file = None

    if source_schema in ('all', 'todos', ''):
        source_schema = None
    if dest_schema in ('all', 'todos', ''):
        dest_schema = None

    try:
        migration = Migration.query.filter_by(task_id=task_id).first()
        if not migration: 
            print(f"Migration task {task_id} not found in DB.")
            return

        # --- SETUP LOGGING ---
        log_dir = os.path.join(current_app.instance_path, 'logs', 'data_migrations')
        os.makedirs(log_dir, exist_ok=True)
        safe_db_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', new_db_name)
        log_filename = f"datamig_{safe_db_name}_{dt.now().strftime('%Y%m%d-%H%M%S')}.log"
        log_filepath = os.path.join(log_dir, log_filename)
        
        migration.log_file = log_filename
        migration.log_path = log_dir
        
        migration.status = 'Running'
        migration.started_at = dt.utcnow()
        db.session.commit()

        try:
            log_file = open(log_filepath, 'w', encoding='utf-8')
        except Exception as e:
            print(f"Erro ao criar arquivo de log: {e}")

        def log_wrapper(msg):
            timestamp = dt.now().strftime("[%Y-%m-%d %H:%M:%S]")
            if log_file:
                try:
                    log_file.write(f"{timestamp} {msg}\n")
                    log_file.flush()
                except: pass
            update_log(task_id, msg)

        log_wrapper(f"Iniciando migração de dados: {source_db} -> {new_db_name}")
        log_wrapper(f"Task ID: {task_id}")

        source_server = Server.query.get(source_server_id)
        dest_server = Server.query.get(dest_server_id)
        
        log_wrapper(f"Origem: {source_server.name} ({source_server.host})")
        log_wrapper(f"Destino: {dest_server.name} ({dest_server.host})")

        src_uri = _get_sqlalchemy_uri(source_server, source_db)
        
        # 1. Criar banco destino (se Postgres)
        if getattr(dest_server, 'db_type', 'postgres') == 'postgres':
            log_wrapper("Verificando banco de dados de destino (PostgreSQL)...")
            conn_str = f"host='{dest_server.host}' port='{dest_server.port}' dbname='postgres' user='{dest_server.username}' password='{dest_server.get_password()}'"
            try:
                with psycopg.connect(conn_str, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(new_db_name)))
                        log_wrapper(f"Banco de dados '{new_db_name}' criado no destino.")
            except psycopg.errors.DuplicateDatabase:
                log_wrapper(f"Banco de dados '{new_db_name}' já existe no destino. Continuando...")
            except Exception as e:
                raise Exception(f"Erro ao criar banco destino: {e}")

        elif getattr(dest_server, 'db_type', 'postgres') == 'sqlserver':
            log_wrapper("Verificando banco de dados de destino (SQL Server)...")
            try:
                import pyodbc
                dest_port = dest_server.port or 1433
                dest_host_str = str(dest_server.host or '').strip()
                dest_server_spec = dest_host_str if (',' in dest_host_str or '\\' in dest_host_str) else f"{dest_host_str},{dest_port}"
                conn_str_master = (
                    f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                    f"SERVER={dest_server_spec};"
                    f"DATABASE=master;"
                    f"UID={dest_server.username};PWD={dest_server.get_password()};"
                    f"Encrypt=Optional;"
                    f"TrustServerCertificate=yes;"
                    f"Connection Timeout=15;"
                )
                with pyodbc.connect(conn_str_master, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        # Verifica se o banco existe
                        cur.execute("SELECT name FROM sys.databases WHERE name = ?", (new_db_name,))
                        if not cur.fetchone():
                            safenewdb = new_db_name.replace(']', ']]')
                            cur.execute(f"CREATE DATABASE [{safenewdb}]")  # nosec B608
                            log_wrapper(f"Banco de dados '{new_db_name}' criado no destino (SQL Server).")
                        else:
                            log_wrapper(f"Banco de dados '{new_db_name}' já existe no destino. Continuando...")
            except Exception as e:
                raise Exception(f"Erro ao criar banco destino SQL Server: {e}")

        dest_uri = _get_sqlalchemy_uri(dest_server, new_db_name)
        
        # Cria schema no destino se necessário (Postgres)
        if dest_schema and getattr(dest_server, 'db_type', 'postgres') == 'postgres':
            try:
                # Usa conexão direta para criar schema
                conn_str_dest = f"host='{dest_server.host}' port='{dest_server.port}' dbname='{new_db_name}' user='{dest_server.username}' password='{dest_server.get_password()}'"
                with psycopg.connect(conn_str_dest, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute(psycopg.sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(psycopg.sql.Identifier(dest_schema)))
                        log_wrapper(f"Schema '{dest_schema}' verificado/criado no destino.")
            except Exception as e:
                log_wrapper(f"Aviso: Falha ao criar schema '{dest_schema}': {e}")

        # 2. Executar Migração
        log_wrapper("Inicializando estratégia de migração heterogênea...")
        strategy = HeterogeneousMigrationStrategy(src_uri, dest_uri)
        
        if selected_tables and len(selected_tables) > 0:
            tables = selected_tables
            log_wrapper(f"Migrando {len(tables)} tabelas selecionadas do schema '{source_schema or 'default'}'.")
        else:
            log_wrapper("Listando tabelas da origem...")
            tables = strategy.get_source_tables(schema=source_schema)
            log_wrapper(f"Tabelas encontradas na origem ({source_schema or 'default'}): {len(tables)}")
        
        for i, table in enumerate(tables):
            log_wrapper(f"--- Processando tabela {i+1}/{len(tables)}: {table} ---")
            
            # Extrai mapeamento específico para esta tabela, se houver
            table_mapping = column_mapping.get(table) if column_mapping else None
            table_type_mapping = ai_type_mapping.get(table) if ai_type_mapping else None
            
            # Passa o schema selecionado para que o SQLAlchemy saiba onde buscar a tabela
            strategy.migrate_table(table, schema=source_schema, dest_schema=dest_schema, log_callback=log_wrapper, convert_empty_to_null=convert_empty_to_null, truncate_dest=truncate_dest, column_mapping=table_mapping, ignore_duplicates=ignore_duplicates, type_mapping=table_type_mapping)
            # Atualiza progresso
            migration.percentage = int(((i + 1) / len(tables)) * 100)
            db.session.commit()

        migration.status = 'Success'
        migration.finished_at = dt.utcnow()
        log_wrapper("Migração de dados concluída com sucesso!")
        
    except Exception as e:
        print(f"Erro fatal na task de migração {task_id}: {e}", flush=True)
        traceback.print_exc()
        try: db.session.rollback()
        except: pass

        if migration:
            try:
                migration.status = 'Failed'
                migration.error_details = str(e)
                migration.finished_at = dt.utcnow()
                db.session.commit()
            except Exception as inner_e:
                print(f"Erro ao atualizar status para Failed: {inner_e}", flush=True)
                try:
                    db.session.rollback()
                    migration = Migration.query.get(migration.id)
                    if migration:
                        migration.status = 'Failed'
                        migration.error_details = str(e)
                        migration.finished_at = dt.utcnow()
                        db.session.commit()
                except: pass

            try:
                if 'log_wrapper' in locals():
                    log_wrapper(f"Erro fatal na migração: {e}")
                    log_wrapper(traceback.format_exc())
                else:
                    update_log(task_id, f"Erro fatal na migração: {e}", level='ERROR')
            except: pass
    finally:
        if log_file:
            try: log_file.close()
            except: pass
            
        try:
            if migration:
                try:
                    if migration not in db.session:
                        migration = Migration.query.get(migration.id)
                except Exception:
                    db.session.rollback()
                    migration = Migration.query.get(migration.id)

                if migration:
                    if migration.status in ['Running', 'Backing up', 'Restoring']:
                        migration.status = 'Failed'
                        if not migration.error_details:
                            migration.error_details = "Tarefa abortada inesperadamente."
                    db.session.commit()
        except Exception as e:
            print(f"Erro ao finalizar task de migração {task_id}: {e}", flush=True)
            try: db.session.rollback()
            except: pass

        try: db.session.remove()
        except: pass
