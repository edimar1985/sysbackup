import os
import time
import shutil
from uuid import uuid4
from datetime import datetime as dt, timedelta
try:
    import pyodbc
except ImportError:
    pyodbc = None

try:
    import pymysql
except ImportError:
    pymysql = None

from app.models import db, Backup, BackupExplorer, Restore
from .ephemeral import stop_ephemeral_container

def run_explorer_mount_task(app, backup_id, target_time=None):
    """Inicia uma sessão de Explorer para um backup."""
    backup = Backup.query.get(backup_id)
    if not backup: return None
    
    # Limpa explorers antigos/falhos deste mesmo backup para economizar espaço
    old_explorers = BackupExplorer.query.filter_by(backup_id=backup_id).all()
    for old in old_explorers:
        stop_explorer_session(old.id)

    task_id = str(uuid4())
    # Nome temporário único: explorer_<timestamp>_<dbname>
    temp_db_name = f"explorer_{int(time.time())}_{backup.database_name}"[:63] # Trunca para limite do PG
    
    # Define expiração para 4 horas
    expires_at = dt.utcnow() + timedelta(hours=4)
    
    explorer = BackupExplorer(
        task_id=task_id,
        backup_id=backup.id,
        temp_db_name=temp_db_name,
        expires_at=expires_at,
        status='Pending'
    )
    db.session.add(explorer)
    db.session.commit()
    
    from app.tasks import mount_backup_explorer
    mount_backup_explorer.apply_async(
        args=[task_id, app.instance_path, app.root_path],
        kwargs=dict(target_time=target_time),
        task_id=task_id,
        queue='queue_physical'
    )
    return explorer

def stop_explorer_session(explorer_id):
    """Encerra a sessão e dropa o banco temporário."""
    explorer = BackupExplorer.query.get(explorer_id)
    if not explorer: return
    
    if not explorer.backup or not explorer.backup.server:
        print(f"Aviso: Backup ou Servidor não encontrado para Explorer {explorer_id}. Finalizando registro órfão.")
        explorer.status = 'Terminated'
        db.session.commit()
        return True

    # Se usou container efêmero, apenas destrua o container
    if explorer.container_id:
        try:
            stop_ephemeral_container(explorer.container_id)
        except Exception as e:
            print(f"Erro ao parar container efêmero: {e}")
        explorer.status = 'Terminated'
        db.session.commit()
        return True

    server = explorer.backup.server
    db_type = getattr(server, 'db_type', 'postgres')
    
    try:
        if db_type == 'postgres':
            conn_string = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}'"
            with psycopg.connect(conn_string, connect_timeout=5) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    # Força desconexão e drop
                    cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", (explorer.temp_db_name,))
                    cur.execute(psycopg.sql.SQL("DROP DATABASE IF EXISTS {}").format(psycopg.sql.Identifier(explorer.temp_db_name)))
        
        elif db_type == 'sqlserver' and pyodbc:
            conn_str = (
                f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                f"SERVER={server.host},{server.port};"
                f"DATABASE=master;"
                f"UID={server.username};PWD={server.get_password()};"
                f"TrustServerCertificate=yes;"
            )
            with pyodbc.connect(conn_str, autocommit=True) as conn:
                cursor = conn.cursor()
                # Verifica se o banco existe antes de tentar alterar/dropar para evitar erro 5011
                cursor.execute("SELECT database_id FROM sys.databases WHERE name = ?", (explorer.temp_db_name,))
                if cursor.fetchone():
                    safedb = explorer.temp_db_name.replace(']', ']]')
                    try:
                        cursor.execute(f"ALTER DATABASE [{safedb}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE")  # nosec B608
                    except Exception as e:
                        print(f"Aviso: Falha ao colocar banco em SINGLE_USER (pode já estar off ou inacessível): {e}")
                    cursor.execute(f"DROP DATABASE [{safedb}]")  # nosec B608
        
        elif db_type in ['mysql', 'mariadb'] and pymysql:
            try:
                conn = pymysql.connect(host=server.host, port=server.port, user=server.username, password=server.get_password(), connect_timeout=5)
                with conn.cursor() as cur:
                    safe_db = explorer.temp_db_name.replace('`', '``')
                    cur.execute(f"DROP DATABASE IF EXISTS `{safe_db}`")  # nosec B608
                conn.close()
            except Exception as e:
                print(f"Aviso: Falha ao dropar banco temporário MySQL: {e}")

        explorer.status = 'Terminated'
        db.session.commit()
        return True
    except Exception as e:
        print(f"Erro ao finalizar explorer {explorer.id}: {e}")
        # Força a finalização na interface mesmo se houver erro no banco (ex: banco já removido ou servidor offline)
        try:
            explorer.status = 'Terminated'
            db.session.commit()
            return True
        except:
            return False

def run_explorer_restore_table_task(app, explorer_id, schema, table, target_server_id, target_db_name, target_table_name=None):
    """Inicia a tarefa de restore de tabela a partir do explorer."""
    task_id = str(uuid4())
    
    # Cria um registro de Restore para rastreamento
    # Nota: Usamos source_filename para indicar que veio do Explorer
    restore_entry = Restore(
        task_id=task_id,
        server_id=target_server_id,
        source_filename=f"EXPLORER:{schema}.{table}" + (f" -> {target_table_name}" if target_table_name and target_table_name != table else ""),
        new_db_name=target_db_name,
        db_owner="N/A", # Owner será mantido ou definido pelo usuário do restore
        status='Pending'
    )
    db.session.add(restore_entry)
    db.session.commit()
    
    from app.tasks import perform_table_restore
    perform_table_restore.apply_async(
        args=[task_id, explorer_id, schema, table, target_server_id, target_db_name, app.root_path, target_table_name],
        task_id=task_id,
        queue='queue_physical'
    )

def run_explorer_restore_rows_task(app, explorer_id, schema, table, target_server_id, target_db_name, condition, merge_option='skip'):
    """Inicia a tarefa de restore de linhas específicas (WHERE condition)."""
    task_id = str(uuid4())
    
    restore_entry = Restore(
        task_id=task_id,
        server_id=target_server_id,
        source_filename=f"EXPLORER ROWS: {schema}.{table} WHERE {condition}",
        new_db_name=target_db_name,
        db_owner="N/A",
        status='Pending'
    )
    db.session.add(restore_entry)
    db.session.commit()
    
    from app.tasks import perform_rows_restore
    perform_rows_restore.apply_async(
        args=[task_id, explorer_id, schema, table, target_server_id, target_db_name, condition, merge_option, app.root_path],
        task_id=task_id,
        queue='queue_physical'
    )
    return restore_entry
