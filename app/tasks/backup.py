import os
import time
import shutil
import traceback
import json
import re
import datetime
from datetime import datetime as dt, timedelta
from flask import current_app
from celery import shared_task
from celery.exceptions import Retry
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import OperationalError

from app.models import db, Backup, Server
from app.services import acquire_task_lock, release_task_lock, release_task_lock_by_key
from app.config_utils import get_config


def collect_server_specs_via_ssh(server):
    import paramiko
    import json
    import datetime
    from io import StringIO
    
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    
    pkey = None
    ssh_key_content = server.get_ssh_key()
    if ssh_key_content:
        for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
            try:
                pkey = key_class.from_private_key(StringIO(ssh_key_content))
                break
            except:
                continue
                
    ssh.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey, timeout=15)
    # Previne que firewalls com idle-timeout encerrem a conexão durante coletas longas
    ssh.get_transport().set_keepalive(15)
    
    specs = {}
    
    def run_cmd(cmd, env=None, cmd_timeout=10):
        """Executa comando SSH com timeout estrito e stdin fechado para nunca travar o worker
        caso algum comando (ex: sudo/psql) aguarde entrada interativa."""
        try:
            stdin, stdout, stderr = ssh.exec_command(cmd, timeout=cmd_timeout, environment=env or {})
            try:
                stdin.close()
            except Exception:
                pass
            try:
                stdout.channel.settimeout(cmd_timeout)
                stderr.channel.settimeout(cmd_timeout)
            except Exception:
                pass
            out = stdout.read().decode('utf-8', errors='ignore').strip()
            err = stderr.read().decode('utf-8', errors='ignore').strip()
            return out if out else err
        except Exception as e:
            return f"Error: {str(e)}"
    
    try:
        specs['last_updated'] = datetime.datetime.now().strftime('%d/%m/%Y %H:%M:%S')
        specs['os_distro'] = run_cmd("cat /etc/*release | grep -E '^PRETTY_NAME=' | cut -d= -f2 | tr -d '\"'")
        specs['os_kernel'] = run_cmd("uname -r")
        specs['hostname'] = run_cmd("hostname")
        specs['timezone'] = run_cmd("timedatectl | grep 'Time zone' | awk '{print $3}'")
        if not specs['timezone'] or "error" in specs['timezone'].lower() or not specs['timezone'].strip():
            specs['timezone'] = run_cmd("date +%Z")
        specs['locale'] = run_cmd("locale | grep LANG=")
        specs['cpu'] = run_cmd("lscpu")
        specs['ram'] = run_cmd("free -h")
        specs['arch'] = run_cmd("uname -m")
        specs['disk'] = run_cmd("df -h")
        # CRÍTICO: usar sempre `sudo -n` (non-interactive) para nunca bloquear esperando senha no stdin
        specs['lvm'] = run_cmd("sudo -n lvs 2>/dev/null || lvs 2>/dev/null || true")
        specs['network'] = run_cmd("ip a || ifconfig")
        specs['dns'] = run_cmd("cat /etc/resolv.conf | grep nameserver")
        specs['firewall'] = run_cmd("sudo -n ufw status 2>/dev/null || sudo -n iptables -L -n 2>/dev/null || true")
        specs['selinux'] = run_cmd("sestatus 2>/dev/null || getenforce 2>/dev/null || true")
        specs['ulimit'] = run_cmd("ulimit -a")
        specs['openssh_version'] = run_cmd("ssh -V 2>&1")
        specs['service_status'] = run_cmd("sudo -n systemctl status postgresql --no-pager 2>/dev/null || sudo -n service postgresql status 2>/dev/null || true")
        
        pg_port = server.port if server.port else 5432
        pg_user = server.username if server.username else 'postgres'
        pg_password = server.get_password()
        
        def run_pg_query(query):
            # SEGURANÇA: PGPASSWORD é injetado via variável de ambiente no canal SSH,
            # não interpolado na string do comando. Isso impede exposição em `ps aux`
            # e nos logs do servidor remoto. `-w` impede prompt interativo caso AcceptEnv rejeite PGPASSWORD.
            cmd = f"psql -w -h localhost -p {pg_port} -U {pg_user} -d postgres -t -c \"{query}\""
            return run_cmd(cmd, env={'PGPASSWORD': pg_password})
        
        specs['pg_version'] = run_pg_query("SELECT version()")
        specs['pg_data_directory'] = run_pg_query("SHOW data_directory")
        specs['pg_collation'] = run_pg_query("SHOW lc_collate")
        
        exts_raw = run_pg_query("SELECT extname FROM pg_extension")
        specs['pg_extensions'] = [x.strip() for x in exts_raw.split('\n') if x.strip()]
        
        tbsp_raw = run_pg_query("SELECT spcname FROM pg_tablespace")
        specs['pg_tablespaces'] = [x.strip() for x in tbsp_raw.split('\n') if x.strip()]
        
        settings_raw = run_pg_query("SELECT name, setting FROM pg_settings WHERE name IN ('max_connections', 'shared_buffers', 'work_mem', 'maintenance_work_mem', 'effective_cache_size')")
        pg_settings = {}
        for line in settings_raw.split('\n'):
            parts = line.split('|')
            if len(parts) == 2:
                pg_settings[parts[0].strip()] = parts[1].strip()
        specs['pg_settings'] = pg_settings
        
        return specs
    finally:
        try:
            ssh.close()
        except Exception:
            pass


