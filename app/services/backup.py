import os
import time
import re
from uuid import uuid4
from datetime import datetime as dt
from flask import current_app

try:
    import pyodbc
except ImportError:
    pyodbc = None

try:
    import pymysql
except ImportError:
    pymysql = None

import psycopg

from app.models import db, Server, Backup, Schedule
from app.utils import get_local_datetime

def check_pause_state(backup_id, log_callback):
    """Verifica se o backup está pausado e bloqueia a execução até ser retomado."""
    if not backup_id: return
    try:
        # Usa um contexto de aplicação para garantir acesso ao DB dentro da thread
        with current_app.app_context():
            # Verifica status no banco (refresh para pegar alteração externa)
            backup = Backup.query.get(backup_id)
            if backup and backup.status == 'Paused':
                log_callback(">>> BACKUP PAUSADO PELO USUÁRIO. AGUARDANDO... <<<")
                while True:
                    time.sleep(2)
                    db.session.expire(backup) # Força recarga do objeto
                    db.session.refresh(backup)
                    if backup.status != 'Paused':
                        if backup.status == 'Running': log_callback(">>> BACKUP RETOMADO <<<")
                        elif backup.status == 'Cancelled': raise Exception("Backup cancelado durante a pausa.")
                        break
    except Exception as e:
        if "cancelado" in str(e).lower(): raise e

def get_schedule_job_folder_name(schedule):
    """Gera um nome de pasta padronizado para um job de agendamento."""
    return f"{schedule.name.replace(' ', '_')}_{schedule.server.name}"


def normalize_backup_scope(mode, db_name):
    """Normaliza o escopo do backup para o cluster quando o modo for físico ou WAL."""
    normalized_mode = (mode or 'logical').strip().lower()
    normalized_db_name = (db_name or '').strip()

    if normalized_mode in {'physical', 'wal'}:
        return normalized_mode, 'ALL'

    return normalized_mode, normalized_db_name


