from flask import jsonify, request, render_template, redirect, url_for, flash, current_app
from flask_login import login_required, current_user
import psycopg

try:
    import pyodbc
except ImportError:
    pyodbc = None

try:
    import pymysql
except ImportError:
    pymysql = None

from app.models import db, Server, AuditLog, MaskingPolicy
from app.routes import bp


@bp.route('/test_db_connection', methods=['POST'])
@login_required
def test_db_connection():
    """Testa a conexão com o banco de dados (Postgres ou SQL Server)."""
    try:
        data = request.get_json() if request.is_json else request.form
        
        db_type = data.get('db_type', 'postgres')
        host = data.get('host')
        port = data.get('port')
        username = data.get('user')
        password = data.get('password')
        
        if not all([host, port, username, password]):
             return jsonify({'status': 'error', 'message': 'Preencha Host, Porta, Usuário e Senha.'}), 400

        if db_type == 'sqlserver':
            if not pyodbc:
                return jsonify({'status': 'error', 'message': 'Driver SQL Server (pyodbc) não instalado.'}), 500
            
            sql_port = port or 1433
            host_str = str(host or '').strip()
            server_spec = host_str if (',' in host_str or '\\' in host_str) else f"{host_str},{sql_port}"
            conn_str = (
                f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                f"SERVER={server_spec};"
                f"DATABASE=master;"
                f"UID={username};PWD={password};"
                f"Encrypt=Optional;"
                f"TrustServerCertificate=yes;"
                f"Connection Timeout=15;"
            )
            
            with pyodbc.connect(conn_str) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT @@VERSION")
                version = cursor.fetchone()[0]
                return jsonify({'status': 'success', 'message': f'Conexão SQL Server OK! Versão: {version[:50]}...'})

        elif db_type in ['mysql', 'mariadb']:
            if not pymysql:
                return jsonify({'status': 'error', 'message': 'Driver MySQL (pymysql) não instalado.'}), 500
            
            try:
                conn = pymysql.connect(
                    host=host,
                    port=int(port),
                    user=username,
                    password=password,
                    connect_timeout=5
                )
                with conn.cursor() as cursor:
                    cursor.execute("SELECT VERSION()")
                    version = cursor.fetchone()[0]
                conn.close()
                return jsonify({'status': 'success', 'message': f'Conexão MySQL/MariaDB OK! Versão: {version}'})
            except Exception as e:
                return jsonify({'status': 'error', 'message': f'Falha na conexão MySQL: {str(e)}'}), 500

        elif db_type == 'mongodb':
            try:
                import pymongo
                client = pymongo.MongoClient(
                    host=host,
                    port=int(port or 27017),
                    username=username,
                    password=password,
                    authSource='admin',
                    serverSelectionTimeoutMS=5000
                )
                server_info = client.server_info()
                version = server_info.get('version', 'OK')
                client.close()
                return jsonify({'status': 'success', 'message': f'Conexão MongoDB OK! Versão: {version}'})
            except Exception as e:
                return jsonify({'status': 'error', 'message': f'Falha na conexão MongoDB: {str(e)}'}), 500

        else: # postgres
            conn_string = f"host='{host}' port='{port}' dbname='postgres' user='{username}' password='{password}' connect_timeout=5"
            with psycopg.connect(conn_string) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT version()")
                    version = cur.fetchone()[0]
                    return jsonify({'status': 'success', 'message': f'Conexão PostgreSQL OK! Versão: {version[:50]}...'})

    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Falha na conexão: {str(e)}'}), 500


@bp.route('/auto_detect_pgdata', methods=['POST'])
@login_required
def auto_detect_pgdata():
    """Tenta conectar ao PostgreSQL e detectar o diretório de dados (PGDATA)."""
    try:
        data = request.get_json() if request.is_json else request.form
        
        db_type = data.get('db_type', 'postgres')
        if db_type != 'postgres':
             return jsonify({'status': 'error', 'message': 'A detecção de PGDATA é suportada apenas para PostgreSQL.'}), 400
             
        host = data.get('host')
        port = data.get('port')
        username = data.get('user')
        password = data.get('password')
        server_id = data.get('server_id')
        
        if not password and server_id:
            server = Server.query.get(server_id)
            if server:
                password = server.get_password()
                
        if not all([host, port, username, password]):
             return jsonify({'status': 'error', 'message': 'Preencha Host, Porta, Usuário e Senha para conectar.'}), 400

        conn_string = f"host='{host}' port='{port}' dbname='postgres' user='{username}' password='{password}' connect_timeout=5"
        with psycopg.connect(conn_string) as conn:
            with conn.cursor() as cur:
                cur.execute("SHOW data_directory;")
                pgdata = cur.fetchone()[0]
                return jsonify({'status': 'success', 'pgdata': pgdata, 'message': 'PGDATA detectado com sucesso!'})

    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Falha ao detectar: {str(e)}'}), 500


