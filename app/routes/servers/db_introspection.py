from flask import jsonify, current_app
from flask_login import login_required
import psycopg

try:
    import requests
except ImportError:
    requests = None

try:
    import pyodbc
except ImportError:
    pyodbc = None

try:
    import pymysql
except ImportError:
    pymysql = None

try:
    import pymongo
except ImportError:
    pymongo = None

from app.models import db, Server
from app.routes import bp


def _build_sqlserver_conn_str(server, db_name="master", timeout=15):
    """Monta string de conexão ODBC robusta para SQL Server."""
    port = server.port or 1433
    host_str = str(server.host or '').strip()
    if ',' in host_str or '\\' in host_str:
        server_spec = host_str
    else:
        server_spec = f"{host_str},{port}"

    return (
        f"DRIVER={{ODBC Driver 18 for SQL Server}};"
        f"SERVER={server_spec};"
        f"DATABASE={db_name};"
        f"UID={server.username};PWD={server.get_password()};"
        f"Encrypt=Optional;"
        f"TrustServerCertificate=yes;"
        f"Connection Timeout={timeout};"
    )


def _connect_postgres(server, db_name='postgres', timeout=10):
    """Cria conexão direta resiliente com PostgreSQL."""
    port = int(server.port or 5432)
    return psycopg.connect(
        host=server.host,
        port=port,
        dbname=db_name,
        user=server.username,
        password=server.get_password(),
        connect_timeout=timeout
    )


@bp.route('/api/databases/<string:server_id>')
@login_required
def get_databases(server_id):
    """
    Endpoint para buscar dinamicamente os bancos de dados de um servidor.
    """
    server = Server.query.get(server_id)
    if not server:
        return jsonify({'error': 'Servidor não encontrado.'}), 404

    # Suporte para MongoDB
    if server.db_type == 'mongodb':
        if not pymongo:
            return jsonify({'error': 'Driver MongoDB (pymongo) não instalado.'}), 500
        try:
            client = pymongo.MongoClient(
                host=server.host,
                port=int(server.port or 27017),
                username=server.username,
                password=server.get_password(),
                authSource='admin',
                serverSelectionTimeoutMS=5000
            )
            databases = [d for d in client.list_database_names() if d not in ('admin', 'config', 'local')]
            if not server.version:
                try:
                    server.version = client.server_info().get('version', 'MongoDB')
                    db.session.commit()
                except Exception:
                    pass
            client.close()
            return jsonify(databases)
        except Exception as e:
            current_app.logger.error(f"Falha ao conectar ao servidor MongoDB {server.name} ({server.host}): {e}")
            return jsonify({'error': f'Falha ao conectar ao MongoDB: {str(e)}'}), 500

    # Suporte para SQL Server
    if server.db_type == 'sqlserver':
        if not pyodbc:
            return jsonify({'error': 'Driver SQL Server (pyodbc) não instalado no container.'}), 500
        try:
            conn_str = _build_sqlserver_conn_str(server, db_name='master', timeout=15)
            with pyodbc.connect(conn_str) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sys.databases WHERE name NOT IN ('master', 'tempdb', 'model', 'msdb')")
                databases = [row[0] for row in cursor.fetchall()]
                return jsonify(databases)
        except pyodbc.Error as e:
            current_app.logger.error(f"Erro ao listar bancos SQL Server ({server.name} - {server.host}): {e}")
            return jsonify({'error': f'Erro ao conectar ao SQL Server: {str(e)}'}), 500

    # Suporte para MySQL
    if server.db_type in ['mysql', 'mariadb']:
        if not pymysql:
            return jsonify({'error': 'Driver MySQL (pymysql) não instalado.'}), 500
        try:
            conn = pymysql.connect(host=server.host, port=server.port, user=server.username, password=server.get_password(), connect_timeout=5)
            with conn.cursor() as cursor:
                cursor.execute("SHOW DATABASES")
                # Ignora schemas virtuais/diagnóstico do MySQL/MariaDB que não podem ser restaurados
                # e causam falha no mysqldump (erro 3167 em GLOBAL_STATUS / permissão em sys.host_summary).
                virtual_mysql_schemas = {'information_schema', 'performance_schema', 'sys'}
                databases = [row[0] for row in cursor.fetchall() if row[0] and row[0].lower() not in virtual_mysql_schemas]
                
                if not server.version:
                    cursor.execute("SELECT VERSION()")
                    server.version = cursor.fetchone()[0]
                    db.session.commit()
            conn.close()
            return jsonify(databases)
        except Exception as e:
            return jsonify({'error': f'Erro ao conectar ao MySQL: {str(e)}'}), 500

    # Tenta via Agente Remoto primeiro (se configurado)
    if server.use_agent and server.agent_url and requests:
        try:
            token = server.get_agent_token()
            headers = {'X-Agent-Token': token} if token else {}
            payload = {
                'host': 'localhost', 
                'port': server.port,
                'username': server.username,
                'password': server.get_password()
            }
            base_url = server.agent_url.rstrip('/')
            response = requests.post(f"{base_url}/databases", json=payload, headers=headers, timeout=5)
            
            if response.status_code == 200:
                return jsonify(response.json())
            else:
                current_app.logger.warning(f"Falha ao listar bancos via agente ({response.status_code}): {response.text}")
        except Exception as e:
            current_app.logger.error(f"Erro de conexão com agente para listar bancos: {e}")

    try:
        # Conecta-se ao banco 'postgres' padrão para listar os outros bancos
        with _connect_postgres(server, db_name='postgres', timeout=10) as conn:
            with conn.cursor() as cur:
                # Query para listar bancos de dados, excluindo os templates
                cur.execute("SELECT datname, (SELECT setting FROM pg_settings WHERE name = 'server_version') FROM pg_database WHERE datistemplate = false AND datallowconn = true ORDER BY datname;")
                databases = [row[0] for row in cur.fetchall()]
                
                # Atualiza a versão do servidor no banco de dados se ainda não estiver definida
                if not server.version and databases:
                    cur.execute("SELECT setting FROM pg_settings WHERE name = 'server_version'")
                    full_version_string = cur.fetchone()[0]
                    # Salva apenas a versão principal (ex: "16" de "16.10")
                    server.version = full_version_string.split('.')[0]
                    db.session.commit()

                return jsonify(databases)
    except Exception as e:
        current_app.logger.error(f"Falha ao conectar ao servidor {server.name} ({server.host}): {e}")
        return jsonify({'error': f'Falha ao conectar ao servidor: {e}'}), 500