def get_databases_for_server(server):
    """
    Retorna a lista de nomes de bancos de dados disponíveis em um servidor.
    Suporta PostgreSQL, SQL Server, MySQL/MariaDB e Agente Remoto.
    """
    if not server:
        return []

    db_type = getattr(server, 'db_type', 'postgres')
    dbs = []

    # 1. Tenta via Agente Remoto (se ativado)
    if server.use_agent and server.agent_url:
        try:
            import requests
            token = server.get_agent_token()
            headers = {'X-Agent-Token': token} if token else {}
            payload = {
                'host': 'localhost',
                'port': server.port,
                'username': server.username,
                'password': server.get_password()
            }
            base_url = server.agent_url.rstrip('/')
            resp = requests.post(f"{base_url}/databases", json=payload, headers=headers, timeout=10)
            if resp.status_code == 200:
                dbs = resp.json()
                if isinstance(dbs, list):
                    return dbs
        except Exception as e:
            if hasattr(current_app, 'logger'):
                current_app.logger.warning(f"Erro ao listar bancos via Agente em {server.name}: {e}")

    # 2. Conexão direta por tipo de banco
    try:
        if db_type == 'sqlserver':
            if pyodbc:
                conn_str = (
                    f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                    f"SERVER={server.host},{server.port};"
                    f"DATABASE=master;"
                    f"UID={server.username};PWD={server.get_password()};"
                    f"TrustServerCertificate=yes;"
                    f"Connection Timeout=5;"
                )
                with pyodbc.connect(conn_str) as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT name FROM sys.databases WHERE name NOT IN ('master', 'tempdb', 'model', 'msdb')")
                    dbs = [row[0] for row in cursor.fetchall()]
        elif db_type in ['mysql', 'mariadb']:
            if pymysql:
                conn = pymysql.connect(host=server.host, port=server.port, user=server.username, password=server.get_password(), connect_timeout=5)
                with conn.cursor() as cursor:
                    cursor.execute("SHOW DATABASES")
                    dbs = [row[0] for row in cursor.fetchall() if row[0] not in ('information_schema', 'mysql', 'performance_schema', 'sys')]
                conn.close()
        elif db_type == 'mongodb':
            try:
                import pymongo
                client = pymongo.MongoClient(
                    host=server.host,
                    port=int(server.port or 27017),
                    username=server.username,
                    password=server.get_password(),
                    authSource='admin',
                    serverSelectionTimeoutMS=5000
                )
                dbs = [d for d in client.list_database_names() if d not in ('admin', 'config', 'local')]
                client.close()
            except Exception as mongo_err:
                if hasattr(current_app, 'logger'):
                    current_app.logger.error(f"Erro ao listar bancos MongoDB em {server.name}: {mongo_err}")
        else:
            # Postgres
            conn_string = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}' connect_timeout=5"
            with psycopg.connect(conn_string, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT datname FROM pg_database WHERE datistemplate = false AND datallowconn = true ORDER BY datname;")
                    dbs = [row[0] for row in cur.fetchall()]
    except Exception as e:
        if hasattr(current_app, 'logger'):
            current_app.logger.error(f"Erro ao conectar e listar bancos em {server.name}: {e}")

    return dbs


def sync_schedule_databases(schedule):
    """
    Sincroniza os bancos do agendamento com o servidor real.
    - Se a tag __AUTO__ ou __ALL__ estiver presente, atualiza a lista com todos os bancos do servidor.
    - NUNCA remove seleções manuais de bancos para evitar perda de configuração.
    """
    server = schedule.server
    if not server or not schedule.database_names:
        return

    has_auto = '__AUTO__' in schedule.database_names or '__ALL__' in schedule.database_names
    if not has_auto:
        # Mantém a seleção manual intacta para não perder bancos configurados pelo usuário
        return

    try:
        server_dbs = get_databases_for_server(server)
        if server_dbs:
            new_schedule_dbs = set(server_dbs)
            new_schedule_dbs.add('__AUTO__')
            final_db_string = ",".join(sorted(list(new_schedule_dbs)))
            if final_db_string != schedule.database_names:
                schedule.database_names = final_db_string
                db.session.commit()
                print(f"Agendamento '{schedule.name}' sincronizado. Bancos atualizados.")
    except Exception as e:
        print(f"Erro ao sincronizar bancos para o agendamento {schedule.id}: {e}")


def run_backup_task(app, server_id, db_name, backup_destination_path=None, parallelism=1, schedule_id=None, cloud_storage_id=None, encryption_enabled=False, mode='logical', verify_backup=False, compression='gzip', deduplication_enabled=False, priority=5, backup_type=None, lock_wait_timeout=None):
    """
    Registra o backup no DB, inicia a thread e retorna o objeto de backup.
    """
    mode, db_name = normalize_backup_scope(mode, db_name)
    server = Server.query.get(server_id)
    if not server:
        return None

    # --- TRAVA DE DISPARO ANTI-ENFILEIRAMENTO (PRE-DISPATCH LOCK) ---
    # Impede a criação de registros no banco e o enfileiramento no Celery
    # se o servidor já tiver um backup ativo do mesmo modo (ou físico vs wal)
    from app.models import Backup
    if mode in ['wal', 'physical']:
        active_same_mode = Backup.query.filter(
            Backup.server_id == server.id,
            Backup.mode == mode,
            Backup.status.in_(['Pending', 'Running', 'Backing up'])
        ).first()

        if active_same_mode:
            current_app.logger.info(
                f"[DISPATCH LOCK] Servidor '{server.name}' já possui tarefa do modo '{mode}' ativa "
                f"(ID: {active_same_mode.id}, Status: {active_same_mode.status}). Disparo ignorado para evitar enfileiramento."
            )
            return None

    if mode == 'wal':
        active_physical = Backup.query.filter(
            Backup.server_id == server.id,
            Backup.mode == 'physical',
            Backup.status.in_(['Pending', 'Running', 'Backing up'])
        ).first()

        if active_physical:
            current_app.logger.info(
                f"[DISPATCH LOCK] Servidor '{server.name}' possui Backup Físico em andamento "
                f"(ID: {active_physical.id}). Disparo de WAL suspenso até a conclusão do backup físico."
            )
            return None
    
    # Tenta detectar a versão do servidor se não estiver definida, para passar para a thread
    server_version_detected = server.version
    if not server_version_detected:
        try:
            if getattr(server, 'db_type', 'postgres') == 'sqlserver':
                if pyodbc:
                    conn_str = (
                        f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                        f"SERVER={server.host},{server.port};"
                        f"DATABASE=master;"
                        f"UID={server.username};PWD={server.get_password()};"
                        f"TrustServerCertificate=yes;"
                        f"Connection Timeout=5;"
                    )
                    with pyodbc.connect(conn_str) as conn:
                        cursor = conn.cursor()
                        cursor.execute("SELECT @@VERSION")
                        full_version = cursor.fetchone()[0]
                        server_version_detected = full_version.split('\n')[0][:50] # Trunca para evitar erro de coluna varchar(50)
                        server.version = server_version_detected
                        db.session.commit()
            elif getattr(server, 'db_type', 'postgres') in ['mysql', 'mariadb']:
                if pymysql:
                    conn = pymysql.connect(
                        host=server.host,
                        port=server.port,
                        user=server.username,
                        password=server.get_password(),
                        connect_timeout=5
                    )
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT VERSION()")
                        server_version_detected = cursor.fetchone()[0]
                        server.version = server_version_detected
                        db.session.commit()
                    conn.close()
            else:
                conn_string = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}' connect_timeout=5"
                with psycopg.connect(conn_string) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT setting FROM pg_settings WHERE name = 'server_version'")
                        full_version = cur.fetchone()[0]
                        server_version_detected = full_version.split('.')[0]
                        # Atualiza no banco para evitar re-detecção futura
                        server.version = server_version_detected
                        db.session.commit()
        except Exception as e:
            current_app.logger.warning(f"Falha ao detectar versão do servidor {server.name} ao criar backup: {e}")

    task_id = str(uuid4())
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    
    if mode == 'physical':
        # Backup físico é do cluster inteiro, então o nome reflete isso
        dump_filename = f"{server.name}_FULL_CLUSTER_{timestamp}"
        bkp_fmt = 'tar'
    elif mode in ['full', 'diff', 'log']: # Modos SQL Server
        # Nomenclatura personalizada: FULL, DIFF, LOG
        type_label = "FULL"
        if mode == 'diff':
            type_label = "DIFF"
        elif mode == 'log':
            type_label = "LOG"
        dump_filename = f"{server.name}_{db_name}_{type_label}_{timestamp}"
        bkp_fmt = 'bak'
    else:
        dump_filename = f"{server.name}_{db_name}_{timestamp}"
        bkp_fmt = 'directory'
    
    log_filename = f"{dump_filename}.log"

    # Define o diretório raiz para todos os backups dentro do contêiner.
    from app.config_utils import get_config
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    
    # 2. Organização por Ambiente: Normalização para casar EXATAMENTE com volumes Docker.
    # Mapeia aliases comuns para os nomes de pastas definidos no docker-compose.
    env_raw = (server.environment or 'General').upper()
    env_mapping = {
        'PRODUCTION': 'PRD', 'PRD': 'PRD', 'PR': 'PRD', 'PRODUÇÃO': 'PRD',
        'DEVELOPMENT': 'DEV', 'DEV': 'DEV', 'DESENVOLVIMENTO': 'DEV',
        'PREPRD': 'PREPRD', 'PRE-PROD': 'PREPRD', 'PRÉ-PRODUÇÃO': 'PREPRD'
    }
    env_folder = env_mapping.get(env_raw, re.sub(r'[^A-Z0-9_\-]', '_', env_raw))
    
    # 3. Constrói o caminho final. 
    # Forçamos o sub_path a ser relativo e removemos duplicações caso já venha pré-formatado com base_backup_dir ou env_folder.
    sub_path = backup_destination_path.strip('/').strip('\\') if backup_destination_path else ""
    
    # Remove prefixo duplicado '/app/backups' ou 'app/backups' se estiver presente no sub_path
    base_clean = base_backup_dir.strip('/').strip('\\')
    if sub_path.startswith(base_clean):
        sub_path = sub_path[len(base_clean):].strip('/').strip('\\')
    
    # Remove prefixo duplicado do ambiente (ex: 'PREPRD', 'PRD', 'DEV') se estiver presente
    if sub_path.startswith(env_folder):
        sub_path = sub_path[len(env_folder):].strip('/').strip('\\')

    final_destination_path = os.path.join(base_backup_dir, env_folder, sub_path)
    
    # Log de depuração para verificar o caminho real sendo utilizado pelo container
    current_app.logger.info(f"BACKUP PATH: O backup será salvo em {final_destination_path}")

    os.makedirs(final_destination_path, exist_ok=True)

    # Se for agendado, pega a compressão do agendamento
    backup_type_to_use = backup_type or 'full' # Default para manual/agendado se não passado
    if schedule_id:
        schedule = Schedule.query.get(schedule_id)
        if schedule: 
            compression = schedule.compression
            deduplication_enabled = schedule.deduplication_enabled
            if not backup_type: # Só pega do schedule se o scheduler não informou um tipo explicitamente
                # Lógica de Estratégia Inteligente (Full Domingo, Incr outros dias)
                if schedule.backup_type == 'auto_full_sunday':
                    # 6 = Domingo no Python datetime.weekday()
                    if dt.utcnow().weekday() == 6:
                        backup_type_to_use = 'full'
                    else:
                        backup_type_to_use = 'incr'
                else:
                    backup_type_to_use = schedule.backup_type

    new_backup = Backup(
        task_id=task_id,
        server_id=server.id,
        schedule_id=schedule_id,
        cloud_storage_id=cloud_storage_id,
        database_name=db_name,
        filename=dump_filename, # Este é o nome do diretório
        backup_format=bkp_fmt,
        mode=mode,
        compression=compression,
        backup_type=backup_type_to_use,
        status='Pending', # Inicia como pendente
        log_file=log_filename,
        destination_path=os.path.abspath(final_destination_path),
        encryption_enabled=encryption_enabled,
    )
    db.session.add(new_backup)
    db.session.commit()

    # Garante que o diretório e o log inicial existam imediatamente no disco
    try:
        abs_dest = os.path.abspath(final_destination_path)
        os.makedirs(abs_dest, exist_ok=True)
        init_log_path = os.path.join(abs_dest, log_filename)
        if not os.path.exists(init_log_path):
            with open(init_log_path, 'w', encoding='utf-8') as f_init:
                f_init.write(f"[{dt.utcnow().strftime('%Y-%m-%d %H:%M:%S')}] [INFO] Tarefa registrada com sucesso. Status: Pending. Aguardando execução do worker...\n")
    except Exception as e_init:
        print(f"Aviso ao criar arquivo de log inicial: {e_init}", flush=True)

    # Dispara a tarefa do Celery
    # queue= explícito: não depende do task_routes carregado na inicialização do worker
    from app.tasks import perform_backup
    perform_backup.apply_async(
        args=[task_id, server_id, db_name, final_destination_path, schedule_id, app.root_path, int(parallelism), server_version_detected, cloud_storage_id, app.instance_path, encryption_enabled, mode, verify_backup, compression, deduplication_enabled],
        kwargs={'lock_wait_timeout': lock_wait_timeout},
        task_id=task_id,
        queue='queue_logical',
        priority=priority
    )
    return new_backup