@bp.route('/add_server', methods=['POST'])
@login_required
def add_server():
    """
    Endpoint para adicionar um novo servidor via AJAX.
    """
    try:
        form_data = request.form
        name = form_data.get('name')
        host = form_data.get('host')
        port = form_data.get('port', 5432, type=int)
        user = form_data.get('user')
        password = form_data.get('password')
        
        environment = form_data.get('environment', 'Production')
        db_type = form_data.get('db_type', 'postgres')
        # Campos SSH Opcionais
        ssh_user = form_data.get('ssh_user')
        ssh_port = form_data.get('ssh_port', 22, type=int)
        ssh_password = form_data.get('ssh_password')
        ssh_key = form_data.get('ssh_key')
        remote_path = form_data.get('remote_path')
        wal_restore_command = form_data.get('wal_restore_command')
        wal_archive_path = form_data.get('wal_archive_path')
        masking_policy_id = form_data.get('masking_policy_id')
        masking_policy_id = int(masking_policy_id) if masking_policy_id else None
        use_agent = 'use_agent' in form_data
        agent_url = form_data.get('agent_url')
        agent_token = form_data.get('agent_token')

        if not all([name, host, port, user, password]):
            return jsonify({'status': 'error', 'message': 'Todos os campos são obrigatórios.'}), 400

        new_server = Server(name=name, host=host, port=port, username=user, ssh_user=ssh_user, ssh_port=ssh_port, remote_path=remote_path, wal_restore_command=wal_restore_command, wal_archive_path=wal_archive_path, masking_policy_id=masking_policy_id, environment=environment, db_type=db_type)
        new_server.set_password(password)
        if ssh_password: new_server.set_ssh_password(ssh_password)
        if ssh_key: new_server.set_ssh_key(ssh_key)
        
        new_server.use_agent = use_agent
        new_server.agent_url = agent_url
        if agent_token: new_server.set_agent_token(agent_token)
        
        # Tenta conectar e detectar a versão do servidor no momento do cadastro
        try:
            if new_server.db_type in ['mysql', 'mariadb']:
                if pymysql:
                    conn = pymysql.connect(host=new_server.host, port=new_server.port, user=new_server.username, password=new_server.get_password(), connect_timeout=5)
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT VERSION()")
                        new_server.version = cursor.fetchone()[0]
                    conn.close()
            elif new_server.db_type == 'sqlserver':
                pass 
            elif new_server.db_type == 'mongodb':
                try:
                    import pymongo
                    client = pymongo.MongoClient(
                        host=new_server.host,
                        port=int(new_server.port or 27017),
                        username=new_server.username,
                        password=new_server.get_password(),
                        authSource='admin',
                        serverSelectionTimeoutMS=5000
                    )
                    server_info = client.server_info()
                    new_server.version = server_info.get('version', 'MongoDB')
                    client.close()
                except Exception as mongo_ver_err:
                    current_app.logger.warning(f"Não foi possível detectar a versão do MongoDB durante cadastro: {mongo_ver_err}")
            else: # postgres
                conn_string = f"host='{new_server.host}' port='{new_server.port}' dbname='postgres' user='{new_server.username}' password='{new_server.get_password()}' connect_timeout=5"
                with psycopg.connect(conn_string) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT setting FROM pg_settings WHERE name = 'server_version'")
                        full_version_string = cur.fetchone()[0]
                        new_server.version = full_version_string.split('.')[0]
                        
                        # Auto-Discovery do PGDATA (Caminho Remoto)
                        if not new_server.remote_path:
                            cur.execute("SHOW data_directory;")
                            detected_pgdata = cur.fetchone()[0]
                            if detected_pgdata:
                                new_server.remote_path = detected_pgdata
                                current_app.logger.info(f"PGDATA auto-detectado para {new_server.name}: {detected_pgdata}")
        except Exception as e:
            current_app.logger.warning(f"Não foi possível detectar a versão do servidor '{name}' durante o cadastro: {e}")

        db.session.add(new_server)
        db.session.commit()

        audit_log = AuditLog(user_id=current_user.id, action='create_server', target_type='Server', target_id=new_server.id, details={'name': new_server.name})
        db.session.add(audit_log)
        db.session.commit()

        return jsonify({
            'status': 'success',
            'message': 'Servidor adicionado com sucesso!',
            'server': new_server.to_dict()
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': f'Erro ao adicionar servidor: {e}'}), 500


@bp.route('/server/edit/<string:server_id>', methods=['GET', 'POST'])
@login_required
def edit_server(server_id):
    """
    Renderiza a página de edição de servidor e processa as atualizações.
    """
    server = Server.query.get_or_404(server_id)
    if request.method == 'POST':
        try:
            form_data = request.form
            server.name = form_data.get('name')
            server.host = form_data.get('host')
            server.port = int(form_data.get('port', 5432))
            server.username = form_data.get('user')
            server.environment = form_data.get('environment')
            server.db_type = form_data.get('db_type', 'postgres')
            server.ssh_user = form_data.get('ssh_user')
            server.ssh_port = form_data.get('ssh_port')
            server.remote_path = form_data.get('remote_path')
            
            masking_id = form_data.get('masking_policy_id')
            
            # Bloqueio de segurança: Mascaramento apenas em Dev
            if server.environment == 'Production':
                if masking_id:
                    raise Exception("Segurança: Não é permitido associar Políticas de Mascaramento a servidores de Produção.")
                server.masking_policy_id = None
            else:
                server.masking_policy_id = int(masking_id) if masking_id else None
            
            wal_cmd = form_data.get('wal_restore_command')
            if wal_cmd:
                forbidden = ['rm ', 'rmdir', 'unlink', 'mv ', 'shutdown', 'reboot', 'init 0', 'mkfs', 'dd ', '>']
                if any(bad in wal_cmd.lower() for bad in forbidden):
                    raise Exception("O comando de restore contém instruções proibidas por segurança.")
            server.wal_restore_command = wal_cmd
            
            new_password = form_data.get('password')
            if new_password:
                server.set_password(new_password)
            
            new_ssh_password = form_data.get('ssh_password')
            if new_ssh_password: server.set_ssh_password(new_ssh_password)
            
            new_ssh_key = form_data.get('ssh_key')
            if new_ssh_key: server.set_ssh_key(new_ssh_key)
            
            server.use_agent = 'use_agent' in form_data
            server.agent_url = form_data.get('agent_url')
            new_agent_token = form_data.get('agent_token')
            if new_agent_token: server.set_agent_token(new_agent_token)

            # Tenta re-detectar a versão do servidor
            try:
                if server.db_type in ['mysql', 'mariadb']:
                    if pymysql:
                        conn = pymysql.connect(host=server.host, port=server.port, user=server.username, password=server.get_password(), connect_timeout=5)
                        with conn.cursor() as cursor:
                            cursor.execute("SELECT VERSION()")
                            server.version = cursor.fetchone()[0]
                        conn.close()
                elif server.db_type == 'sqlserver':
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
                            server.version = full_version.split('\n')[0][:50]
                elif server.db_type == 'mongodb':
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
                        server_info = client.server_info()
                        server.version = server_info.get('version', 'MongoDB')
                        client.close()
                    except Exception as mongo_ver_err:
                        current_app.logger.warning(f"Não foi possível re-detectar a versão do MongoDB durante a edição: {mongo_ver_err}")
                else: # postgres
                    conn_string = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}' connect_timeout=5"
                    with psycopg.connect(conn_string) as conn:
                        with conn.cursor() as cur:
                            cur.execute("SELECT setting FROM pg_settings WHERE name = 'server_version'")
                            full_version_string = cur.fetchone()[0]
                            server.version = full_version_string.split('.')[0]
            except Exception as e:
                current_app.logger.warning(f"Não foi possível re-detectar a versão do servidor '{server.name}' durante a edição: {e}")

            audit_log = AuditLog(user_id=current_user.id, action='edit_server', target_type='Server', target_id=server.id, details={'name': server.name})
            db.session.add(audit_log)
            db.session.commit()
            
            flash('Servidor atualizado com sucesso!', 'success')
            return redirect(url_for('main.index'))
        except Exception as e:
            db.session.rollback()
            error_message = f"Erro ao atualizar o servidor: {e}"
            current_app.logger.error(error_message)
            flash(error_message, 'error')
    
    masking_policies = MaskingPolicy.query.order_by(MaskingPolicy.name).all()
    return render_template('edit_server.html', server=server, masking_policies=masking_policies)
