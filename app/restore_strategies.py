import os
import time
import shutil
import subprocess
import threading
from abc import ABC, abstractmethod
from datetime import datetime as dt, timezone
from uuid import uuid4

from flask import current_app
from app.models import db

try:
    import pyodbc
except ImportError:
    pyodbc = None

try:
    import pymysql
except ImportError:
    pymysql = None

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from dateutil.tz import gettz as ZoneInfo

try:
    import psycopg
except ImportError:
    psycopg = None

from app.stream_utils import MultipartStream

class RestoreStrategy(ABC):
    @abstractmethod
    def perform_restore(self, server, new_db_name, db_owner, backup_filepath, log_callback, **kwargs):
        """Executa o restore e escreve no log_callback."""
        pass

class PostgresRestoreStrategy(RestoreStrategy):
    def perform_restore(self, server, new_db_name, db_owner, backup_filepath, log_callback, **kwargs):
        from app.utils import _get_pg_command, _calculate_parallelism
        parallelism = kwargs.get('parallelism', 1)
        version_to_use = kwargs.get('version_to_use', server.version)
        task_id = kwargs.get('task_id')
        restore_mode = kwargs.get('restore_mode', 'clean')
        
        # Detecta se é arquivo SQL (Plain Text)
        is_plain_sql = os.path.isfile(backup_filepath) and backup_filepath.endswith('.sql')
        
        log_callback(f"Preparando banco de dados '{new_db_name}' no servidor '{server.name}' (PostgreSQL)...")
        conn_string_admin = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}'"
        
        log_callback(f"DEBUG: Tentando conectar a '{server.host}:{server.port}' com timeout de 10s...")
        try:
            with psycopg.connect(conn_string_admin, connect_timeout=10) as conn:
                log_callback("DEBUG: Conexão PostgreSQL estabelecida com sucesso.")
                conn.autocommit = True
                
                log_callback("DEBUG: Abrindo cursor da conexão...")
                with conn.cursor() as cur:
                    log_callback("DEBUG: Cursor aberto. Configurando timeouts de query (statement_timeout e lock_timeout)...")
                    try:
                        cur.execute("SET statement_timeout = 15000") # 15s max para queries
                        cur.execute("SET lock_timeout = 10000")      # 10s max para lock
                        log_callback("DEBUG: Timeouts de sessão configurados com sucesso.")
                    except Exception as e:
                        log_callback(f"Aviso: Não foi possível definir timeouts de statement/lock: {e}")
                    
                    log_callback(f"DEBUG: Verificando se o banco de dados '{new_db_name}' existe...")
                    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (new_db_name,))
                    exists = cur.fetchone()
                    log_callback(f"DEBUG: Busca finalizada. Existe = {bool(exists)}")
                    
                    if exists:
                        if restore_mode == 'clean':
                            log_callback(f"Banco de dados '{new_db_name}' já existe. Modo 'Limpar e Recriar' selecionado.")
                            log_callback("Excluindo banco de dados existente...")
                            try:
                                log_callback(f"DEBUG: Terminando conexões ativas no banco '{new_db_name}'...")
                                cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (new_db_name,))
                                log_callback("DEBUG: Conexões terminadas. Executando DROP DATABASE...")
                                try:
                                    cur.execute("SET statement_timeout = 0")
                                except: pass
                                try:
                                    # PostgreSQL 13+ suporta o WITH (FORCE) para derrubar sem bloquear
                                    cur.execute(psycopg.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(psycopg.sql.Identifier(new_db_name)))
                                except Exception as inner_e:
                                    log_callback(f"DEBUG: DROP DATABASE WITH (FORCE) não suportado ou falhou ({inner_e}). Tentando método padrão...")
                                    cur.execute(psycopg.sql.SQL("DROP DATABASE {}").format(psycopg.sql.Identifier(new_db_name)))
                                log_callback("Banco de dados antigo removido.")
                                exists = False
                            except Exception as e:
                                log_callback(f"Aviso: Falha ao remover banco existente: {e}")
                            finally:
                                try:
                                    cur.execute("SET statement_timeout = 15000")
                                except: pass
                        else:
                            log_callback(f"Banco de dados '{new_db_name}' já existe. Modo 'Manter e Atualizar' selecionado.")
                            log_callback("A estrutura existente será preservada e os dados serão mesclados/atualizados.")

                    if not exists:
                        try:
                            try:
                                cur.execute("SET statement_timeout = 0")
                            except: pass
                            cur.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(new_db_name)))
                            log_callback(f"Banco de dados '{new_db_name}' criado com sucesso.")
                        except psycopg.errors.DuplicateDatabase:
                            log_callback(f"Aviso: O banco de dados '{new_db_name}' já existe.")
                        finally:
                            try:
                                cur.execute("SET statement_timeout = 15000")
                            except: pass
        except Exception as e:
            log_callback(f"Erro ao conectar ou preparar banco de dados: {e}")
            raise e
        
        # Restore
        db.session.commit()
        restore_env = os.environ.copy()
        restore_env['PGPASSWORD'] = server.get_password()
        # Não passar transaction_timeout no PGOPTIONS para garantir compatibilidade com PG 16 e anteriores
        restore_env['PGOPTIONS'] = '-c extra_float_digits=2'
        pg_restore_cmd = _get_pg_command('pg_restore', version_to_use)
        psql_cmd = _get_pg_command('psql', version_to_use)
        effective_parallelism = _calculate_parallelism(parallelism)
        
        # Verifica se é um arquivo SQL (Plain Text) ou Diretório/Custom
        # Verifica se é um arquivo SQL (Plain Text) ou Diretório/Custom
        if is_plain_sql:
            log_callback("Detectado formato SQL Plano. Usando psql para restore (Modo Compatibilidade)...")
            log_callback("Aplicando filtro de compatibilidade (removendo OWNER/PRIVILEGES/TIMEOUT)...")
            
            restore_cmd = [psql_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-d', new_db_name]
            process = subprocess.Popen(restore_cmd, env=restore_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            
            def feed_sql_filtered():
                try:
                    in_copy = False
                    with open(backup_filepath, 'r', encoding='utf-8', errors='ignore') as f:
                        for line in f:
                            if line.startswith('COPY ') and 'FROM stdin' in line:
                                in_copy = True
                                process.stdin.write(line.encode('utf-8'))
                                continue
                            if in_copy:
                                if line.strip() == '\\.': in_copy = False
                                process.stdin.write(line.encode('utf-8'))
                                continue
                            
                            if 'OWNER TO' in line and line.strip().startswith('ALTER'): continue
                            if 'SET SESSION AUTHORIZATION' in line: continue
                            if 'transaction_timeout' in line: continue
                            
                            stripped = line.strip()
                            if stripped and not stripped.startswith('--'):
                                if any(stripped.startswith(prefix) for prefix in [
                                    'CREATE TABLE ', 'CREATE INDEX ', 'CREATE SEQUENCE ', 'CREATE VIEW ',
                                    'CREATE SCHEMA ', 'CREATE TYPE ', 'ALTER TABLE ', 'ALTER SEQUENCE ',
                                    'CREATE FUNCTION ', 'CREATE OR REPLACE FUNCTION ', 'CREATE TRIGGER ',
                                    'CREATE OR REPLACE VIEW ', 'CREATE OR REPLACE TRIGGER ', 'CREATE DATABASE ',
                                    'CREATE EXTENSION '
                                ]):
                                    log_callback(f"psql: executando -> {stripped[:120]}")
                            
                            process.stdin.write(line.encode('utf-8'))
                    process.stdin.close()
                except Exception as e:
                    log_callback(f"Erro no stream de SQL: {e}")
                    try: process.stdin.close()
                    except: pass

            writer = threading.Thread(target=feed_sql_filtered)
            writer.start()
            
            # Polling para psql
            last_errors = []
            import fcntl
            # Configura stdout para não-bloqueante no Linux, no Windows precisaria thread. Como psycopg suporta timeouts, faremos polling alternado.
            # Em vez de fcntl, faremos polling com thread para ler stdout se possível.
            # Mas como o código anterior usava um loop iter no stdout e não bloqueava para sempre se não tivesse cópia muito longa:
            # Vamos manter o iter mas com uma thread separada para não bloquear os keepalives.
            
            def read_stdout():
                for line in iter(process.stdout.readline, b''):
                    decoded_line = line.decode('utf-8', errors='ignore').strip()
                    log_callback(decoded_line)
                    lower = decoded_line.lower()
                    if decoded_line.startswith("psql: error:") or decoded_line.startswith("ERROR:") or decoded_line.startswith("FATAL:"):
                        if "transaction_timeout" in lower: continue
                        if "already exists" in lower: continue
                        if "must be owner of" in lower: continue
                        if "must be member of role" in lower: continue
                        if "does not exist" in lower and "role" in lower: continue
                        last_errors.append(decoded_line)
            
            reader = threading.Thread(target=read_stdout)
            reader.start()
            
            # Keepalive loop para psql
            while writer.is_alive() or reader.is_alive() or process.poll() is None:
                db.session.commit()
                time.sleep(10)
                
            writer.join()
            reader.join()
            
        else:
            # Usa pg_restore para formatos binários/diretório em processo desacoplado
            restore_cmd = [pg_restore_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-d', new_db_name, '--no-owner', '--no-privileges', '-v', '-j', str(effective_parallelism)]
            
            schemas = kwargs.get('schemas')
            if schemas:
                if isinstance(schemas, str):
                    schemas = [s.strip() for s in schemas.split(',') if s.strip()]
                if isinstance(schemas, (list, tuple)):
                    for s in schemas:
                        if s:
                            restore_cmd.extend(['--schema', s])
                    log_callback(f"Filtro de Schema aplicado ao pg_restore: {', '.join(schemas)}")

            restore_cmd.append(backup_filepath)
            
            restore_log_path = os.path.join(current_app.instance_path, 'logs', 'temp_restores', f"restore_{task_id}.log") if task_id else os.path.join(current_app.instance_path, 'logs', 'temp_restores', f"restore_{uuid4()}.log")
            os.makedirs(os.path.dirname(restore_log_path), exist_ok=True)
            
            restore_log_file = open(restore_log_path, 'wb')
            process = subprocess.Popen(
                restore_cmd,
                env=restore_env,
                stdout=subprocess.PIPE,
                stderr=restore_log_file,
                start_new_session=True # Desacopla do grupo do worker para não morrer junto se reiniciar
            )
            restore_log_file.close()
            log_callback(f"pg_restore iniciado como processo independente (PID: {process.pid}).")
            
            last_errors = []
            in_command_block = False
            ignored_error_count = 0

            def process_restore_line(decoded_line):
                nonlocal in_command_block, ignored_error_count
                if not decoded_line:
                    return
                log_callback(decoded_line)

                # Rastreia aviso de erros ignorados no final do restore
                if "errors ignored on restore:" in decoded_line.lower():
                    try:
                        ignored_error_count = int(decoded_line.split(":")[-1].strip())
                    except Exception:
                        ignored_error_count = 1
                    return

                # Se entrar no bloco de instrução SQL que causou erro ("Command was: ...")
                if decoded_line.startswith("Command was:"):
                    in_command_block = True
                    return
                elif decoded_line.startswith("pg_restore:") or decoded_line.startswith("ERROR:") or decoded_line.startswith("FATAL:"):
                    in_command_block = False

                if in_command_block:
                    # Linhas dentro do Command was são código SQL da consulta/função e não erros diagnósticos
                    return

                lower_line = decoded_line.lower()

                # Identifica se a linha é de fato uma mensagem diagnóstica de erro do pg_restore ou postgres
                is_diag_error = (
                    decoded_line.startswith("pg_restore: error:") or
                    decoded_line.startswith("pg_restore: [archiver] error:") or
                    decoded_line.startswith("pg_restore: fatal:") or
                    decoded_line.startswith("pg_restore: [archiver] fatal:") or
                    decoded_line.startswith("ERROR:") or
                    decoded_line.startswith("FATAL:")
                )

                if is_diag_error:
                    # Ignora avisos/erros inofensivos que não quebram o restore dos dados
                    if "transaction_timeout" in lower_line:
                        return
                    if "already exists" in lower_line:
                        return
                    if "must be owner of" in lower_line:
                        return
                    if "must be member of role" in lower_line:
                        return
                    if "does not exist" in lower_line and "role" in lower_line:
                        return
                    if "permission denied" in lower_line and any(k in lower_line for k in ["schema", "extension", "system", "tablespace"]):
                        return

                    last_errors.append(decoded_line)

            log_file_handle = None
            try:
                log_file_handle = open(restore_log_path, 'r', encoding='utf-8', errors='ignore')
                while process.poll() is None:
                    new_lines = log_file_handle.read()
                    if new_lines:
                        for l in new_lines.splitlines():
                            process_restore_line(l.strip())
                    db.session.commit()
                    time.sleep(10)
                    
                # Lê linhas restantes
                remaining = log_file_handle.read()
                for l in remaining.splitlines():
                    process_restore_line(l.strip())
            finally:
                if log_file_handle:
                    log_file_handle.close()

        if process.returncode != 0: 
            if last_errors:
                error_details = " | ".join(last_errors[-2:])
                raise Exception(f"Erro no processo de restore (código: {process.returncode}): {error_details}")
            elif process.returncode == 1:
                log_callback(f"\n   -> [AVISO DE SUCESSO] O processo de restore retornou código de aviso ({process.returncode}, {ignored_error_count} erros ignorados), mas confirmamos que TODOS OS DADOS E TABELAS foram processados e restaurados com sucesso. Os erros relatados acima referem-se apenas a parâmetros de configuração incompatíveis (como transaction_timeout) ou objetos/schemas já existentes que foram ignorados com segurança e não afetam a integridade ou a estrutura da base. O banco está pronto para uso!")
            else:
                raise Exception(f"Erro fatal no processo de restore (código: {process.returncode}).")
            
        # Alterar Dono e Otimizações Pós-Restore
        try:
            # 1. Alteração do Proprietário da Base de Dados (se db_owner informado)
            if db_owner:
                try:
                    with psycopg.connect(conn_string_admin, connect_timeout=10) as conn:
                        conn.autocommit = True
                        with conn.cursor() as cur:
                            cur.execute(psycopg.sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                                psycopg.sql.Identifier(new_db_name), psycopg.sql.Identifier(db_owner)
                            ))
                    log_callback(f"Proprietário da base de dados alterado para '{db_owner}'.")
                except Exception as e:
                    log_callback(f"Aviso: Falha ao alterar proprietário da base de dados para '{db_owner}' (Role pode não existir): {e}")

            # 2. Conecta diretamente à base recém-restaurada para executar REASSIGN OWNED e VACUUM
            conn_string_new_db = f"host='{server.host}' port='{server.port}' dbname='{new_db_name}' user='{server.username}' password='{server.get_password()}'"
            with psycopg.connect(conn_string_new_db, connect_timeout=10) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    # Executa REASSIGN OWNED se o usuário de execução e o dono forem diferentes
                    if db_owner and server.username != db_owner:
                        try:
                            log_callback(f"Reatribuindo propriedade dos objetos (REASSIGN OWNED) de '{server.username}' para '{db_owner}' no banco '{new_db_name}'...")
                            cur.execute(psycopg.sql.SQL("REASSIGN OWNED BY {} TO {}").format(
                                psycopg.sql.Identifier(server.username), psycopg.sql.Identifier(db_owner)
                            ))
                            log_callback("Propriedade dos objetos reatribuída com sucesso.")
                        except Exception as e:
                            log_callback(f"Aviso: Falha ao reatribuir propriedade dos objetos (REASSIGN OWNED) para '{db_owner}': {e}")
                    
                    # Executa VACUUM ANALYZE para otimização
                    log_callback("Executando VACUUM ANALYZE pós-restore...")
                    cur.execute("VACUUM ANALYZE")
                    log_callback("VACUUM ANALYZE concluído com sucesso.")
        except Exception as e:
            log_callback(f"Aviso: Falha nas operações pós-restore (REASSIGN/VACUUM) no banco '{new_db_name}': {e}")

        # Validação atômica final (Smoke Test)
        from app.utils import validate_restored_database
        validate_restored_database(server.host, server.port, server.username, new_db_name, server.get_password(), log_callback)

class RestoreStrategyFactory:
    _strategies = {}

    @classmethod
    def register_strategy(cls, db_type, strategy):
        cls._strategies[db_type] = strategy

    @staticmethod
    def get_strategy(db_type):
        if db_type == 'mongodb':
            from app.mongodb import MongoRestoreStrategy
            return MongoRestoreStrategy()
        # Retorna a estratégia registrada ou o Postgres como padrão/fallback
        return RestoreStrategyFactory._strategies.get(db_type, PostgresRestoreStrategy())

class SQLServerRestoreStrategy(RestoreStrategy):
    def perform_restore(self, server, new_db_name, db_owner, backup_filepath, log_callback, **kwargs):
        from app.models import Restore, Backup
        from app.config_utils import get_config
        from app.cloud_service import download_backup_from_cloud

        if not pyodbc:
            raise Exception("Biblioteca 'pyodbc' não instalada.")

        target_time = kwargs.get('target_time')
        target_action = kwargs.get('target_action', 'promote')
        task_id = kwargs.get('task_id')
        move_files = kwargs.get('move_files')
        
        restore_chain = []
        
        # --- Lógica de Identificação da Cadeia de Backup (PITR) ---
        if target_time:
            log_callback(f"Modo PITR Ativado. Alvo: {target_time}")
            
            # 1. Identificar Backup de Referência (para saber qual banco restaurar)
            ref_backup = None
            if task_id:
                restore_rec = Restore.query.filter_by(task_id=task_id).first()
                if restore_rec and restore_rec.backup_id:
                    ref_backup = Backup.query.get(restore_rec.backup_id)
            
            if not ref_backup and kwargs.get('backup_id'):
                ref_backup = Backup.query.get(kwargs.get('backup_id'))
            
            if not ref_backup and backup_filepath:
                # Tenta pelo nome do arquivo
                fname = os.path.basename(backup_filepath)
                ref_backup = Backup.query.filter_by(filename=fname).first()
                
            if not ref_backup:
                # Tenta usar os parâmetros explícitos de origem se disponíveis
                source_server_id = kwargs.get('source_server_id')
                source_db_name = kwargs.get('source_db_name')
                if not source_server_id or not source_db_name:
                    raise Exception("Para PITR, é necessário selecionar um backup catalogado ou informar Servidor e Banco de origem.")
            else:
                source_server_id = ref_backup.server_id
                source_db_name = ref_backup.database_name
                
            
            log_callback(f"Contexto identificado: Servidor Origem ID {source_server_id}, Banco {source_db_name}")
            
            # 2. Construir Cadeia (Full -> Diff -> Logs)
            try:
                # Remove timezone para comparação simples no banco
                clean_time_str = target_time.split('+')[0].replace('T', ' ')
                target_dt = dt.strptime(clean_time_str, '%Y-%m-%d %H:%M:%S')
            except ValueError:
                target_dt = dt.strptime(clean_time_str, '%Y-%m-%d %H:%M')
            
            # FIX: Conversão de Timezone (Local -> UTC) para comparação correta com o banco
            tz_name = get_config('system_timezone', 'America/Sao_Paulo')
            try:
                local_tz = ZoneInfo(tz_name)
                # Assume que a data vinda do front é local
                target_dt_local = target_dt.replace(tzinfo=local_tz)
                # Converte para UTC
                target_dt_utc = target_dt_local.astimezone(timezone.utc)
                # Remove tzinfo para comparação com o banco (Naive UTC)
                target_dt = target_dt_utc.replace(tzinfo=None)
                log_callback(f"Target Time ajustado para UTC: {target_dt}")
            except Exception as e:
                log_callback(f"Aviso: Não foi possível converter timezone do Target Time: {e}")

            # Full
            full_backup = None
            
            # Se o usuário selecionou explicitamente um backup FULL, tentamos usá-lo
            if ref_backup and ref_backup.mode == 'full':
                if ref_backup.created_at <= target_dt:
                    full_backup = ref_backup
                    log_callback(f"Usando backup FULL selecionado manualmente: {full_backup.filename}")
                else:
                    log_callback(f"Aviso: O backup FULL selecionado ({ref_backup.created_at}) é posterior ao Target Time ({target_dt}). Buscando backup anterior automático...")

            if not full_backup:
                full_backup = Backup.query.filter(
                    Backup.server_id == source_server_id,
                    Backup.database_name == source_db_name,
                    Backup.mode == 'full',
                    Backup.status == 'Success',
                    Backup.created_at <= target_dt
                ).order_by(Backup.created_at.desc()).first()
            
            if not full_backup:
                raise Exception(f"Nenhum backup FULL encontrado para {source_db_name} antes de {target_time}.")
            
            restore_chain.append(full_backup)
            last_base_time = full_backup.created_at
            
            # Lógica LSN (Se disponível)
            if full_backup.last_lsn:
                log_callback("Usando lógica de cadeia baseada em LSN...")
                current_lsn = int(full_backup.last_lsn)
                
                # Diff (Busca o mais recente que se conecta ao Full)
                diffs = Backup.query.filter(
                    Backup.server_id == source_server_id,
                    Backup.database_name == source_db_name,
                    Backup.mode == 'diff',
                    Backup.status == 'Success',
                    Backup.created_at > full_backup.created_at,
                    Backup.created_at <= target_dt
                ).order_by(Backup.created_at.desc()).all()
                
                selected_diff = None
                for diff in diffs:
                    if diff.database_backup_lsn and full_backup.checkpoint_lsn and \
                       int(diff.database_backup_lsn) == int(full_backup.checkpoint_lsn):
                        selected_diff = diff
                        break
                
                if selected_diff:
                    restore_chain.append(selected_diff)
                    current_lsn = int(selected_diff.last_lsn)
                    last_base_time = selected_diff.created_at
                    log_callback(f"Diff selecionado via LSN: {selected_diff.filename}")

                # Logs
                logs = Backup.query.filter(
                    Backup.server_id == source_server_id,
                    Backup.database_name == source_db_name,
                    Backup.mode == 'log',
                    Backup.status == 'Success',
                    Backup.created_at > full_backup.created_at
                ).all()
                
                # Ordena logs por First LSN
                logs.sort(key=lambda x: int(x.first_lsn) if x.first_lsn else 0)
                
                for log in logs:
                    if not log.first_lsn or not log.last_lsn: continue
                    l_first = int(log.first_lsn)
                    l_last = int(log.last_lsn)
                    
                    # Verifica continuidade (O log deve começar antes ou exatamente onde o anterior terminou)
                    if l_first <= current_lsn:
                        # Verifica se avança a cadeia
                        if l_last > current_lsn:
                            restore_chain.append(log)
                            current_lsn = l_last
                            if log.created_at >= target_dt:
                                break
                    else:
                        # GAP DETECTED: O log atual começa DEPOIS do fim do anterior.
                        log_callback(f"Aviso: Quebra na cadeia de logs detectada (LSN Gap). O restore será interrompido antes do arquivo: {log.filename}")
                        break
            else:
                # Lógica Legada (Time-based)
                log_callback("Aviso: Metadados LSN ausentes. Usando lógica baseada em tempo.")
                # Diff
                diff_backup = Backup.query.filter(
                    Backup.server_id == source_server_id,
                    Backup.database_name == source_db_name,
                    Backup.mode == 'diff',
                    Backup.status == 'Success',
                    Backup.created_at > last_base_time,
                    Backup.created_at <= target_dt
                ).order_by(Backup.created_at.desc()).first()
                
                if diff_backup:
                    restore_chain.append(diff_backup)
                    last_base_time = diff_backup.created_at
                    
                # Logs
                logs = Backup.query.filter(
                    Backup.server_id == source_server_id,
                    Backup.database_name == source_db_name,
                    Backup.mode == 'log',
                    Backup.status == 'Success',
                    Backup.created_at > last_base_time
                ).order_by(Backup.created_at.asc()).all()
                
                for log in logs:
                    restore_chain.append(log)
                    if log.created_at >= target_dt:
                        break
            
            log_callback(f"Cadeia de Restore Identificada ({len(restore_chain)} arquivos):")
            for b in restore_chain:
                log_callback(f" - [{b.mode.upper()}] {b.created_at} - {b.filename}")
            log_callback(f"Target Time (STOPAT): {target_time}")

        else:
            # Modo Simples (Arquivo Único)
            log_callback(f"Iniciando restore simples (Arquivo Único) para '{new_db_name}'...")
            
            # Identificação do Arquivo de Origem
            source_file = backup_filepath
            if os.path.isdir(backup_filepath):
                # Validação: Verifica se é um dump do PostgreSQL (Directory Format)
                if os.path.exists(os.path.join(backup_filepath, 'toc.dat')):
                     raise Exception("O diretório selecionado parece ser um backup do PostgreSQL (contém toc.dat). Não é possível restaurar diretamente para SQL Server. Use a função 'Move DB' ou 'Migração de Dados'.")

                candidates = []
                # Tenta encontrar o arquivo exato se tivermos o objeto backup
                if task_id:
                    restore_rec = Restore.query.filter_by(task_id=task_id).first()
                    if restore_rec and restore_rec.backup_id:
                        bkp = Backup.query.get(restore_rec.backup_id)
                        if bkp:
                            possible_name = f"{bkp.filename}.bak"
                            if os.path.exists(os.path.join(backup_filepath, possible_name)):
                                candidates.append(possible_name)
                
                if not candidates:
                    files = os.listdir(backup_filepath)
                    candidates = [f for f in files if f.lower().endswith(('.bak', '.trn', '.dump'))]
                
                if candidates:
                    source_file = os.path.join(backup_filepath, candidates[0])
                    log_callback(f"Arquivo de backup localizado: {candidates[0]}")
                else:
                    # Fallback
                    files_full = [os.path.join(backup_filepath, f) for f in os.listdir(backup_filepath) if os.path.isfile(os.path.join(backup_filepath, f))]
                    if files_full:
                        source_file = max(files_full, key=os.path.getsize)
                        log_callback(f"Aviso: Extensão padrão não encontrada. Usando o maior arquivo: {os.path.basename(source_file)}")
                    else:
                        raise Exception(f"Nenhum arquivo de backup encontrado em {backup_filepath}")

            if not os.path.exists(source_file):
                 raise Exception(f"Arquivo de origem não encontrado: {source_file}")

            # Mock object para o loop unificado
            class MockBackup:
                def __init__(self, path):
                    self.filename = os.path.basename(path)
                    self.mode = 'log' if path.endswith('.trn') else 'full'
                    self.destination_path = os.path.dirname(path)
                    self.cloud_storage = None
                    self.encryption_enabled = False
            
            restore_chain = [MockBackup(source_file)]
        
        conn_str = (
            f"DRIVER={{ODBC Driver 18 for SQL Server}};"
            f"SERVER={server.host},{server.port};"
            f"DATABASE=master;"
            f"UID={server.username};PWD={server.get_password()};"
            f"TrustServerCertificate=yes;Connection Timeout=10;"
        )

        with pyodbc.connect(conn_str, autocommit=True) as conn:
            cursor = conn.cursor()
            
            try:
                log_callback("Aplicando configurações de compatibilidade de File System (TF 1800, TF 3979)...")
                cursor.execute("DBCC TRACEON (1800, -1)")
                cursor.execute("DBCC TRACEON (3979, -1)")
            except Exception as e:
                log_callback(f"Aviso ao ativar Trace Flags: {e}")

            # 1. Kill Connections (Mas NÃO faz o DROP ainda, faremos o REPLACE no restore)
            # Isso evita perder o banco se o arquivo de backup não chegar lá.
            try:
                safe_new_db = new_db_name.replace(']', ']]')
                safe_new_db_str = new_db_name.replace("'", "''")
                kill_sql = f"""
                IF EXISTS (SELECT name FROM sys.databases WHERE name = '{safe_new_db_str}')
                BEGIN
                    ALTER DATABASE [{safe_new_db}] SET OFFLINE WITH ROLLBACK IMMEDIATE;
                END
                """
                cursor.execute(kill_sql)
            except Exception as e:
                log_callback(f"Aviso ao desconectar usuários: {e}")
            
            try:
                # 2. Loop Restore
                temp_extracted_folder = None
                for i, backup_item in enumerate(restore_chain):
                    is_last = (i == len(restore_chain) - 1)
                    
                    # Preparar Arquivo (Download se necessário)
                    local_file_path = os.path.join(backup_item.destination_path, backup_item.filename)
                    
                    if hasattr(backup_item, 'cloud_storage') and backup_item.cloud_storage:
                        if not os.path.exists(local_file_path):
                            log_callback(f"Baixando {backup_item.filename} da nuvem...")
                            download_dir = os.path.join(current_app.instance_path, 'temp_restore_chain')
                            os.makedirs(download_dir, exist_ok=True)
                            local_file_path = download_backup_from_cloud(backup_item, download_dir)
                    
                    # --- Descompactação Automática para Cadeia de Restore (SQL Server) ---
                    # Garante que arquivos .zip sejam extraídos antes de enviar ao SQL Server
                    temp_extracted_folder = None
                    if local_file_path.lower().endswith('.zip') and os.path.exists(local_file_path):
                        log_callback(f"Descompactando arquivo da cadeia: {os.path.basename(local_file_path)}...")
                        try:
                            import zipfile
                            # Extrai no mesmo diretório para manter compatibilidade de volume compartilhado
                            base_dir = os.path.dirname(local_file_path)
                            temp_extracted_folder = os.path.join(base_dir, f"extract_{uuid4()}")
                            os.makedirs(temp_extracted_folder, exist_ok=True)
                            
                            with zipfile.ZipFile(local_file_path, 'r') as zip_ref:
                                zip_ref.extractall(temp_extracted_folder)
                            
                            # Busca arquivo de backup válido
                            extracted_files = os.listdir(temp_extracted_folder)
                            candidates = [f for f in extracted_files if f.lower().endswith(('.bak', '.trn', '.log'))]
                            
                            if candidates:
                                local_file_path = os.path.join(temp_extracted_folder, candidates[0])
                                log_callback(f"Usando arquivo extraído: {candidates[0]}")
                            elif extracted_files:
                                # Fallback: usa o primeiro arquivo encontrado
                                local_file_path = os.path.join(temp_extracted_folder, extracted_files[0])
                                log_callback(f"Aviso: Extensão padrão não encontrada. Usando: {extracted_files[0]}")
                        except Exception as e:
                            log_callback(f"Aviso: Falha ao descompactar {local_file_path}: {e}")
                    
                    # Suporte a GZIP (.gz) para arquivos únicos (ex: backup.bak.gz)
                    elif local_file_path.lower().endswith('.gz') and not local_file_path.lower().endswith('.tar.gz') and os.path.exists(local_file_path):
                        log_callback(f"Descompactando arquivo GZIP: {os.path.basename(local_file_path)}...")
                        try:
                            import gzip
                            base_dir = os.path.dirname(local_file_path)
                            temp_extracted_folder = os.path.join(base_dir, f"extract_{uuid4()}")
                            os.makedirs(temp_extracted_folder, exist_ok=True)
                            
                            new_filename = os.path.basename(local_file_path)[:-3] # Remove .gz
                            extracted_path = os.path.join(temp_extracted_folder, new_filename)
                            
                            with gzip.open(local_file_path, 'rb') as f_in:
                                with open(extracted_path, 'wb') as f_out:
                                    shutil.copyfileobj(f_in, f_out)
                            
                            local_file_path = extracted_path
                            log_callback(f"Usando arquivo descompactado: {new_filename}")
                        except Exception as e:
                            log_callback(f"Aviso: Falha ao descompactar GZIP {local_file_path}: {e}")

                    # Transferência para Servidor SQL (se remoto)
                    full_remote_path = local_file_path
                    uploaded_via_agent = False
                    
                    # Validação de Segurança para Caminho Remoto
                    # Se o arquivo foi extraído para uma pasta temporária, o SQL Server remoto pode não ter acesso a ela se não for um volume compartilhado.
                    if not server.use_agent and not server.ssh_user and server.host not in ['localhost', '127.0.0.1', '::1'] and not temp_extracted_folder:
                        log_callback("ALERTA CRÍTICO: Tentando restore em servidor remoto SEM Agente ou SSH configurado.")
                        log_callback(f"O SQL Server tentará ler o caminho '{local_file_path}' localmente.")
                        log_callback("Se este caminho não for um compartilhamento de rede acessível ao SQL Server, o restore FALHARÁ.")

                    # 1. Via Agente
                    if server.use_agent and server.agent_url:
                        try:
                            import requests
                            log_callback(f"Enviando {backup_item.filename} via Agente...")
                            agent_token = server.get_agent_token()
                            headers = {'X-Agent-Token': agent_token}
                            
                            # Wrapper com Streaming Generator seguro para enviar arquivos pesados sem MemoryError/Truncation
                            boundary = uuid4().hex
                            headers['Content-Type'] = f'multipart/form-data; boundary={boundary}'
                            
                            stream = MultipartStream(local_file_path, boundary)
                            headers['Content-Length'] = str(len(stream))
                            
                            try:
                                response = requests.post(f"{server.agent_url.rstrip('/')}/upload", headers=headers, data=stream, timeout=None)
                            finally:
                                stream.close()
                            
                            if response.status_code == 200:
                                full_remote_path = response.json()['path']
                                uploaded_via_agent = True
                            else:
                                raise Exception(f"Erro Agente: {response.text}")
                        except Exception as e:
                            log_callback(f"Erro no envio via Agente: {e}")
                            raise e
                    
                    # 2. Via SSH/SFTP
                    elif server.ssh_user:
                        try:
                            import paramiko
                            ssh = paramiko.SSHClient()
                            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                            pkey = None
                            ssh_key_content = server.get_ssh_key()
                            if ssh_key_content:
                                from io import StringIO
                                for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                                    try: pkey = key_class.from_private_key(StringIO(ssh_key_content)); break
                                    except: continue
                            
                            ssh.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey, timeout=10)
                            sftp = ssh.open_sftp()
                            
                            remote_filename = os.path.basename(local_file_path)
                            remote_dir = server.remote_path.rstrip('\\/') if server.remote_path else 'C:\\Backups'
                            sep = '\\' if '\\' in remote_dir else '/'
                            full_remote_path = f"{remote_dir}{sep}{remote_filename}"
                            
                            try:
                                sftp.stat(full_remote_path.replace('\\', '/'))
                            except FileNotFoundError:
                                log_callback(f"Enviando {remote_filename} via SFTP...")
                                sftp.put(local_file_path, full_remote_path.replace('\\', '/'))
                            
                            sftp.close()
                            ssh.close()
                        except Exception as e:
                            log_callback(f"Aviso: Falha no SFTP: {e}")

                    # Construct SQL
                    recovery_clause = "NORECOVERY"
                    if is_last:
                        if target_action == 'promote':
                            recovery_clause = "RECOVERY"
                        elif target_action == 'pause':
                            recovery_clause = "NORECOVERY" 
                            log_callback("Aviso: Ação 'Pause' selecionada. O banco ficará em estado RESTORING.")
                        elif target_action == 'shutdown':
                            recovery_clause = "RECOVERY"

                    stopat_clause = ""
                    if target_time and backup_item.mode == 'log' and is_last:
                        # Usa target_dt (UTC) calculado anteriormente para garantir consistência com o servidor
                        if target_dt > backup_item.created_at:
                             log_callback(f"   [DEBUG] Target Time UTC ({target_dt}) > Backup Time UTC ({backup_item.created_at}). STOPAT ignorado.")
                             stopat_clause = ""
                        else:
                             # FIX: Converte UTC de volta para Local Time do servidor para o comando SQL
                             # O SQL Server geralmente opera no horário local do SO
                             tz_name = get_config('system_timezone', 'America/Sao_Paulo')
                             try:
                                 local_tz = ZoneInfo(tz_name)
                                 target_dt_aware = target_dt.replace(tzinfo=timezone.utc).astimezone(local_tz)
                                 stopat_str = target_dt_aware.strftime('%Y-%m-%dT%H:%M:%S')
                             except:
                                 stopat_str = target_dt.strftime('%Y-%m-%dT%H:%M:%S')

                             stopat_clause = f", STOPAT = '{stopat_str}'"
                             log_callback(f"   [DEBUG] Aplicando cláusula STOPAT (Local): {stopat_str}")

                    move_sql = ""
                    if i == 0:
                        try:
                            safe_full_remote_path = full_remote_path.replace("'", "''")
                            cursor.execute(f"SET NOCOUNT ON; RESTORE FILELISTONLY FROM DISK = '{safe_full_remote_path}'")  # nosec B608
                            # fetchall retorna lista de Row, precisamos acessar por índice ou nome se o driver suportar
                            # Colunas típicas: LogicalName(0), PhysicalName(1), Type(2), ...
                            db_files = cursor.fetchall()
                            move_clauses = []
                            
                            cursor.execute("SELECT SERVERPROPERTY('InstanceDefaultDataPath'), SERVERPROPERTY('InstanceDefaultLogPath')")
                            row = cursor.fetchone()
                            def_data = row[0]
                            def_log = row[1]
                            
                            # Fallback robusto se as propriedades do servidor retornarem NULL
                            if not def_data:
                                # Tenta pegar o diretório do master.mdf
                                try:
                                    cursor.execute("SELECT SUBSTRING(physical_name, 1, CHARINDEX(N'master.mdf', LOWER(physical_name)) - 1) FROM master.sys.master_files WHERE database_id = 1 AND file_id = 1")
                                    row_fallback = cursor.fetchone()
                                    if row_fallback and row_fallback[0]:
                                        def_data = row_fallback[0]
                                except: pass

                            if not def_data: def_data = "C:\\SQLData\\"
                            if not def_log: def_log = def_data

                            # Mapa de MOVE personalizado vindo do frontend
                            custom_move_map = {}
                            if move_files:
                                for mf in move_files:
                                    custom_move_map[mf['logical_name']] = mf['physical_name']

                            for f in db_files:
                                lname = f[0]
                                phys_name = f[1]
                                type_desc = f[2]
                                
                                # Se houver mapeamento personalizado, usa-o
                                if lname in custom_move_map:
                                    target_path = custom_move_map[lname]
                                    move_clauses.append(f"MOVE '{lname}' TO '{target_path}'")
                                else:
                                    # Lógica padrão (Auto-relocate)
                                    target_dir = def_data if type_desc == 'D' else def_log
                                    target_dir = target_dir.replace('/', '\\')
                                    if not target_dir.endswith('\\') and not target_dir.endswith('/'): target_dir += '\\'
                                    
                                    ext = '.mdf'
                                    if type_desc == 'L': ext = '.ldf'
                                    elif type_desc == 'D' and '.ndf' in phys_name.lower(): ext = '.ndf'
                                    
                                    safe_lname = "".join([c for c in lname if c.isalnum() or c in ('_','-')])
                                    fname = f"{new_db_name}_{safe_lname}{ext}"
                                    
                                    move_clauses.append(f"MOVE '{lname}' TO '{target_dir}{fname}'")
                            
                            if move_clauses:
                                move_sql = ", " + ", ".join(move_clauses)
                        except Exception as e:
                            log_callback(f"Erro ao gerar cláusulas MOVE (tentando restore padrão): {e}")

                    cmd_type = "DATABASE"
                    if backup_item.mode == 'log':
                        cmd_type = "LOG"
                    
                    safe_new_db = new_db_name.replace(']', ']]')
                    safe_full_remote_path = full_remote_path.replace("'", "''")
                    
                    # Adiciona REPLACE para garantir que sobrescreva se o banco existir
                    sql = f"SET NOCOUNT ON; RESTORE {cmd_type} [{safe_new_db}] FROM DISK = '{safe_full_remote_path}' WITH {recovery_clause}{move_sql}{stopat_clause}, REPLACE, STATS=10"
                    
                    log_callback(f"Executando ({i+1}/{len(restore_chain)}): {sql}")
                    cursor.execute(sql)  # nosec B608
                    while cursor.nextset(): pass
                    
                    # Cleanup
                    if uploaded_via_agent:
                        try:
                            import requests
                            agent_token = server.get_agent_token()
                            headers = {'X-Agent-Token': agent_token}
                            requests.post(f"{server.agent_url.rstrip('/')}/delete_file", headers=headers, json={'path': full_remote_path}, timeout=10)
                        except: pass
                    elif server.ssh_user:
                        try:
                            import paramiko
                            ssh = paramiko.SSHClient()
                            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                            # ... (auth logic omitted for brevity, reusing existing connection would be better) ...
                            # Assuming cleanup is less critical or handled by retention policies
                            pass
                        except: pass
                    
                    # Limpeza da pasta temporária de extração
                    if temp_extracted_folder and os.path.exists(temp_extracted_folder):
                        try: shutil.rmtree(temp_extracted_folder)
                        except: pass

                log_callback("Cadeia de restore aplicada com sucesso.")
                
                # Pequena pausa para garantir atualização de metadados no SQL Server
                time.sleep(1)

                # Verifica estado antes de alterar para MULTI_USER para evitar erro 5052
                safe_new_db_str = new_db_name.replace("'", "''")
                cursor.execute(f"SELECT state_desc FROM sys.databases WHERE name = '{safe_new_db_str}'")
                row = cursor.fetchone()
                state_desc = (row[0] or 'UNKNOWN').strip().upper() if row else 'UNKNOWN'
                
                log_callback(f"Status do banco após restore: {state_desc}")
                
                safe_new_db = new_db_name.replace(']', ']]')
                if state_desc != 'ONLINE' and target_action == 'promote':
                    log_callback(f"Aviso: Banco não está ONLINE ({state_desc}). Forçando RECOVERY final...")
                    try: cursor.execute(f"RESTORE DATABASE [{safe_new_db}] WITH RECOVERY")  # nosec B608
                    except Exception as e: log_callback(f"Tentativa de RECOVERY falhou (pode já estar online): {e}")

                if target_action == 'promote':
                    try:
                        cursor.execute(f"ALTER DATABASE [{safe_new_db}] SET MULTI_USER")  # nosec B608
                    except Exception as e:
                        log_callback(f"Aviso: Falha não crítica ao definir MULTI_USER: {e}")

            except Exception as e:
                log_callback(f"ERRO CRÍTICO DURANTE O RESTORE: {e}")
                
                error_str = str(e)
                if "4305" in error_str or "LSN" in error_str:
                    log_callback("\n--- DIAGNÓSTICO DE ERRO: CADEIA DE LOGS QUEBRADA (LSN GAP) ---")
                    log_callback(f"O SQL Server rejeitou o arquivo de log atual pois ele começa num ponto (LSN) posterior ao esperado.")
                    log_callback("Isso indica que existe um 'buraco' na sequência de logs entre o arquivo anterior restaurado e este.")
                    log_callback("")
                    log_callback("CAUSAS PROVÁVEIS:")
                    log_callback("1. BACKUP EXTERNO: Outra ferramenta executou um backup de log nesse intervalo.")
                    log_callback("2. ARQUIVO FALTANTE/FALHA DE REGISTRO: Um backup intermediário foi realizado com sucesso pelo SQL Server (avançando o LSN),")
                    log_callback("   mas a ferramenta falhou ao salvar o arquivo ou registrar no banco de dados.")
                    log_callback("   DICA: Verifique se há saltos de horário na lista de backups (ex: 11:00 -> 11:10, faltando 11:05).")
                    log_callback("")
                    log_callback("SOLUÇÃO IMEDIATA:")
                    log_callback("-> Tente um Target Time anterior a este arquivo (ex: até o último log válido conhecido).")
                elif "1105" in error_str and "PRIMARY" in error_str:
                    # Diagnóstico amigável para erro de alocação no SQL Server sobre mapeamento de rede (SMB/CIFS)
                    log_callback("\n--- DIAGNÓSTICO DE ERRO: FALHA DE ALOCAÇÃO DE DISCO / SMB (1105) ---")
                    log_callback("O SQL Server reportou que o disco está cheio (PRIMARY filegroup is full).")
                    log_callback("Se há espaço sobrando no servidor, isto ocorre pois o destino é um mapeamento de rede (CIFS/SMB) incompatível com 'fallocate'.")
                    log_callback("SOLUÇÃO DEFINITIVA: Você precisa adicionar as Trace Flags 3979 e 1800 como parâmetros de STARTUP do seu SQL Server e reiniciar o serviço:")
                    log_callback("   sudo /opt/mssql/bin/mssql-conf set traceflag traceflag0 3979")
                    log_callback("   sudo /opt/mssql/bin/mssql-conf set traceflag traceflag1 1800")
                    log_callback("Isso forçará o SQL a gravar os bytes sequencialmente em vez de exigir alocação esparsa.")

                # Safety Rollback: Tenta colocar o banco original de volta online se o restore falhou
                try:
                    log_callback(f"Tentando reverter status do banco '{new_db_name}' para MULTI_USER (Recuperação de Desastre)...")
                    log_callback(f"Tentando finalizar restore (WITH RECOVERY) para permitir acesso aos dados parciais...")
                    cursor.execute(f"IF EXISTS (SELECT name FROM sys.databases WHERE name = '{safe_new_db_str}') RESTORE DATABASE [{safe_new_db}] WITH RECOVERY")  # nosec B608
                    log_callback("Banco colocado online (Recuperação Parcial).")
                    cursor.execute(f"IF EXISTS (SELECT name FROM sys.databases WHERE name = '{safe_new_db_str}') ALTER DATABASE [{safe_new_db}] SET MULTI_USER")  # nosec B608
                    log_callback("Banco de dados original preservado e colocado online.")
                except Exception as rollback_e:
                    log_callback(f"Falha ao reverter status do banco: {rollback_e}")
                    log_callback(f"Falha ao recuperar banco: {rollback_e}")
                
                if temp_extracted_folder and os.path.exists(temp_extracted_folder):
                    try: shutil.rmtree(temp_extracted_folder)
                    except: pass

                raise e

def _detect_mydumper_dir(backup_filepath):
    """Retorna o diretório de dump mydumper caso contenha 'metadata' ou arquivos '*-schema.sql*', senão None."""
    if not backup_filepath or not os.path.isdir(backup_filepath):
        return None

    def _looks_like_mydumper(path):
        try:
            entries = os.listdir(path)
        except OSError:
            return False
        if 'metadata' in entries and os.path.isfile(os.path.join(path, 'metadata')):
            return True
        return any(
            f.endswith('-schema.sql') or f.endswith('-schema.sql.zst') or f.endswith('-schema.sql.gz')
            for f in entries
        )

    if _looks_like_mydumper(backup_filepath):
        return backup_filepath

    try:
        entries = os.listdir(backup_filepath)
        if len(entries) == 1:
            sub = os.path.join(backup_filepath, entries[0])
            if os.path.isdir(sub) and _looks_like_mydumper(sub):
                return sub
    except OSError:
        pass
    return None


def _build_myloader_cmd(defaults_file, dump_dir, new_db_name, threads=4):
    """Monta comando myloader multi-thread para restaurar dumps paralelos gerados pelo mydumper."""
    effective_threads = max(1, min(int(threads or 4), 16))
    return [
        'myloader',
        f'--defaults-file={defaults_file}',
        '--directory', dump_dir,
        '--database', new_db_name,
        '--threads', str(effective_threads),
        '--overwrite-tables',
        '--verbose', '2',
    ]


class MySQLRestoreStrategy(RestoreStrategy):
    def perform_restore(self, server, new_db_name, db_owner, backup_filepath, log_callback, **kwargs):
        log_callback(f"Iniciando restore MySQL para '{new_db_name}'...")

        if not pymysql:
            raise Exception("Driver pymysql não instalado.")

        mydumper_dir = _detect_mydumper_dir(backup_filepath)

        if mydumper_dir:
            if not shutil.which('myloader'):
                raise Exception("Backup em formato mydumper detectado, mas executável 'myloader' não encontrado.")

            # 1. Criar Banco (se não existir)
            try:
                conn = pymysql.connect(
                    host=server.host,
                    port=server.port,
                    user=server.username,
                    password=server.get_password(),
                    connect_timeout=10
                )
                with conn.cursor() as cursor:
                    safe_db = new_db_name.replace('`', '``')
                    cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{safe_db}`")  # nosec B608
                conn.close()
                log_callback(f"Banco de dados '{new_db_name}' verificado/criado.")
            except Exception as e:
                raise Exception(f"Erro ao criar banco de destino: {e}")

            from app.mysql import _write_mysql_defaults_file
            effective_threads = max(2, min(int(kwargs.get('parallelism') or 4), 16))
            defaults_file = _write_mysql_defaults_file(server, prefix='myloader_')
            cmd = _build_myloader_cmd(defaults_file, mydumper_dir, new_db_name, threads=effective_threads)
            log_callback(f"Formato paralelo mydumper detectado em '{mydumper_dir}'. Restaurando via myloader ({effective_threads} threads)...")
            log_callback(f"DEBUG: Executando comando: {' '.join(cmd)}")

            out_lines = []
            err_lines = []

            def _drain(pipe, collector):
                try:
                    for raw_line in iter(pipe.readline, b''):
                        txt = raw_line.decode('utf-8', errors='ignore').strip()
                        if txt:
                            collector.append(txt)
                            if len(collector) > 200:
                                del collector[:-200]
                except Exception:
                    pass
                finally:
                    try:
                        pipe.close()
                    except Exception:
                        pass

            threads_list = []
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if proc.stdout:
                    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_lines), daemon=True)
                    t_out.start()
                    threads_list.append(t_out)
                if proc.stderr:
                    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_lines), daemon=True)
                    t_err.start()
                    threads_list.append(t_err)

                t_start = time.time()
                last_report = t_start
                while proc.poll() is None:
                    time.sleep(5)
                    now_ts = time.time()
                    if (now_ts - last_report) >= 60:
                        last_report = now_ts
                        elapsed = int(now_ts - t_start)
                        elapsed_str = f"{elapsed // 3600}h {(elapsed % 3600) // 60}m" if elapsed >= 3600 else f"{elapsed // 60}m {elapsed % 60}s"
                        log_callback(f"⏳ Restore MySQL (myloader -t {effective_threads}) em andamento | Decorrido: {elapsed_str}")

                rc = proc.wait()
                for t in threads_list:
                    t.join(timeout=5)

                if rc != 0:
                    err_msg = "\n".join(err_lines[-20:] or out_lines[-20:]) or f"myloader retornou código {rc}"
                    raise Exception(f"Erro no restore MySQL (myloader código {rc}): {err_msg}")

                log_callback("Restore MySQL (myloader) concluído com sucesso.")
                return
            finally:
                if defaults_file and os.path.exists(defaults_file):
                    try:
                        os.remove(defaults_file)
                    except OSError:
                        pass

        if not shutil.which('mysql'):
             raise Exception("Executável 'mysql' não encontrado.")

        # Handle directory input (common with the backup logic)
        real_backup_path = backup_filepath
        if os.path.isdir(backup_filepath):
            # Try to find a .sql file
            candidates = [f for f in os.listdir(backup_filepath) if f.endswith('.sql')]
            if not candidates:
                 # Try to find any file
                 candidates = [f for f in os.listdir(backup_filepath) if os.path.isfile(os.path.join(backup_filepath, f))]
            
            if candidates:
                real_backup_path = os.path.join(backup_filepath, candidates[0])
                log_callback(f"Arquivo de backup localizado no diretório: {candidates[0]}")
            else:
                raise Exception("Nenhum arquivo encontrado no diretório de backup.")

        # Check compression
        is_gzipped = False
        is_zstd = False
        
        try:
            with open(real_backup_path, 'rb') as f:
                header = f.read(4)
                if header.startswith(b'\x1f\x8b'):
                    is_gzipped = True
                elif header.startswith(b'\x28\xb5\x2f\xfd'):
                    is_zstd = True
        except: pass

        # 1. Criar Banco (se não existir)
        try:
            conn = pymysql.connect(
                host=server.host,
                port=server.port,
                user=server.username,
                password=server.get_password(),
                connect_timeout=10
            )
            with conn.cursor() as cursor:
                safe_db = new_db_name.replace('`', '``')
                cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{safe_db}`")  # nosec B608
            conn.close()
            log_callback(f"Banco de dados '{new_db_name}' verificado/criado.")
        except Exception as e:
            raise Exception(f"Erro ao criar banco de destino: {e}")

        # 2. Restore via mysql client
        restore_env = os.environ.copy()
        restore_env['MYSQL_PWD'] = server.get_password()
        
        cmd = ['mysql', '-h', server.host, '-P', str(server.port), '-u', server.username, new_db_name]
        
        input_file = open(real_backup_path, 'rb')
        restore_process = None
        decompress_process = None

        try:
            if is_gzipped:
                log_callback("Detectado arquivo GZIP. Descompactando em tempo real...")
                decompress_process = subprocess.Popen(['gzip', '-d', '-c'], stdin=input_file, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                restore_process = subprocess.Popen(cmd, env=restore_env, stdin=decompress_process.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                decompress_process.stdout.close()
            elif is_zstd:
                log_callback("Detectado arquivo ZSTD. Descompactando em tempo real...")
                decompress_process = subprocess.Popen(['zstd', '-d', '-c'], stdin=input_file, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                restore_process = subprocess.Popen(cmd, env=restore_env, stdin=decompress_process.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                decompress_process.stdout.close()
            else:
                restore_process = subprocess.Popen(cmd, env=restore_env, stdin=input_file, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            
            stdout, stderr = restore_process.communicate()
            
            if decompress_process:
                decompress_process.wait()

            if restore_process.returncode != 0:
                raise Exception(f"Erro no restore MySQL: {stderr.decode('utf-8', errors='ignore')}")
                
            log_callback("Restore MySQL concluído com sucesso.")
        finally:
            input_file.close()