@shared_task(bind=True, acks_late=True, reject_on_worker_lost=True, max_retries=None, name='app.tasks.perform_backup',
             soft_time_limit=144000, time_limit=147600)  # 40h / 41h para suportar bancos multi-TB (MySQL/Postgres)
def perform_backup(self, task_id, server_id, db_name, backup_destination_path, schedule_id, root_path, parallelism, server_version_passed=None, cloud_storage_id=None, instance_path=None, encryption_enabled=False, mode='logical', verify_backup=False, compression='gzip', deduplication_enabled=False, lock_wait_timeout=None, **kwargs):
    from app.services import _get_pg_command, _calculate_parallelism, update_log, cleanup_old_backups, encrypt_file, calculate_file_hash, _get_directory_size, get_config_service, compress_directory_with_logging
    from app.config_utils import get_config
    from app.cloud_service import upload_backup_to_cloud
    from app.backup_strategies import BackupStrategyFactory
    import psycopg
    import requests
    
    # Configura caminhos no worker
    current_app.root_path = root_path
    if instance_path: current_app.instance_path = instance_path

    new_backup = None
    log_file = None
    task_lock = None
    total_source_rows = 0

    # 1. Pré-checagem de concorrência e aquisição de locks (isolada com tratamento de Retry)
    try:
        db.session.rollback() # Garante sessão limpa
        new_backup = Backup.query.filter_by(task_id=task_id).first()
        if not new_backup:
            print(f"Backup task {task_id} não encontrado no banco de dados.")
            return

        if new_backup.status in ['Failed', 'Cancelled', 'Success', 'Completed']:
            print(f"Backup task {task_id} ignorado no worker pois já está com status {new_backup.status}.", flush=True)
            return

        target_mode = (new_backup.mode or 'logical').lower()
        
        # --- ATOMIC DISTRIBUTED LOCK (REDIS) ---
        # Backup físico/wal: trava o servidor inteiro (evita múltiplos basebackups concorrentes no cluster)
        # Backup lógico: trava o banco específico (permite múltiplos bancos do mesmo servidor em paralelo)
        if target_mode in ['physical', 'wal']:
            lock_key = f"backup:server:{server_id}:{target_mode}"
        else:
            lock_key = f"backup:server:{server_id}:db:{db_name}"

        task_lock = acquire_task_lock(lock_key, timeout=7200)
        if not task_lock:
            # Auto-healing: Verifica se há de fato um backup rodando no banco para essa chave.
            # Se não houver, o lock no Redis é residual (órfão de uma interrupção/crash)
            if target_mode in ['physical', 'wal']:
                is_actually_running = Backup.query.filter(
                    Backup.server_id == server_id,
                    Backup.mode == target_mode,
                    Backup.status.in_(['Running', 'Backing up']),
                    Backup.task_id != task_id
                ).first()
            else:
                is_actually_running = Backup.query.filter(
                    Backup.server_id == server_id,
                    Backup.database_name == db_name,
                    Backup.mode.notin_(['physical', 'wal']),
                    Backup.status.in_(['Running', 'Backing up']),
                    Backup.task_id != task_id
                ).first()

            if not is_actually_running:
                print(f"WORKER: Lock órfão detectado no Redis para '{lock_key}'. Liberando lock residual...", flush=True)
                release_task_lock_by_key(lock_key)
                task_lock = acquire_task_lock(lock_key, timeout=7200)

            if not task_lock:
                print(f"WORKER: Backup '{lock_key}' já em andamento. Reagendando tarefa {task_id}...", flush=True)
                raise self.retry(countdown=15, max_retries=None)

        # --- AUTO-HEALING DE TAREFAS ZUMBIS ANTERIORES (> 48H E REALMENTE INATIVAS) ---
        # Nunca encerra uma tarefa que esteja confirmada como ativa no Celery ou gravando em disco
        # (bancos multi-TB como MySQL 2.6 TB / Postgres físico 2 TB podem levar > 12h legitimamente).
        # Usa FOR UPDATE SKIP LOCKED para nunca empilhar workers em Lock (transactionid/tuple).
        try:
            cutoff_time = dt.utcnow() - timedelta(hours=48)
            stale_q = Backup.query.filter(
                Backup.status.in_(['Running', 'Backing up']),
                Backup.task_id != task_id,
                (Backup.started_at < cutoff_time) | (Backup.started_at.is_(None) & (Backup.created_at < cutoff_time))
            )
            try:
                stale_tasks = stale_q.with_for_update(skip_locked=True).all()
            except Exception:
                stale_tasks = stale_q.all()
            if stale_tasks:
                active_ids = set()
                try:
                    insp = self.app.control.inspect(timeout=3)
                    for w_tasks in (insp.active() or {}).values():
                        for t in w_tasks:
                            if 'id' in t:
                                active_ids.add(t['id'])
                except Exception:
                    pass

                now_ts = time.time()
                marked_any = False
                for st in stale_tasks:
                    if st.task_id and st.task_id in active_ids:
                        continue
                    # Verifica atividade recente no arquivo de log ou diretório de destino (< 30 min)
                    has_recent_io = False
                    try:
                        if st.destination_path and st.log_file:
                            lp = os.path.join(st.destination_path, st.log_file)
                            if os.path.exists(lp) and (now_ts - os.path.getmtime(lp)) < 1800:
                                has_recent_io = True
                        if not has_recent_io and st.destination_path and os.path.isdir(st.destination_path):
                            for entry in os.scandir(st.destination_path):
                                try:
                                    if (now_ts - entry.stat().st_mtime) < 1800:
                                        has_recent_io = True
                                        break
                                except OSError:
                                    pass
                    except Exception:
                        pass
                    if has_recent_io:
                        continue

                    st.status = 'Failed'
                    st.error_details = 'Tarefa expirada (>48h sem atividade detectada pelo worker).'
                    st.finished_at = dt.utcnow()
                    marked_any = True
                if marked_any:
                    db.session.commit()
                else:
                    # Libera qualquer lock de leitura/FOR UPDATE adquirido na transação
                    db.session.rollback()
            else:
                db.session.rollback()
        except Exception as stale_err:
            db.session.rollback()
            print(f"WORKER: Erro ao limpar tarefas zumbis: {stale_err}", flush=True)

        # --- VERIFICAÇÃO DE CONCORRÊNCIA ISOLADA POR MODO DE BACKUP ---
        if target_mode == 'physical':
            max_limit = int(get_config('max_physical_concurrency', 3))
            active_count = Backup.query.filter(
                Backup.mode == 'physical',
                Backup.status.in_(['Running', 'Backing up']),
                Backup.task_id != task_id
            ).count()
        elif target_mode == 'wal':
            max_limit = int(get_config('max_wal_concurrency', 5))
            active_count = Backup.query.filter(
                Backup.mode == 'wal',
                Backup.status.in_(['Running', 'Backing up']),
                Backup.task_id != task_id
            ).count()
        else: # logical, full, diff, log
            max_limit = int(get_config('max_logical_concurrency', get_config('max_concurrency', 5)))
            active_count = Backup.query.filter(
                Backup.mode.notin_(['physical', 'wal']),
                Backup.status.in_(['Running', 'Backing up']),
                Backup.task_id != task_id
            ).count()

        if new_backup.status not in ['Running', 'Backing up'] and active_count >= max_limit:
            print(f"WORKER: Limite de concorrência para modo '{target_mode}' atingido ({active_count}/{max_limit}). Tarefa {task_id} reagendada.", flush=True)
            if task_lock:
                release_task_lock(task_lock)
                task_lock = None
            raise self.retry(countdown=15, max_retries=None)

        # --- CADEIA DE PRIORIDADES E DEPENDÊNCIAS POR SERVIDOR ---
        if target_mode == 'wal':
            # 1. Se houver um BACKUP FÍSICO rodando no MESMO servidor, entra em hibernação (retry)
            running_physical_count = Backup.query.filter(
                Backup.server_id == new_backup.server_id,
                Backup.mode == 'physical',
                Backup.status.in_(['Running', 'Backing up'])
            ).count()
            if running_physical_count > 0:
                print(f"WORKER: Backup Físico em andamento no servidor {server_id}. Tarefa de WAL {task_id} em hibernação. Executará após o término do Backup Físico.", flush=True)
                if task_lock:
                    release_task_lock(task_lock)
                    task_lock = None
                raise self.retry(countdown=30, max_retries=60)

            # 2. Se já houver outra coleta de WAL rodando para o MESMO servidor, hiberna primeiro
            running_wal_count = Backup.query.filter(
                Backup.server_id == new_backup.server_id,
                Backup.mode == 'wal',
                Backup.status.in_(['Running', 'Backing up']),
                Backup.id != new_backup.id
            ).count()
            if running_wal_count > 0:
                print(f"WORKER: Coleta de WAL em andamento no servidor {server_id}. Tarefa {task_id} hibernando aguardando conclusão...", flush=True)
                if task_lock:
                    release_task_lock(task_lock)
                    task_lock = None
                try:
                    raise self.retry(countdown=30, max_retries=10)
                except Retry as retry_exc:
                    raise retry_exc
                except Exception:
                    # Se exceder as tentativas, encerra silenciosamente sem registrar erro ou poluir a UI com 'Cancelled'
                    print(f"WORKER: Coleta de WAL duplicada para o servidor {server_id} descartada silenciosamente para evitar acúmulo de erros.", flush=True)
                    try:
                        db.session.delete(new_backup)
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        new_backup.status = 'Completed'
                        new_backup.percentage = 100
                        new_backup.error_details = None
                        db.session.commit()
                    return

        elif target_mode == 'physical':
            # Se houver um WAL rodando no mesmo servidor, aguarda 5s para o WAL concluir limpo
            running_wal_count = Backup.query.filter(
                Backup.server_id == new_backup.server_id,
                Backup.mode == 'wal',
                Backup.status.in_(['Running', 'Backing up'])
            ).count()
            if running_wal_count > 0:
                print(f"WORKER: Aguardando finalização da coleta de WAL atual no servidor {server_id} para iniciar Backup Físico...", flush=True)
                if task_lock:
                    release_task_lock(task_lock)
                    task_lock = None
                raise self.retry(countdown=5, max_retries=None)

    except Exception as pre_err:
        if isinstance(pre_err, Retry):
            if task_lock:
                release_task_lock(task_lock)
                task_lock = None
            raise pre_err
        print(f"Erro na pré-checagem do backup {task_id}: {pre_err}", flush=True)
        db.session.rollback()

    try:
        new_backup.status = 'Running'
        new_backup.started_at = dt.utcnow()
        new_backup.percentage = 1
        db.session.commit()
        db.session.refresh(new_backup)

        # 2. Verifica a chave de criptografia
        if not current_app.config['ENCRYPTION_KEY']:
            new_backup.status = 'Failed'
            new_backup.error_details = 'ENCRYPTION_KEY não configurada.'
            db.session.commit()
            update_log(task_id, 'ENCRYPTION_KEY não configurada no ambiente.', level='CRITICAL')
            return

        server = Server.query.get(server_id)
        if not server:
            raise Exception('Servidor não encontrado.')
            
        db_type = getattr(server, 'db_type', 'postgres')

        version_to_use = server_version_passed or server.version

        backup_dir = backup_destination_path or new_backup.destination_path
        os.makedirs(backup_dir, exist_ok=True)
        backup_filepath = os.path.join(backup_dir, new_backup.filename)
        
        # Garante que o diretório específico do backup exista (para WALs e Dumps em diretório)
        os.makedirs(backup_filepath, exist_ok=True)
        
        # Salva o log no diretório pai para evitar exclusão durante a compactação da pasta do backup
        log_filepath = os.path.join(backup_dir, new_backup.log_file)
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

        log_and_flush(f"Log de Backup ({mode.upper()}) para '{db_name}' no servidor '{server.name}'")
        log_and_flush(f"Iniciado em: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        
        effective_parallelism = _calculate_parallelism(parallelism)
        
        update_log(task_id, f'Iniciando backup para {db_name} em {server.name}')
        new_backup.percentage = 5
        db.session.commit()

        dump_env = os.environ.copy()
        dump_env['PGPASSWORD'] = server.get_password()

        # --- LÓGICA DE BACKUP VIA AGENTE REMOTO ---
        if server.use_agent and server.agent_url:
            from app.utils import is_safe_url
            if not is_safe_url(server.agent_url):
                raise Exception("URL do Agente insegura bloqueada (Prevenção SSRF).")

            update_log(task_id, f'Iniciando backup via Agente Remoto ({server.agent_url})...')
            
            # Configuração Restic para Agente
            restic_service = None
            if deduplication_enabled:
                from app.services import ResticService
                base_backup_dir = get_config('local_backup_path', '/app/backups')
                repo_path = os.path.join(base_backup_dir, 'restic_repo')
                repo_password = current_app.config['ENCRYPTION_KEY']
                restic_service = ResticService(repo_path, repo_password)
                if not restic_service.is_installed():
                    log_and_flush("AVISO: Restic não instalado. Revertendo para backup padrão.")
                    deduplication_enabled = False
                else:
                    restic_service.init_repo(log_and_flush)

            db_type = getattr(server, 'db_type', 'postgres')
            
            # Define o nome do arquivo final (Agente retorna arquivo único comprimido)
            if mode == 'physical':
                backup_filename_agent = f"{new_backup.filename}.tar.gz"
            elif db_type == 'sqlserver':
                backup_filename_agent = f"{new_backup.filename}.trn" if mode == 'log' else f"{new_backup.filename}.bak"
            else:
                backup_filename_agent = f"{new_backup.filename}.dump"
            
            final_agent_path = os.path.join(backup_filepath, backup_filename_agent)
            
            agent_token = server.get_agent_token()
            headers = {'X-Agent-Token': agent_token}
            payload = {
                'db_name': db_name,
                'db_type': db_type,
                'mode': mode,
                'compression': compression,
                'options': {
                    'username': server.username,
                    'password': server.get_password(),
                    'host': 'localhost', # O agente roda localmente no servidor
                    'port': server.port
                }
            }
            
            try:
                log_and_flush("Solicitando backup ao agente e aguardando stream de dados...")
                with requests.post(f"{server.agent_url}/backup", json=payload, headers=headers, stream=True, timeout=(10, None)) as r:
                    r.raise_for_status()
                    
                    if deduplication_enabled and restic_service:
                        def progress_callback(p):
                            try:
                                pct = int(p * 100)
                                if pct % 5 == 0:
                                    with current_app.app_context():
                                        Backup.query.filter_by(id=new_backup.id).update({'percentage': pct})
                                        db.session.commit()
                            except: pass
                            
                        restic_comp = 'max' if compression == 'zstd' else ('off' if compression == 'none' else 'auto')

                        snapshot_id, size = restic_service.backup_from_iterator(
                            r.iter_content(chunk_size=1048576), # Chunks de 1MB para otimizar leitura do Restic
                            backup_filename_agent, 
                            tags=[server.name, db_name, 'agent'], 
                            log_callback=log_and_flush,
                            progress_callback=progress_callback,
                            backup_id=new_backup.id,
                            compression_level=restic_comp
                        )
                        
                        if snapshot_id == "restic_snapshot":
                            raise Exception("Falha no backup Restic: Snapshot ID não gerado (Stream vazio ou erro silencioso).")

                        log_and_flush(f"Backup deduplicado (Agente) concluído. Snapshot ID: {snapshot_id}")
                        new_backup.backup_format = 'restic'
                        new_backup.checksum = snapshot_id
                        new_backup.size_bytes = size
                        db.session.commit()
                    else:
                        with open(final_agent_path, 'wb') as f:
                            for chunk in r.iter_content(chunk_size=8192):
                                if chunk: f.write(chunk)
                        log_and_flush(f"Backup recebido do agente: {backup_filename_agent}")
                
            except requests.exceptions.RequestException:
                raise
            except Exception as e:
                raise Exception(f"Erro no Agente Remoto: {e}")

        # --- LÓGICA PADRÃO (AGENTLESS via Strategy) ---
        else:
            db_type = getattr(server, 'db_type', 'postgres')
            update_log(task_id, f'Executando estratégia de backup para {db_type}...')
            log_and_flush(f"\n--- INICIANDO BACKUP ({db_type.upper()}) ---")

            strategy = BackupStrategyFactory.get_strategy(db_type)
            strategy.perform_backup(
                server=server,
                db_name=db_name,
                backup_filepath=backup_filepath,
                log_callback=log_and_flush,
                # Passa o resto do contexto para a estratégia
                mode=mode,
                version_to_use=version_to_use,
                parallelism=parallelism,
                compression=compression,
                task_id=self.request.id or task_id,
                new_backup=new_backup,
                instance_path=instance_path,
                total_source_rows_ref={'value': total_source_rows}, # Passa como referência mutável
                deduplication_enabled=deduplication_enabled,
                lock_wait_timeout=lock_wait_timeout
            )

        new_backup.percentage = 95
        db.session.commit()
        update_log(task_id, 'Dump concluído. Finalizando...')
        
        # --- PÓS-PROCESSAMENTO (Verificação, Criptografia, Upload) ---
        final_upload_path = None
        final_upload_filename = new_backup.filename

        if new_backup.backup_format != 'restic':
            # --- VERIFICAÇÃO DE INTEGRIDADE (Restore de Teste) ---
            if verify_backup and mode == 'logical': # Verificação só faz sentido para backup lógico por enquanto
                update_log(task_id, 'Executando verificação de integridade (Restore de Teste)...')
                log_and_flush("\n--- VERIFICAÇÃO DE INTEGRIDADE ---")
                
                verify_db_name = f"verify_{new_backup.id}_{int(time.time())}"
                conn_string_admin = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}'"
                
                verify_source_path = backup_filepath
                temp_verify_file = None

                try:
                    # 0. Extração Restic (Se necessário)
                    if new_backup.backup_format == 'restic':
                        log_and_flush("Extraindo backup do Restic para validação...")
                        from app.services import ResticService
                        base_backup_dir = get_config('local_backup_path', '/app/backups')
                        repo_path = os.path.join(base_backup_dir, 'restic_repo')
                        repo_password = current_app.config['ENCRYPTION_KEY']
                        restic = ResticService(repo_path, repo_password)
                        
                        files = restic.ls_snapshot(new_backup.checksum)
                        if not files: raise Exception("Snapshot vazio.")
                        
                        temp_verify_file = os.path.join(current_app.instance_path, 'temp', f"verify_{task_id}_{files[0]}")
                        os.makedirs(os.path.dirname(temp_verify_file), exist_ok=True)
                        
                        restic.restore_dump(new_backup.checksum, files[0], temp_verify_file)
                        verify_source_path = temp_verify_file

                    # 1. Criar Banco Temporário
                    log_and_flush(f"Criando banco temporário: {verify_db_name}")
                    with psycopg.connect(conn_string_admin, connect_timeout=10) as conn:
                        conn.autocommit = True
                        with conn.cursor() as cur:
                            cur.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(verify_db_name)))
                    
                    # 2. Restaurar Backup
                    log_and_flush("Restaurando backup para validação...")
                    restore_env = os.environ.copy()
                    restore_env['PGPASSWORD'] = server.get_password()
                    pg_restore_cmd = _get_pg_command('pg_restore', version_to_use)
                    
                    verify_cmd = [pg_restore_cmd, '-h', server.host, '-p', str(server.port), '-U', server.username, '-d', verify_db_name, '-v', '-j', str(effective_parallelism), verify_source_path]
                    
                    process_verify = subprocess.Popen(verify_cmd, env=restore_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    _, stderr_verify = process_verify.communicate()
                    
                    if process_verify.returncode != 0:
                        stderr_text = stderr_verify.decode('utf-8', errors='ignore') if stderr_verify else ""
                        if process_verify.returncode == 1 and "errors ignored on restore" in stderr_text.lower():
                            log_and_flush(f"Aviso na verificação (Código 1): Objetos já existentes ignorados com sucesso.")
                        else:
                            raise Exception(f"Restore de verificação falhou (Código {process_verify.returncode}): {stderr_text[-300:]}")
                    
                    log_and_flush("Restore de verificação concluído com sucesso.")
                    update_log(task_id, "Backup verificado e funcional.")

                except Exception as e:
                    log_and_flush(f"FALHA NA VERIFICAÇÃO: {e}")
                    update_log(task_id, f"Falha na verificação: {e}", level='ERROR')
                    raise Exception(f"O backup foi criado, mas falhou na verificação de integridade: {e}")
                finally:
                    # 4. Limpeza
                    try:
                        with psycopg.connect(conn_string_admin, connect_timeout=10) as conn:
                            conn.autocommit = True
                            with conn.cursor() as cur:
                                cur.execute(psycopg.sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(psycopg.sql.Identifier(verify_db_name)))
                        log_and_flush(f"Banco temporário {verify_db_name} removido.")
                    except Exception as e:
                        log_and_flush(f"Erro ao remover banco temporário: {e}")
                    
                    if temp_verify_file and os.path.exists(temp_verify_file):
                        try: os.remove(temp_verify_file)
                        except: pass
            
            if os.path.isdir(backup_filepath):
                items = os.listdir(backup_filepath)
                # Otimização: Se for arquivo único do SQL Server (.bak), pula o ZIP
                is_sqlserver_bak = (len(items) == 1 and os.path.isfile(os.path.join(backup_filepath, items[0])) and items[0].lower().endswith('.bak'))
                # Otimização WAL ZSTD inline: pacote .tar.zst já gerado durante o stream OpenSSH
                is_prebuilt_wal_zst = (
                    mode == 'wal'
                    and len(items) == 1
                    and os.path.isfile(os.path.join(backup_filepath, items[0]))
                    and items[0].lower().endswith(('.tar.zst', '.tar.zstd'))
                )
                if is_sqlserver_bak:
                    single_file = items[0]
                    log_and_flush(f"Arquivo SQL Server detectado ({single_file}). Mantendo arquivo nativo .bak.")
                    final_upload_path = os.path.join(backup_dir, single_file)
                    shutil.move(os.path.join(backup_filepath, single_file), final_upload_path)
                    shutil.rmtree(backup_filepath)
                    final_upload_filename = single_file
                elif is_prebuilt_wal_zst:
                    single_file = items[0]
                    log_and_flush(f"Pacote WAL ZSTD já gerado via stream inline ({single_file}). Pulando compactação ZIP.")
                    final_upload_path = os.path.join(backup_dir, single_file)
                    shutil.move(os.path.join(backup_filepath, single_file), final_upload_path)
                    shutil.rmtree(backup_filepath)
                    final_upload_filename = single_file
                elif mode == 'wal' and len(items) > 0 and compression != 'none' and shutil.which('zstd') and shutil.which('tar'):
                    from app.utils import compress_directory_tar_zst_with_logging
                    tar_zst_path = os.path.join(backup_dir, f"{new_backup.filename}.tar.zst")
                    compress_directory_tar_zst_with_logging(backup_filepath, tar_zst_path, log_and_flush)
                    final_upload_path = tar_zst_path
                    final_upload_filename = f"{new_backup.filename}.tar.zst"
                    shutil.rmtree(backup_filepath)
                else:
                    zip_base_path = os.path.join(backup_dir, new_backup.filename)
                    zip_filepath = compress_directory_with_logging(backup_filepath, zip_base_path, log_and_flush)
                    final_upload_path = zip_filepath
                    final_upload_filename = f"{new_backup.filename}.zip"
                    shutil.rmtree(backup_filepath)
                
                if encryption_enabled:
                    log_and_flush("Iniciando criptografia AES-256 do arquivo de backup...")
                    t_enc_start = time.time()
                    enc_filepath = f"{final_upload_path}.enc"
                    enc_key = os.environ.get('BACKUP_ENCRYPTION_KEY', current_app.config['ENCRYPTION_KEY'])
                    encrypt_file(final_upload_path, enc_filepath, enc_key)
                    os.remove(final_upload_path)
                    t_enc_dur = time.time() - t_enc_start
                    enc_size_mb = os.path.getsize(enc_filepath) / (1024 * 1024)
                    e_size_str = f"{enc_size_mb / 1024:.2f} GB" if enc_size_mb >= 1024 else f"{enc_size_mb:.2f} MB"
                    log_and_flush(f"Criptografia concluída com sucesso em {t_enc_dur:.2f}s. Tamanho criptografado: {e_size_str}.")
                    
                    final_upload_path = enc_filepath
                    final_upload_filename = f"{final_upload_filename}.enc"
                    
                    try:
                        log_and_flush("Calculando checksum (SHA256)...")
                        t_hash_start = time.time()
                        file_hash = calculate_file_hash(final_upload_path)
                        t_hash_dur = time.time() - t_hash_start
                        new_backup.checksum = file_hash
                        log_and_flush(f"Checksum calculado com sucesso em {t_hash_dur:.2f}s: {file_hash}")
                    except Exception as e:
                        log_and_flush(f"Aviso: Falha ao calcular checksum: {e}")

                new_backup.filename = final_upload_filename
            else:
                final_upload_path = backup_filepath
                final_upload_filename = new_backup.filename

            if final_upload_path and os.path.exists(final_upload_path):
                new_backup.size_bytes = os.path.getsize(final_upload_path)
            # CRÍTICO: Comita filename/size_bytes/checksum ANTES de iniciar upload para nuvem ou SSH.
            # Evita deixar transação aberta ('idle in transaction') segurando row lock na tabela backups
            # durante horas de upload no obsutil/S3.
            db.session.commit()
        else:
            log_and_flush("Backup Restic concluído. Sincronização com a nuvem deve ser feita separadamente.")
            db.session.commit()

        if cloud_storage_id and final_upload_path:
            try:
                log_and_flush(f"Iniciando upload para armazenamento em nuvem (Storage ID: {cloud_storage_id})...")
                t_up_start = time.time()
                upload_backup_to_cloud(final_upload_path, final_upload_filename, task_id, log_and_flush)
                t_up_dur = time.time() - t_up_start
                log_and_flush(f"Upload para a nuvem concluído com sucesso em {t_up_dur:.2f}s.")
            except Exception as upload_error:
                log_and_flush(f"\nAVISO: O backup local foi concluído com sucesso, mas o upload para a nuvem falhou: {upload_error}")
                update_log(task_id, f"Falha no upload para nuvem: {upload_error}", level='WARNING')

        # Coleta snapshot de especificações para o Playbook de DR (Modo Desastre)
        # Cooldown de 6h por servidor e pula WAL/log: evita abrir sessões SSH redundantes
        # a cada 10 min de coleta WAL ou em múltiplos dumps lógicos de um mesmo host.
        if db_type == 'postgres' and mode not in ('log', 'wal') and server.ssh_user:
            try:
                from app.models import ServerSpecsHistory
                recent_spec = ServerSpecsHistory.query.filter(
                    ServerSpecsHistory.server_id == server.id,
                    ServerSpecsHistory.timestamp >= dt.utcnow() - timedelta(hours=6),
                ).first()
                db.session.commit()  # Fecha transação de leitura antes de abrir SSH
                if recent_spec:
                    log_and_flush("Snapshot de especificações DR já coletado nas últimas 6h para este servidor. Pulando coleta redundante.")
                else:
                    log_and_flush("Coletando especificações de hardware e PostgreSQL para o Playbook de DR (Modo Desastre)...")
                    specs = collect_server_specs_via_ssh(server)
                    new_snap = ServerSpecsHistory(
                        server_id=server.id,
                        specs=json.dumps(specs)
                    )
                    db.session.add(new_snap)
                    db.session.commit()
                    log_and_flush("Snapshot de especificações coletado e salvo com sucesso no histórico de DR.")
            except Exception as spec_err:
                db.session.rollback()
                log_and_flush(f"Aviso: Não foi possível coletar especificações do servidor para o DR: {spec_err}")

        if new_backup.mode == 'physical':
            try:
                from app.utils import parse_backup_label, verify_wal_chain
                log_and_flush("Analisando metadados do 'backup_label' e validando a cadeia de WAL...")
                label_info = parse_backup_label(backup_filepath)
                if label_info:
                    new_backup.first_lsn = label_info.get('start_wal_file') or label_info.get('start_lsn')
                    new_backup.last_lsn = label_info.get('stop_wal_file') or label_info.get('stop_lsn')
                    new_backup.checkpoint_lsn = label_info.get('checkpoint_lsn')
                    db.session.commit()
                    log_and_flush(f"WAL Inicial: {new_backup.first_lsn} | WAL Final: {new_backup.last_lsn}")
                    
                    base_backup_dir = get_config('local_backup_path', '/app/backups')
                    wal_dir = os.path.join(base_backup_dir, getattr(server, 'environment', 'PRD') or 'PRD', 'wal')
                    if os.path.exists(wal_dir) and label_info.get('start_wal_file'):
                        is_valid, missing, scanned_cnt, val_msg = verify_wal_chain(wal_dir, label_info.get('start_wal_file'), label_info.get('stop_wal_file'))
                        log_and_flush(f"Validação da Cadeia de WAL: {val_msg}")
            except Exception as label_err:
                log_and_flush(f"Aviso ao analisar backup_label: {label_err}")

        new_backup.status = 'Success'
        new_backup.percentage = 100
        new_backup.finished_at = dt.utcnow()
        db.session.commit()
        update_log(task_id, 'Backup concluído com sucesso!')
        log_and_flush("\n--- FINALIZAÇÃO ---")
        log_and_flush("Backup concluído com sucesso.")

        if not server.use_agent and 'strategy' in locals():
            try:
                strategy.post_backup_success(server=server, db_name=db_name, backup_filepath=backup_filepath, log_callback=log_and_flush, task_id=task_id)
            except Exception as e_clean:
                log_and_flush(f"Aviso: Erro na limpeza pós-backup: {e_clean}")

        if schedule_id:
            cleanup_old_backups(schedule_id)

        # --- AUTO-ENCADEAMENTO IMEDIATO DE BACKLOG WAL ---
        # Quando o lote WAL concluiu com sucesso, limpou os arquivos coletados na origem e ainda há
        # backlog pendente, dispara imediatamente o próximo lote sem aguardar os 10 min do scheduler.
        if (
            mode == 'wal'
            and not server.use_agent
            and 'strategy' in locals()
            and getattr(strategy, 'has_remaining_wal_backlog', False)
            and getattr(strategy, 'collected_wal_files', None)
        ):
            try:
                should_chain = True
                next_dest_path = backup_dir
                if schedule_id:
                    from app.models import Schedule
                    sched_obj = Schedule.query.get(schedule_id)
                    if sched_obj and not sched_obj.is_active:
                        should_chain = False
                        log_and_flush("Agendamento WAL desativado; interrompendo drenagem automática de backlog.")
                    elif sched_obj:
                        from app.utils import get_local_datetime
                        local_now = get_local_datetime(dt.utcnow()) or dt.now()
                        next_dest_path = os.path.join(local_now.strftime('%Y%m%d'), sched_obj.name.replace(' ', '_'))

                if should_chain:
                    remaining_cnt = getattr(strategy, 'remaining_wal_backlog_count', 0)
                    from app.services.backup import run_backup_task
                    chained_bkp = run_backup_task(
                        current_app._get_current_object(),
                        server.id,
                        db_name,
                        backup_destination_path=next_dest_path,
                        parallelism=parallelism,
                        schedule_id=schedule_id,
                        cloud_storage_id=cloud_storage_id,
                        encryption_enabled=encryption_enabled,
                        mode='wal',
                        compression=compression,
                        backup_type=backup_type or new_backup.backup_type,
                    )
                    if chained_bkp:
                        log_and_flush(
                            f"Backlog WAL restante (~{remaining_cnt} arquivo(s)). "
                            f"Próximo lote enfileirado imediatamente (Backup ID: {chained_bkp.id}, Task: {chained_bkp.task_id})."
                        )
                    else:
                        log_and_flush(
                            f"Backlog WAL restante (~{remaining_cnt} arquivo(s)), mas disparo imediato foi pausado "
                            f"pela trava de concorrência (ex: backup físico ou outro WAL já ativo)."
                        )
            except Exception as chain_err:
                log_and_flush(f"Aviso: Falha ao auto-encadear próximo lote de WAL (será retomado no próximo ciclo): {chain_err}")

    except Retry as retry_err:
        if task_lock:
            try:
                release_task_lock(task_lock)
            except Exception:
                pass
            task_lock = None
        raise retry_err

    except InvalidToken:
        error_message = "A chave de criptografia mudou. Edite o servidor no painel e salve a senha novamente."
        print(f"ERRO DE CRIPTOGRAFIA NA TASK {task_id}: {error_message}", flush=True)
        
        if log_file:
            try:
                log_file.write(f"\n--- ERRO ---\n{error_message}\n")
            except: pass
        
        if new_backup:
            try:
                new_backup.status = 'Failed'
                new_backup.error_details = error_message
                update_log(task_id, error_message, level='ERROR')
            except Exception: pass

    except (OperationalError, requests.exceptions.RequestException) as e:
        print(f"Erro de conexão (OperationalError/Request) na task {task_id}: {e}. Abortando...", flush=True)
        try: db.session.rollback()
        except: pass
        if new_backup:
            try:
                new_backup.status = 'Failed'
                new_backup.error_details = f"Falha de conexão com o servidor ou banco: {str(e)}"
                db.session.commit()
            except: pass

    except Exception as e:
        try: db.session.rollback()
        except: pass
        
        error_message = str(e)
        print(f"ERRO FATAL NA TASK DE BACKUP {task_id}: {error_message}", flush=True)
        traceback.print_exc()
        
        if log_file:
            try:
                log_file.write("\n--- ERRO ---\n")
                log_file.write(error_message + '\n')
            except: pass
        
        if new_backup:
            try:
                new_backup.status = 'Failed'
                new_backup.error_details = error_message
                update_log(task_id, f"Erro crítico: {error_message}", level='ERROR')
            except Exception as inner_e:
                print(f"Erro ao atualizar status para Failed: {inner_e}", flush=True)
                # Tenta forçar a atualização caso a conexão tenha caído
                try:
                    db.session.rollback()
                    new_backup = Backup.query.get(new_backup.id)
                    if new_backup:
                        new_backup.status = 'Failed'
                        new_backup.error_details = error_message
                        db.session.commit()
                except: pass
    finally:
        if task_lock:
            try:
                release_task_lock(task_lock)
            except Exception:
                pass
            task_lock = None
        if log_file:
            try: log_file.close()
            except: pass
        try:
            if new_backup:
                # Tenta garantir que o objeto esteja na sessão e atualizado
                try:
                    # Refresh seguro em caso de sessão corrompida
                    if new_backup not in db.session:
                        new_backup = Backup.query.get(new_backup.id)
                except Exception:
                    db.session.rollback()
                    new_backup = Backup.query.get(new_backup.id)

                if new_backup:
                    now = dt.utcnow()
                    if new_backup.started_at and now < new_backup.started_at:
                        now = new_backup.started_at
                    new_backup.finished_at = now
                    
                    # Garante que, se deu erro, o status não fique como Running/Backing up
                    if new_backup.status in ['Running', 'Backing up']:
                        new_backup.status = 'Failed'
                        if not new_backup.error_details:
                            new_backup.error_details = "Tarefa abortada inesperadamente."
                            
                    db.session.commit()
        except Exception as e:
            print(f"Erro ao finalizar task de backup {task_id}: {e}", flush=True)
            try: db.session.rollback()
            except: pass
        
        # Envia notificação para o Teams
        try:
            from app.notifications import send_notification
            send_notification(new_backup)
        except Exception as e:
            print(f"Erro ao tentar enviar notificação do Teams: {e}", flush=True)

        try: db.session.remove()
        except: pass
