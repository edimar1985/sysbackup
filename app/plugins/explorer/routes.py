from flask import jsonify, request, current_app
from flask_login import login_required
from . import explorer_bp
from app.models import db, Backup, BackupExplorer, Server
from app.services import run_explorer_mount_task, stop_explorer_session, run_explorer_restore_table_task

try:
    import psycopg
except ImportError:
    psycopg = None

try:
    import pyodbc
except ImportError:
    pyodbc = None

@explorer_bp.route('/api/start', methods=['POST'])
@login_required
def start_explorer():
    data = request.get_json() or {}
    backup_id = data.get('backup_id')
    
    if not backup_id:
        return jsonify({'status': 'error', 'message': 'backup_id é obrigatório.'}), 400
        
    try:
        explorer = run_explorer_mount_task(current_app._get_current_object(), int(backup_id))
        if not explorer:
            return jsonify({'status': 'error', 'message': 'Falha ao iniciar sessão. Backup não encontrado.'}), 404
            
        exp_dict = explorer.to_dict()
        exp_dict['created_at'] = explorer.created_at.strftime('%Y-%m-%d %H:%M:%S')
        exp_dict['expires_at'] = explorer.expires_at.strftime('%Y-%m-%d %H:%M:%S') if explorer.expires_at else None
        
        return jsonify({
            'status': 'success',
            'message': 'Sessão de exploração iniciada com sucesso!',
            'explorer_details': exp_dict
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@explorer_bp.route('/api/stop/<int:explorer_id>', methods=['POST'])
@login_required
def stop_explorer(explorer_id):
    try:
        success = stop_explorer_session(explorer_id)
        if success:
            return jsonify({'status': 'success', 'message': 'Sessão encerrada com sucesso.'})
        return jsonify({'status': 'error', 'message': 'Falha ao encerrar a sessão.'}), 400
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@explorer_bp.route('/api/status/<int:explorer_id>', methods=['GET'])
@login_required
def explorer_status(explorer_id):
    explorer = BackupExplorer.query.get_or_404(explorer_id)
    expires_at = explorer.expires_at.strftime('%Y-%m-%d %H:%M:%S') if explorer.expires_at else ''
    return jsonify({
        'status': explorer.status,
        'expires_at': expires_at
    })

@explorer_bp.route('/api/tables/<int:explorer_id>', methods=['GET'])
@login_required
def explorer_tables(explorer_id):
    explorer = BackupExplorer.query.get_or_404(explorer_id)
    if explorer.status != 'Ready':
        return jsonify({'status': 'error', 'message': 'Sessão não está pronta para exploração.'})
        
    server = explorer.backup.server
    tables = []
    
    try:
        db_type = getattr(server, 'db_type', 'postgres')
        if db_type == 'postgres' and psycopg:
            conn_string = f"host='{server.host}' port='{server.port}' dbname='{explorer.temp_db_name}' user='{server.username}' password='{server.get_password()}'"
            with psycopg.connect(conn_string, connect_timeout=5) as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT schemaname, relname, n_live_tup 
                        FROM pg_stat_user_tables 
                        ORDER BY schemaname, relname;
                    """)
                    for row in cur.fetchall():
                        tables.append({'schema': row[0], 'table': row[1], 'rows': row[2]})
        elif db_type == 'sqlserver' and pyodbc:
            conn_str = f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER={server.host},{server.port};DATABASE={explorer.temp_db_name};UID={server.username};PWD={server.get_password()};TrustServerCertificate=yes;"
            with pyodbc.connect(conn_str) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT s.name, t.name, p.rows
                    FROM sys.tables t
                    JOIN sys.schemas s ON t.schema_id = s.schema_id
                    JOIN sys.partitions p ON t.object_id = p.object_id
                    WHERE p.index_id IN (0,1)
                """)
                for row in cursor.fetchall():
                    tables.append({'schema': row[0], 'table': row[1], 'rows': row[2]})
        return jsonify({'status': 'success', 'tables': tables})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)})

@explorer_bp.route('/api/preview/<int:explorer_id>', methods=['POST'])
@login_required
def explorer_preview(explorer_id):
    explorer = BackupExplorer.query.get_or_404(explorer_id)
    data = request.get_json() or {}
    schema = data.get('schema')
    table = data.get('table')
    
    if not schema or not table:
        return jsonify({'status': 'error', 'message': 'Schema e Table são obrigatórios.'})
        
    server = explorer.backup.server
    columns = []
    rows = []
    
    try:
        db_type = getattr(server, 'db_type', 'postgres')
        if db_type == 'postgres' and psycopg:
            conn_string = f"host='{server.host}' port='{server.port}' dbname='{explorer.temp_db_name}' user='{server.username}' password='{server.get_password()}'"
            with psycopg.connect(conn_string, connect_timeout=5) as conn:
                with conn.cursor() as cur:
                    # Proteção contra SQL Injection para Identificadores
                    query = psycopg.sql.SQL("SELECT * FROM {schema}.{table} LIMIT 10").format(
                        schema=psycopg.sql.Identifier(schema),
                        table=psycopg.sql.Identifier(table)
                    )
                    cur.execute(query)
                    columns = [desc.name for desc in cur.description]
                    for row in cur.fetchall():
                        rows.append([str(c) if c is not None else None for c in row])
        elif db_type == 'sqlserver' and pyodbc:
            conn_str = f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER={server.host},{server.port};DATABASE={explorer.temp_db_name};UID={server.username};PWD={server.get_password()};TrustServerCertificate=yes;"
            with pyodbc.connect(conn_str) as conn:
                cursor = conn.cursor()
                safe_schema = schema.replace(']', ']]')
                safe_table = table.replace(']', ']]')
                cursor.execute(f"SELECT TOP 10 * FROM [{safe_schema}].[{safe_table}]")
                columns = [column[0] for column in cursor.description]
                for row in cursor.fetchall():
                    rows.append([str(c) if c is not None else None for c in row])
        return jsonify({'status': 'success', 'columns': columns, 'rows': rows})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)})

@explorer_bp.route('/api/restore_table', methods=['POST'])
@login_required
def explorer_restore_table():
    data = request.get_json() or {}
    explorer_id = data.get('explorer_id')
    schema = data.get('schema')
    table = data.get('table')
    target_server_id = data.get('target_server_id')
    target_db_name = data.get('target_db_name')
    target_table_name = data.get('target_table_name')
    
    if not all([explorer_id, schema, table, target_server_id, target_db_name]):
        return jsonify({'status': 'error', 'message': 'Dados incompletos para iniciar o restore.'}), 400
        
    try:
        run_explorer_restore_table_task(
            current_app._get_current_object(),
            int(explorer_id), schema, table, target_server_id, target_db_name, target_table_name
        )
        return jsonify({'status': 'success', 'message': 'Tarefa de restore de tabela iniciada com sucesso!'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