@bp.route('/api/schemas/<string:server_id>/<string:db_name>')
@login_required
def get_schemas(server_id, db_name):
    server = Server.query.get_or_404(server_id)
    db_type = getattr(server, 'db_type', 'postgres')
    schemas = []
    try:
        if db_type == 'sqlserver':
            if not pyodbc: return jsonify({'error': 'Driver SQL Server ausente.'}), 500
            try:
                conn_str = _build_sqlserver_conn_str(server, db_name=db_name, timeout=15)
                with pyodbc.connect(conn_str) as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT s.name FROM sys.schemas s INNER JOIN sys.objects o ON s.schema_id = o.schema_id GROUP BY s.name")
                    schemas = [row[0] for row in cursor.fetchall()]
            except pyodbc.Error as odbc_err:
                err_str = str(odbc_err)
                # Erro 4060: Cannot open database requested by login (banco em restore, offline, inexistente ou sem permissão direta)
                if '4060' in err_str or 'Cannot open database' in err_str or '42000' in err_str:
                    current_app.logger.warning(
                        f"Aviso: Banco {db_name} inacessível diretamente para listar schemas no servidor {server.name} ({err_str}). Retornando lista vazia."
                    )
                    return jsonify([])
                raise odbc_err
        elif db_type in ['mysql', 'mariadb', 'mongodb']:
            schemas = [db_name]
        else:
            with _connect_postgres(server, db_name=db_name, timeout=10) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg_%%' AND nspname NOT IN ('information_schema') ORDER BY nspname")
                    schemas = [row[0] for row in cur.fetchall()]
                    if not schemas:
                        cur.execute("SELECT schema_name FROM information_schema.schemata WHERE schema_name NOT LIKE 'pg_%%' AND schema_name != 'information_schema'")
                        schemas = [row[0] for row in cur.fetchall()]
        return jsonify(schemas)
    except Exception as e:
        current_app.logger.error(f"Erro ao listar schemas no servidor {server.name} ({server.host}) banco {db_name}: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/tables/<string:server_id>/<string:db_name>/<string:schema_name>')
@login_required
def get_tables(server_id, db_name, schema_name):
    server = Server.query.get_or_404(server_id)
    db_type = getattr(server, 'db_type', 'postgres')
    tables = []
    try:
        if db_type == 'sqlserver':
            if not pyodbc: return jsonify({'error': 'Driver SQL Server ausente.'}), 500
            try:
                conn_str = _build_sqlserver_conn_str(server, db_name=db_name, timeout=15)
                with pyodbc.connect(conn_str) as conn:
                    cursor = conn.cursor()
                    if schema_name.lower() in ('all', 'todos', '*'):
                        cursor.execute("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME")
                    else:
                        cursor.execute("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE = 'BASE TABLE' AND TABLE_SCHEMA = ? ORDER BY TABLE_NAME", (schema_name,))
                    tables = [row[0] for row in cursor.fetchall()]
            except pyodbc.Error as odbc_err:
                err_str = str(odbc_err)
                if '4060' in err_str or 'Cannot open database' in err_str or '42000' in err_str:
                    current_app.logger.warning(
                        f"Aviso: Banco {db_name} inacessível diretamente para listar tabelas no servidor {server.name} ({err_str}). Retornando lista vazia."
                    )
                    return jsonify([])
                raise odbc_err
        elif db_type in ['mysql', 'mariadb']:
            if not pymysql: return jsonify({'error': 'Driver MySQL ausente.'}), 500
            conn = pymysql.connect(host=server.host, port=server.port, user=server.username, password=server.get_password(), database=db_name, connect_timeout=5)
            with conn.cursor() as cursor:
                cursor.execute("SELECT TABLE_NAME FROM information_schema.tables WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY TABLE_NAME", (db_name,))
                tables = [row[0] for row in cursor.fetchall()]
            conn.close()
        elif db_type == 'mongodb':
            if not pymongo: return jsonify({'error': 'Driver MongoDB ausente.'}), 500
            client = pymongo.MongoClient(
                host=server.host,
                port=int(server.port or 27017),
                username=server.username,
                password=server.get_password(),
                authSource='admin',
                serverSelectionTimeoutMS=5000
            )
            tables = sorted(client[db_name].list_collection_names())
            client.close()
        else:
            with _connect_postgres(server, db_name=db_name, timeout=10) as conn:
                with conn.cursor() as cur:
                    if schema_name.lower() in ('all', 'todos', '*'):
                        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname NOT LIKE 'pg_%%' AND schemaname != 'information_schema' ORDER BY tablename")
                        tables = [row[0] for row in cur.fetchall()]
                        if not tables:
                            cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema NOT LIKE 'pg_%%' AND table_schema != 'information_schema' AND table_type = 'BASE TABLE' ORDER BY table_name")
                            tables = [row[0] for row in cur.fetchall()]
                    else:
                        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = %s ORDER BY tablename", (schema_name,))
                        tables = [row[0] for row in cur.fetchall()]
                        if not tables:
                            cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY table_name", (schema_name,))
                            tables = [row[0] for row in cur.fetchall()]
        return jsonify(tables)
    except Exception as e:
        current_app.logger.error(f"Erro ao listar tabelas no servidor {server.name} ({server.host}) db {db_name} schema {schema_name}: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/views/<string:server_id>/<string:db_name>/<string:schema_name>')
@login_required
def get_views(server_id, db_name, schema_name):
    server = Server.query.get_or_404(server_id)
    db_type = getattr(server, 'db_type', 'postgres')
    views = []
    try:
        if db_type == 'sqlserver':
            if not pyodbc: return jsonify({'error': 'Driver SQL Server ausente.'}), 500
            try:
                conn_str = _build_sqlserver_conn_str(server, db_name=db_name, timeout=15)
                with pyodbc.connect(conn_str) as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.VIEWS WHERE TABLE_SCHEMA = ?", (schema_name,))
                    views = [row[0] for row in cursor.fetchall()]
            except pyodbc.Error as odbc_err:
                err_str = str(odbc_err)
                if '4060' in err_str or 'Cannot open database' in err_str or '42000' in err_str:
                    current_app.logger.warning(f"Aviso: Banco {db_name} inacessível para listar views ({err_str}). Retornando lista vazia.")
                    return jsonify([])
                raise odbc_err
        elif db_type in ['mysql', 'mariadb']:
            if not pymysql: return jsonify({'error': 'Driver MySQL ausente.'}), 500
            conn = pymysql.connect(host=server.host, port=server.port, user=server.username, password=server.get_password(), database=db_name, connect_timeout=5)
            with conn.cursor() as cursor:
                cursor.execute("SELECT TABLE_NAME FROM information_schema.views WHERE table_schema = %s", (db_name,))
                views = [row[0] for row in cursor.fetchall()]
            conn.close()
        elif db_type == 'mongodb':
            views = []
        else:
            with _connect_postgres(server, db_name=db_name, timeout=10) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT viewname FROM pg_views WHERE schemaname = %s ORDER BY viewname", (schema_name,))
                    views = [row[0] for row in cur.fetchall()]
        return jsonify(views)
    except Exception as e:
        current_app.logger.error(f"Erro ao listar views no servidor {server.name} ({server.host}) db {db_name} schema {schema_name}: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/columns/<string:server_id>/<string:db_name>/<string:schema_name>/<string:table_name>')
@login_required
def get_columns(server_id, db_name, schema_name, table_name):
    server = Server.query.get_or_404(server_id)
    db_type = getattr(server, 'db_type', 'postgres')
    columns = []
    try:
        if db_type == 'sqlserver':
            if not pyodbc: return jsonify({'error': 'Driver SQL Server ausente.'}), 500
            try:
                conn_str = _build_sqlserver_conn_str(server, db_name=db_name, timeout=15)
                with pyodbc.connect(conn_str) as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? ORDER BY ORDINAL_POSITION", (schema_name, table_name))
                    columns = [{'name': row[0], 'type': row[1]} for row in cursor.fetchall()]
            except pyodbc.Error as odbc_err:
                err_str = str(odbc_err)
                if '4060' in err_str or 'Cannot open database' in err_str or '42000' in err_str:
                    current_app.logger.warning(f"Aviso: Banco {db_name} inacessível para listar colunas ({err_str}). Retornando lista vazia.")
                    return jsonify([])
                raise odbc_err
        elif db_type in ['mysql', 'mariadb']:
            if not pymysql: return jsonify({'error': 'Driver MySQL ausente.'}), 500
            conn = pymysql.connect(host=server.host, port=server.port, user=server.username, password=server.get_password(), database=db_name, connect_timeout=5)
            with conn.cursor() as cursor:
                cursor.execute("SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.columns WHERE table_schema = %s AND table_name = %s ORDER BY ORDINAL_POSITION", (db_name, table_name))
                columns = [{'name': row[0], 'type': row[1]} for row in cursor.fetchall()]
            conn.close()
        elif db_type == 'mongodb':
            if not pymongo: return jsonify({'error': 'Driver MongoDB ausente.'}), 500
            client = pymongo.MongoClient(
                host=server.host,
                port=int(server.port or 27017),
                username=server.username,
                password=server.get_password(),
                authSource='admin',
                serverSelectionTimeoutMS=5000
            )
            doc = client[db_name][table_name].find_one()
            if doc:
                columns = [{'name': k, 'type': type(v).__name__} for k, v in doc.items()]
            else:
                columns = []
            client.close()
        else:
            with _connect_postgres(server, db_name=db_name, timeout=10) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position", (schema_name, table_name))
                    columns = [{'name': row[0], 'type': row[1]} for row in cur.fetchall()]
        return jsonify(columns)
    except Exception as e:
        current_app.logger.error(f"Erro ao listar colunas no servidor {server.name} ({server.host}) db {db_name} schema {schema_name} tabela {table_name}: {e}")
        return jsonify({'error': str(e)}), 500
