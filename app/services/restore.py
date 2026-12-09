import os
import time
from uuid import uuid4
from datetime import datetime as dt, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from dateutil.tz import gettz as ZoneInfo

try:
    import pyodbc
except ImportError:
    pyodbc = None

from app.models import db, Server, Backup, Restore, Migration
from app.utils import get_local_datetime
from app.config_utils import get_config as get_config_service

def run_restore_task(app, server_id, new_db_name, db_owner, backup_file=None, backup_path=None, parallelism=1, server_version=None, target_time=None, target_action='promote', masking_enabled=False, backup_id=None, restic_snapshot_id=None, source_server_id=None, source_db_name=None, restore_mode='clean', move_files=None, wal_backup_id=None, skip_base_extraction=False, custom_wal_path=None, schemas=None):
    task_id = str(uuid4())
    source_filename = ""
    backup_filepath_for_thread = ""

    if backup_file:
        # Lógica para upload de arquivo
        source_filename = backup_file.filename
        upload_folder = os.path.join(app.instance_path, 'uploads')
        os.makedirs(upload_folder, exist_ok=True)
        backup_filepath_for_thread = os.path.join(upload_folder, f"{task_id}_{source_filename}")
        backup_file.save(backup_filepath_for_thread)
    elif backup_path:
        source_filename = os.path.basename(backup_path)
        # Lógica para caminho no servidor
        # Constrói o caminho absoluto para o arquivo de backup dentro do volume montado.
        from app.routes import get_config
        base_backup_dir = get_config('local_backup_path', '/app/backups')
        backup_filepath_for_thread = os.path.join(base_backup_dir, backup_path)
    elif source_server_id and source_db_name:
        source_filename = f"PITR: {source_db_name} @ {target_time}"
    elif not restic_snapshot_id:
        return None # Nenhum método de restore válido

    if not server_id:
        if backup_id:
            bkp = Backup.query.get(backup_id)
            if bkp and bkp.server_id:
                server_id = bkp.server_id
        if not server_id and source_filename:
            prefix = source_filename.split('_')[0]
            if prefix:
                srv = Server.query.filter(Server.name.ilike(prefix)).first()
                if srv:
                    server_id = srv.id
        if not server_id:
            host_ip = os.getenv('HOST_IP')
            if host_ip:
                srv = Server.query.filter_by(host=host_ip).first()
                if srv:
                    server_id = srv.id

    restore_entry = Restore(task_id=task_id, server_id=server_id, source_filename=source_filename, new_db_name=new_db_name, db_owner=db_owner, backup_id=backup_id)
    db.session.add(restore_entry)
    db.session.commit()

    # Dispara a tarefa do Celery
    # queue= explícito: não depende do task_routes carregado na inicialização do worker
    from app.tasks import perform_restore
    perform_restore.apply_async(
        args=[task_id, server_id, new_db_name, db_owner, backup_filepath_for_thread,
              app.instance_path, app.root_path, parallelism, target_time, target_action,
              masking_enabled, restic_snapshot_id, source_server_id, source_db_name, restore_mode],
        kwargs=dict(move_files=move_files, wal_backup_id=wal_backup_id,
                    skip_base_extraction=skip_base_extraction, custom_wal_path=custom_wal_path,
                    schemas=schemas),
        task_id=task_id,
        queue='queue_physical'
    )

    return restore_entry