def run_backup_cycle_test(app, server_id):
    """
    Executa um teste de ciclo completo (Full -> Diff -> Log) para validar a estratégia de backup.
    Focado em SQL Server.
    """
    server = Server.query.get(server_id)
    if not server:
        raise Exception("Servidor não encontrado.")

    if getattr(server, 'db_type', 'postgres') != 'sqlserver':
        raise Exception("Teste de ciclo Full/Diff/Log suportado apenas para SQL Server no momento.")

    if not pyodbc:
        raise Exception("Driver pyodbc não instalado.")

    task_id = str(uuid4())
    test_db_name = f"CYCLE_TEST_{int(time.time())}"
    results = []

    conn_str = (
        f"DRIVER={{ODBC Driver 18 for SQL Server}};"
        f"SERVER={server.host},{server.port};"
        f"DATABASE=master;"
        f"UID={server.username};PWD={server.get_password()};"
        f"TrustServerCertificate=yes;Connection Timeout=10;"
    )

    try:
        with pyodbc.connect(conn_str, autocommit=True) as conn:
            cursor = conn.cursor()
            
            # 1. Setup: Criar Banco de Teste
            safedb = test_db_name.replace(']', ']]')
            cursor.execute(f"CREATE DATABASE [{safedb}]")  # nosec B608
            cursor.execute(f"ALTER DATABASE [{safedb}] SET RECOVERY FULL")  # nosec B608
            results.append(f"Banco de teste '{test_db_name}' criado.")

            # Helper para inserir dados
            def insert_data(step):
                cursor.execute(f"USE [{safedb}]")  # nosec B608
                cursor.execute("IF OBJECT_ID('TestTable', 'U') IS NULL CREATE TABLE TestTable (ID INT IDENTITY, Step VARCHAR(50), Date DATETIME)")
                cursor.execute("INSERT INTO TestTable (Step, Date) VALUES (?, GETDATE())", (step,))
                results.append(f"Dados inseridos: {step}")

            # 2. Backup FULL
            insert_data("Before_Full")
            full_backup = run_backup_task(app, server_id, test_db_name, mode='full', priority=10)
            results.append(f"Backup FULL iniciado (ID: {full_backup.id})")
            time.sleep(5) # Aguarda um pouco para garantir timestamp diferente

            # 3. Backup DIFF
            insert_data("Before_Diff")
            diff_backup = run_backup_task(app, server_id, test_db_name, mode='diff', priority=10)
            results.append(f"Backup DIFF iniciado (ID: {diff_backup.id})")
            time.sleep(5)

            # 4. Backup LOG
            insert_data("Before_Log")
            log_backup = run_backup_task(app, server_id, test_db_name, mode='log', priority=10)
            results.append(f"Backup LOG iniciado (ID: {log_backup.id})")

    except Exception as e:
        results.append(f"ERRO FATAL: {e}")
        # Tenta limpar em caso de erro
        try: cursor.execute(f"DROP DATABASE [{safedb}]")  # nosec B608
        except: pass
        raise e

    return results

def get_backup_tree(server_id, db_name):
    """
    Retorna uma estrutura de árvore dos backups (Full -> [Diffs, Logs]) para seleção visual.
    """
    backups = Backup.query.filter(
        Backup.server_id == server_id,
        db.or_(Backup.database_name == db_name, Backup.database_name == 'ALL'),
        Backup.status == 'Success'
    ).order_by(Backup.created_at.asc()).all()

    roots = []
    current_root = None

    for b in backups:
        b_dict = b.to_dict()
        local_dt = get_local_datetime(b.created_at)
        b_dict['created_at'] = local_dt.strftime('%Y-%m-%d %H:%M:%S')
        b_dict['label'] = f"{b.mode.upper()} - {local_dt.strftime('%d/%m %H:%M')}"
        
        if b.mode in ['full', 'physical', 'logical']:
            current_root = b_dict
            current_root['children'] = []
            roots.append(current_root)
        else:
            if current_root:
                current_root['children'].append(b_dict)
    
    # Retorna do mais recente para o mais antigo
    return list(reversed(roots))