def get_restore_chain_preview(server_id, db_name, target_time, backup_id=None):
    """
    Simula a construção da cadeia de restore (Full -> Diff -> Logs) para visualização.
    Retorna lista de backups.
    """
    try:
        # Remove timezone para comparação simples no banco
        clean_time_str = target_time.split('+')[0].replace('T', ' ')
        try:
            target_dt = dt.strptime(clean_time_str, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            target_dt = dt.strptime(clean_time_str, '%Y-%m-%d %H:%M')
            
        # FIX: Conversão de Timezone (Local -> UTC)
        tz_name = get_config_service('system_timezone', 'UTC')
        try:
            local_tz = ZoneInfo(tz_name)
            target_dt_local = target_dt.replace(tzinfo=local_tz)
            target_dt_utc = target_dt_local.astimezone(timezone.utc)
            target_dt = target_dt_utc.replace(tzinfo=None)
        except Exception:
            pass
            
    except Exception:
        return [], {}

    chain = []
    
    # 1. Full Backup
    full_backup = None
    if backup_id:
        ref_backup = Backup.query.get(backup_id)
        if ref_backup and ref_backup.mode == 'full':
            if ref_backup.created_at <= target_dt:
                full_backup = ref_backup
    
    if not full_backup:
        full_backup = Backup.query.filter(
            Backup.server_id == server_id,
            Backup.database_name == db_name,
            Backup.mode == 'full',
            Backup.status == 'Success',
            Backup.created_at <= target_dt
        ).order_by(Backup.created_at.desc()).first()

    if not full_backup:
        return [], {}

    chain.append(full_backup)
    last_base_time = full_backup.created_at
    
    # Lógica LSN (Se disponível)
    if full_backup.last_lsn:
        current_lsn = int(full_backup.last_lsn)
        gap_detected = False
        
        # Diff
        diffs = Backup.query.filter(
            Backup.server_id == server_id,
            Backup.database_name == db_name,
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
            chain.append(selected_diff)
            current_lsn = int(selected_diff.last_lsn)
            last_base_time = selected_diff.created_at

        # Logs
        logs = Backup.query.filter(
            Backup.server_id == server_id,
            Backup.database_name == db_name,
            Backup.mode == 'log',
            Backup.status == 'Success',
            Backup.created_at > full_backup.created_at
        ).all()
        logs.sort(key=lambda x: int(x.first_lsn) if x.first_lsn else 0)
        
        for log in logs:
            if not log.first_lsn or not log.last_lsn: continue
            if int(log.first_lsn) <= current_lsn and int(log.last_lsn) > current_lsn:
                chain.append(log)
                current_lsn = int(log.last_lsn)
                last_base_time = log.created_at
                if log.created_at >= target_dt:
                    break
            elif int(log.first_lsn) > current_lsn:
                # Gap detectado
                gap_detected = True
                break
                
        return chain, {'max_recovery_time': last_base_time, 'gap_detected': gap_detected}

    # 2. Diff Backup
    diff_backup = Backup.query.filter(
        Backup.server_id == server_id,
        Backup.database_name == db_name,
        Backup.mode == 'diff',
        Backup.status == 'Success',
        Backup.created_at > last_base_time,
        Backup.created_at <= target_dt
    ).order_by(Backup.created_at.desc()).first()

    if diff_backup:
        chain.append(diff_backup)
        last_base_time = diff_backup.created_at

    # 3. Log Backups
    logs = Backup.query.filter(
        Backup.server_id == server_id,
        Backup.database_name == db_name,
        Backup.mode == 'log',
        Backup.status == 'Success',
        Backup.created_at > last_base_time
    ).order_by(Backup.created_at.asc()).all()

    for log in logs:
        chain.append(log)
        last_base_time = log.created_at
        if log.created_at >= target_dt:
            break
            
    return chain, {'max_recovery_time': last_base_time, 'gap_detected': False}

def verify_sqlserver_chain_integrity(server, db_name, chain):
    """
    Verifica no msdb do servidor de origem se existem backups de log faltando na cadeia local.
    Retorna (bool, reason).
    """
    if not chain:
        return False, "Cadeia vazia."
    
    if not pyodbc:
        return True, "Driver pyodbc não instalado. Validação remota pulada."

    # Apenas valida se tivermos logs na cadeia
    logs = [b for b in chain if b.mode == 'log']
    if not logs:
        return True, "Apenas backup Full/Diff. Validação de cadeia de log não necessária."

    min_lsn = logs[0].first_lsn
    max_lsn = logs[-1].last_lsn
    
    if not min_lsn or not max_lsn:
        return True, "Metadados de LSN incompletos na cadeia local. Validação remota pulada."

    try:
        conn_str = (
            f"DRIVER={{ODBC Driver 18 for SQL Server}};"
            f"SERVER={server.host},{server.port};"
            f"DATABASE=master;"
            f"UID={server.username};PWD={server.get_password()};"
            f"TrustServerCertificate=yes;"
            f"Connection Timeout=3;"
        )
        
        with pyodbc.connect(conn_str) as conn:
            cursor = conn.cursor()
            # Conta quantos backups de log existem no msdb dentro do range da nossa cadeia
            query = "SELECT COUNT(*) FROM msdb.dbo.backupset WHERE database_name = ? AND type = 'L' AND first_lsn >= ? AND last_lsn <= ?"
            cursor.execute(query, (db_name, min_lsn, max_lsn))
            msdb_count = cursor.fetchone()[0]
            local_count = len(logs)
            
            if msdb_count > local_count:
                return False, f"Gap detectado! O servidor possui {msdb_count} logs neste intervalo, mas o sistema tem apenas {local_count}. Cadeia quebrada por backup externo."
            
            return True, "Cadeia validada com o servidor de origem (msdb)."
    except Exception as e:
        return False, f"Erro ao conectar no servidor para validar: {e}"

def get_available_restore_windows(server_id, db_name):
    """
    Retorna as janelas de tempo disponíveis para restore (PITR) baseadas nas cadeias de LSN.
    Retorna lista de dicts: {'start': datetime, 'end': datetime, 'full_backup_id': int, 'label': str}
    """
    # Busca todos os backups de sucesso para este banco
    # Inclui 'ALL' para cobrir backups físicos globais (PostgreSQL)
    backups = Backup.query.filter(
        Backup.server_id == server_id, 
        db.or_(Backup.database_name == db_name, Backup.database_name == 'ALL'), 
        Backup.status == 'Success'
    ).order_by(Backup.created_at.asc()).all()
    
    windows = []
    # Suporte a 'physical' (PG) e 'full' (SQL Server)
    fulls = [b for b in backups if b.mode in ['full', 'physical', 'logical']]
    
    base_backup_dir = get_config_service('local_backup_path', '/app/backups')
    
    for full in fulls:
        start_time = full.created_at
        end_time = full.created_at
        
        # Lógica SQL Server (LSN)
        if full.mode == 'full':
            if full.last_lsn:
              try:
                current_lsn = int(full.last_lsn)
                
                # Encontra logs que dão continuidade a este Full
                logs = [b for b in backups if b.mode == 'log' and b.created_at > full.created_at]
                
                # Helper seguro para ordenar
                def get_lsn_safe(b):
                    try: return int(b.first_lsn)
                    except: return 0
                
                logs.sort(key=get_lsn_safe)
                
                for log in logs:
                    if not log.first_lsn or not log.last_lsn: continue
                    
                    try:
                        l_first = int(log.first_lsn)
                        l_last = int(log.last_lsn)
                        
                        # Verifica continuidade da cadeia LSN
                        if l_first <= current_lsn:
                            if l_last > current_lsn:
                                current_lsn = l_last
                                end_time = log.created_at
                        elif l_first > current_lsn:
                            # Gap detectado, fim desta janela
                            break
                    except ValueError:
                        continue
              except ValueError:
                pass
            
            # Fallback: Se a janela não expandiu (LSN falhou, nulo ou gap imediato), tenta por tempo (Legado/Robustez)
            if end_time == start_time:
                logs_time = [b for b in backups if b.mode == 'log' and b.created_at > full.created_at]
                if logs_time:
                    end_time = logs_time[-1].created_at

        # Lógica PostgreSQL (Time-based / WAL files)
        elif full.mode == 'physical':
            # Para PG, estendemos a janela se houver backups de WAL posteriores
            logs = [b for b in backups if b.mode == 'wal' and b.created_at > full.created_at]
            if logs:
                # Assume que os WALs cobrem o período até o último
                end_time = logs[-1].created_at
        elif full.mode == 'logical':
            # Backups lógicos são pontos únicos no tempo
            pass
        
        local_start = get_local_datetime(start_time)
        local_end = get_local_datetime(end_time)

        mode_label = 'Full' if full.mode == 'full' else ('Base' if full.mode == 'physical' else 'Backup')
        label = f"{mode_label} ({local_start.strftime('%d/%m %H:%M')})"
        if end_time > start_time:
            label += f" - {local_end.strftime('%d/%m %H:%M')}"
            
        # Calcula caminho relativo para o frontend
        rel_path = full.filename
        if full.destination_path:
            try:
                abs_dest = os.path.abspath(full.destination_path)
                abs_base = os.path.abspath(base_backup_dir)
                if abs_dest.startswith(abs_base):
                    rel_dir = os.path.relpath(abs_dest, abs_base)
                    if rel_dir != '.':
                        rel_path = os.path.join(rel_dir, full.filename)
            except:
                pass
            
        windows.append({
            'start': start_time,
            'end': end_time,
            'full_backup_id': full.id,
            'full_backup_filename': rel_path,
            'label': label
        })
        
    # Ordena janelas da mais recente para a mais antiga
    windows.sort(key=lambda x: x['start'], reverse=True)
    return windows

def run_restore_safety_test(app, server_id):
    """
    Simula uma falha de restore (arquivo inexistente) para validar se o banco original é preservado.
    """
    server = Server.query.get(server_id)
    if not server or getattr(server, 'db_type', 'postgres') != 'sqlserver':
        raise Exception("Teste disponível apenas para SQL Server.")
    
    if not pyodbc: raise Exception("pyodbc não instalado.")

    db_name = f"SAFETY_TEST_{int(time.time())}"
    results = []
    
    conn_str = (
        f"DRIVER={{ODBC Driver 18 for SQL Server}};"
        f"SERVER={server.host},{server.port};"
        f"DATABASE=master;"
        f"UID={server.username};PWD={server.get_password()};"
        f"TrustServerCertificate=yes;"
    )
    
    with pyodbc.connect(conn_str, autocommit=True) as conn:
        cursor = conn.cursor()
        safedb = db_name.replace(']', ']]')
        
        # 1. Criar banco de teste com dados
        cursor.execute(f"CREATE DATABASE [{safedb}]")  # nosec B608
        cursor.execute(f"USE [{safedb}]")  # nosec B608
        cursor.execute("CREATE TABLE TestData (ID INT, Info VARCHAR(100))")
        cursor.execute("INSERT INTO TestData VALUES (1, 'DADOS ORIGINAIS IMPORTANTES')")
        results.append(f"Banco original '{db_name}' criado com dados.")
        
        # 2. Tentar Restore com arquivo inexistente
        fake_backup_path = "/tmp/non_existent_backup_file.bak"
        results.append(f"Simulando restore com arquivo inexistente: {fake_backup_path}")
        
        log_buffer = []
        def mock_log(msg): log_buffer.append(msg)
        
        try:
            from app.restore_strategies import SQLServerRestoreStrategy
            strategy = SQLServerRestoreStrategy()
            strategy.perform_restore(server, db_name, None, fake_backup_path, mock_log)
        except Exception as e:
            results.append(f"Restore falhou como esperado: {e}")
        
        # 3. Verificar integridade
        cursor.execute("SELECT state_desc FROM sys.databases WHERE name = ?", (db_name,))
        row = cursor.fetchone()
        if row and row[0] == 'ONLINE':
            results.append("SUCESSO: Banco de dados original preservado e ONLINE.")
        else:
            results.append(f"FALHA: Banco em estado {row[0] if row else 'DELETADO'}.")
            
        # Cleanup
        try: cursor.execute(f"DROP DATABASE [{safedb}]")  # nosec B608
        except: pass
        
    return results
