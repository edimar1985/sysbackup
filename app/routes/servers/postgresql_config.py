import os
import re
import shlex
import time
from flask import jsonify, request
from flask_login import login_required, current_user
import psycopg

try:
    import paramiko
except ImportError:
    paramiko = None

from app.models import db, Server, Schedule, AuditLog, Permission
from app.routes import bp

ALLOWED_PG_CONF_PARAMS = [
    'archive_mode', 'archive_command', 'wal_level', 'max_wal_senders', 
    'wal_keep_size', 'archive_timeout', 'restore_command', 
    'recovery_target_timeline', 'wal_log_hints', 'wal_sender_timeout',
    'log_directory', 'logging_collector', 'log_filename'
]


@bp.route('/test_ssh_connection/<string:server_id>', methods=['POST'])
@login_required
def test_ssh_connection(server_id):
    if not paramiko:
        return jsonify({'status': 'error', 'message': 'Biblioteca paramiko não instalada no servidor.'}), 500

    server = Server.query.get_or_404(server_id)
    
    host = request.form.get('host') or server.host
    ssh_port = request.form.get('ssh_port', type=int) or server.ssh_port or 22
    ssh_user = request.form.get('ssh_user') or server.ssh_user
    remote_path = request.form.get('remote_path') or server.remote_path
    
    ssh_password = request.form.get('ssh_password')
    ssh_key_content = request.form.get('ssh_key')
    
    if not ssh_password and not ssh_key_content:
        ssh_password = server.get_ssh_password()
        ssh_key_content = server.get_ssh_key()

    if not ssh_user:
         return jsonify({'status': 'error', 'message': 'Usuário SSH não configurado.'}), 400

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    
    try:
        pkey = None
        if ssh_key_content:
            from io import StringIO
            for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                try:
                    pkey = key_class.from_private_key(StringIO(ssh_key_content))
                    break
                except:
                    continue
        
        client.connect(host, port=ssh_port, username=ssh_user, password=ssh_password, pkey=pkey, timeout=10)
        
        stdin, stdout, stderr = client.exec_command('echo "SSH Connection OK"')
        output = stdout.read().decode().strip()
        client.close()
        
        if output == "SSH Connection OK":
            target_path = remote_path or '/var/lib/postgresql/data'
            safe_target_path = shlex.quote(target_path)
            
            client.connect(host, port=ssh_port, username=ssh_user, password=ssh_password, pkey=pkey, timeout=10)
            stdin_df, stdout_df, stderr_df = client.exec_command(f'df -h {safe_target_path}')
            df_output = stdout_df.read().decode().strip()
            client.close()

            disk_info = ""
            if df_output and "Filesystem" in df_output:
                lines = df_output.split('\n')
                if len(lines) >= 2:
                    parts = lines[1].split()
                    if len(parts) >= 6:
                        disk_info = f"<br><span class='text-xs text-gray-300'>Disco ({target_path}): <strong>{parts[3]} livres</strong> de {parts[1]} ({parts[4]} usado).</span>"

            return jsonify({'status': 'success', 'message': f'Conexão SSH com {host}:{ssh_port} bem-sucedida!{disk_info}'})
        else:
             return jsonify({'status': 'error', 'message': 'Conexão estabelecida, mas falha ao executar comando de teste.'}), 500

    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Falha na conexão SSH: {str(e)}'}), 500


@bp.route('/server/get_postgres_conf/<string:server_id>')
@login_required
def get_postgres_conf(server_id):
    """Lê a configuração ATUAL do servidor remoto via SQL para os parâmetros permitidos."""
    server = Server.query.get_or_404(server_id)
    
    try:
        conn_string = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}' connect_timeout=10"
        config_data = {}
        config_path = None
        pending_restarts = []

        with psycopg.connect(conn_string) as conn:
            with conn.cursor() as cur:
                cur.execute("SHOW config_file")
                config_path = cur.fetchone()[0]

                use_file_settings = False
                try:
                    cur.execute("SELECT 1 FROM pg_catalog.pg_class WHERE relname = 'pg_file_settings'")
                    if cur.fetchone():
                        use_file_settings = True
                except:
                    conn.rollback()

                if use_file_settings:
                    cur.execute("SELECT name, setting, pending_restart FROM pg_settings WHERE name = ANY(%s)", (ALLOWED_PG_CONF_PARAMS,))
                    active_map = {row[0]: {'value': row[1], 'pending': row[2]} for row in cur.fetchall()}

                    cur.execute("SELECT name, setting FROM pg_file_settings WHERE name = ANY(%s) AND error IS NULL ORDER BY seqno ASC", (ALLOWED_PG_CONF_PARAMS,))
                    file_map = {row[0]: row[1] for row in cur.fetchall()}

                    for param in ALLOWED_PG_CONF_PARAMS:
                        val = file_map.get(param, active_map.get(param, {}).get('value', ''))
                        config_data[param] = val
                        if active_map.get(param, {}).get('pending'):
                            pending_restarts.append(param)
                else:
                    for param in ALLOWED_PG_CONF_PARAMS:
                        try:
                            cur.execute(psycopg.sql.SQL("SHOW {}").format(psycopg.sql.Identifier(param)))
                            config_data[param] = cur.fetchone()[0]
                        except psycopg.Error:
                            continue
        
        if not config_path:
            return jsonify({'status': 'error', 'message': 'Não foi possível determinar o caminho do postgresql.conf via SQL.'}), 400

        return jsonify({
            'status': 'success', 
            'path': config_path, 
            'config': config_data, 
            'allowed': ALLOWED_PG_CONF_PARAMS,
            'pending_restarts': pending_restarts
        })

    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao ler configuração: {str(e)}'}), 500


@bp.route('/server/save_postgres_conf/<string:server_id>', methods=['POST'])
@login_required
def save_postgres_conf(server_id):
    """Salva alterações no postgresql.conf via ALTER SYSTEM SET, faz backup do original e recarrega o serviço."""
    server = Server.query.get_or_404(server_id)
    data = request.json
    config_path = data.get('path')
    new_values = data.get('config', {})

    if not config_path:
        return jsonify({'status': 'error', 'message': 'Caminho do arquivo não fornecido.'}), 400

    def validate_archive_settings(form_timeout_seconds, tool_schedule_minutes):
        postgres_timeout_min = int(form_timeout_seconds) / 60
        warnings_list = []
        
        if postgres_timeout_min > 0 and tool_schedule_minutes > 0 and postgres_timeout_min > tool_schedule_minutes:
            warnings_list.append(
                f"Aviso: O 'archive_timeout' ({postgres_timeout_min:.0f} min) é maior que o "
                f"agendamento de WAL típico ({tool_schedule_minutes} min). Isso pode gerar atrasos no PITR."
            )
            
        if int(form_timeout_seconds) == 0:
            warnings_list.append(
                "Crítico: 'archive_timeout' está em 0. Em bancos com pouco movimento, "
                "os logs podem demorar horas para serem gerados, impedindo o PITR recente."
            )
            
        return warnings_list

    if 'wal_level' in new_values:
        val = str(new_values['wal_level']).lower().strip().strip("'").strip('"')
        if val == 'minimal':
            return jsonify({'status': 'error', 'message': "Erro de Segurança: 'wal_level = minimal' impede backups PITR e replicação. Use 'replica' ou 'logical'."}), 400

    if 'archive_timeout' in new_values:
        val_str = str(new_values['archive_timeout']).strip().strip("'").strip('"')
        
        def parse_seconds(v):
            if not v: return 0
            match = re.match(r'^(\d+)\s*([a-zA-Z]+)?$', v)
            if not match: return 0
            num, unit = match.groups()
            num = int(num)
            unit = unit.lower() if unit else 's'
            units = {'ms': 0.001, 's': 1, 'min': 60, 'h': 3600, 'd': 86400}
            return num * units.get(unit, 1)

        timeout_sec = parse_seconds(val_str)
        wal_schedule = Schedule.query.filter_by(server_id=server.id, is_active=True, mode='wal').first()
        if wal_schedule:
            tool_schedule_minutes = 15 
            validation_warnings = validate_archive_settings(timeout_sec, tool_schedule_minutes)
            if validation_warnings:
                return jsonify({'status': 'error', 'message': " ".join(validation_warnings)}), 400

    final_warnings = []

    try:
        if not paramiko:
            return jsonify({'status': 'error', 'message': 'Paramiko não instalado.'}), 500
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        
        pkey = None
        ssh_key_content = server.get_ssh_key()
        if ssh_key_content:
            from io import StringIO
            for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                try:
                    pkey = key_class.from_private_key(StringIO(ssh_key_content))
                    break
                except: continue
        
        client.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey, timeout=10)
        
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        auto_conf_path = os.path.join(os.path.dirname(config_path), 'postgresql.auto.conf')
        
        safe_config_path = shlex.quote(config_path)
        safe_auto_path = shlex.quote(auto_conf_path)
        
        cmds = [
            f"if [ -f {safe_config_path} ]; then sudo cp {safe_config_path} {safe_config_path}.{timestamp}.bak; else echo 'SKIPPED_MAIN_BACKUP'; fi",
            f"if [ -f {safe_auto_path} ]; then sudo cp {safe_auto_path} {safe_auto_path}.{timestamp}.bak; fi"
        ]
        
        stdin, stdout, stderr = client.exec_command(" && ".join(cmds))
        exit_status = stdout.channel.recv_exit_status()
        out_content = stdout.read().decode('utf-8', errors='ignore')
        
        if exit_status != 0:
             err_content = stderr.read()
             err_msg = err_content.decode('utf-8', errors='ignore') if isinstance(err_content, bytes) else str(err_content)
             client.close()
             return jsonify({'status': 'error', 'message': f'Erro ao criar backup do arquivo: {err_msg}'}), 500
        
        if 'SKIPPED_MAIN_BACKUP' in out_content:
            final_warnings.append("Aviso: O arquivo postgresql.conf não foi encontrado no caminho esperado via SSH. O backup físico do arquivo foi ignorado (comum em Docker).")
        
        client.close()

        # 2. Aplicar configurações via ALTER SYSTEM SET
        conn_string = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}' connect_timeout=5"
        
        if server.wal_archive_path:
            current_archive_cmd = new_values.get('archive_command', '').strip("'")
            if not current_archive_cmd or current_archive_cmd == 'false':
                wal_path = server.wal_archive_path.replace('\\', '/')
                new_values['archive_command'] = f"test ! -f {wal_path}/%f && cp %p {wal_path}/%f"
                final_warnings.append("Info: 'archive_command' foi gerado automaticamente com base no 'Caminho de Arquivamento WAL'.")

        with psycopg.connect(conn_string) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                for key, val in new_values.items():
                    if key in ALLOWED_PG_CONF_PARAMS:
                        val_str_check = str(val).strip().lower() if val is not None else ''

                        if val is None or val == '' or val_str_check == '(disabled)':
                            cur.execute(psycopg.sql.SQL("ALTER SYSTEM RESET {}").format(psycopg.sql.Identifier(key)))
                        else:
                            val_str = str(val)
                            if val_str.startswith("'") and val_str.endswith("'"):
                                val_str = val_str[1:-1]
                            
                            query = psycopg.sql.SQL("ALTER SYSTEM SET {} = {}").format(
                                psycopg.sql.Identifier(key),
                                psycopg.sql.Literal(val_str)
                            )
                            cur.execute(query)
                
                cur.execute("SELECT pg_reload_conf()")
                
                cur.execute("SELECT name FROM pg_settings WHERE name = ANY(%s) AND pending_restart = true", (list(new_values.keys()),))
                pending_rows = cur.fetchall()
                if pending_rows:
                    params_needing_restart = [row[0] for row in pending_rows]
                    final_warnings.append(f"Atenção: Os seguintes parâmetros foram salvos mas requerem REINÍCIO do serviço PostgreSQL para serem aplicados: {', '.join(params_needing_restart)}.")

        return jsonify({'status': 'success', 'message': 'Configuração aplicada via ALTER SYSTEM e recarregada. Backup dos arquivos de configuração realizado.', 'warnings': final_warnings})

    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro no processo: {str(e)}'}), 500


@bp.route('/server/restart_postgres/<string:server_id>', methods=['POST'])
@login_required
def restart_postgres_service(server_id):
    """Reinicia o serviço PostgreSQL via SSH mediante confirmação de senha do usuário atual."""
    if not current_user.is_administrator and not current_user.can(Permission.MANAGE_SERVERS):
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    server = Server.query.get_or_404(server_id)
    data = request.json
    password = data.get('password')

    if not password:
        return jsonify({'status': 'error', 'message': 'Senha de confirmação obrigatória.'}), 400

    if not current_user.check_password(password):
        return jsonify({'status': 'error', 'message': 'Senha incorreta. Operação cancelada.'}), 403

    try:
        if not paramiko:
            return jsonify({'status': 'error', 'message': 'Paramiko não instalado.'}), 500
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        
        pkey = None
        ssh_key_content = server.get_ssh_key()
        if ssh_key_content:
            from io import StringIO
            for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                try:
                    pkey = key_class.from_private_key(StringIO(ssh_key_content))
                    break
                except: continue
        
        client.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey, timeout=10)
        
        restart_cmd = "sudo systemctl restart postgresql || sudo service postgresql restart || sudo /etc/init.d/postgresql restart"
        
        stdin, stdout, stderr = client.exec_command(restart_cmd)
        exit_status = stdout.channel.recv_exit_status()
        
        if exit_status != 0:
            err_content = stderr.read()
            err_msg = err_content.decode('utf-8', errors='ignore') if isinstance(err_content, bytes) else str(err_content)
            client.close()
            return jsonify({'status': 'error', 'message': f'Falha ao reiniciar serviço: {err_msg}'}), 500
        
        client.close()
        
        audit_log = AuditLog(user_id=current_user.id, action='restart_postgres_service', target_type='Server', target_id=server.id, details={'name': server.name})
        db.session.add(audit_log)
        db.session.commit()

        return jsonify({'status': 'success', 'message': 'Serviço PostgreSQL reiniciado com sucesso.'})

    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro no processo de reinício: {str(e)}'}), 500


@bp.route('/server/list_conf_backups/<string:server_id>', methods=['POST'])
@login_required
def list_conf_backups(server_id):
    """Lista backups do arquivo de configuração via SSH."""
    server = Server.query.get_or_404(server_id)
    config_path = request.json.get('path')
    
    if not config_path:
        return jsonify({'status': 'error', 'message': 'Caminho do arquivo é obrigatório.'}), 400

    try:
        if not paramiko: return jsonify({'status': 'error', 'message': 'Paramiko ausente.'}), 500
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        
        pkey = None
        ssh_key_content = server.get_ssh_key()
        if ssh_key_content:
            from io import StringIO
            for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                try: pkey = key_class.from_private_key(StringIO(ssh_key_content)); break
                except: continue
        
        client.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey, timeout=10)
        
        safe_config_path = shlex.quote(config_path)
        cmd = f"ls -1t {safe_config_path}.*.bak 2>/dev/null | head -n 10"
        stdin, stdout, stderr = client.exec_command(cmd)
        files = [line.strip() for line in stdout.readlines()]
        
        client.close()
        return jsonify({'status': 'success', 'backups': files})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao listar backups: {str(e)}'}), 500


@bp.route('/server/restore_conf_backup/<string:server_id>', methods=['POST'])
@login_required
def restore_conf_backup(server_id):
    """Restaura um backup de configuração e reinicia o serviço."""
    server = Server.query.get_or_404(server_id)
    data = request.json
    backup_path = data.get('backup_path')
    target_path = data.get('target_path')

    if not backup_path or not target_path:
        return jsonify({'status': 'error', 'message': 'Caminhos de origem e destino são obrigatórios.'}), 400

    try:
        if not paramiko: return jsonify({'status': 'error', 'message': 'Paramiko ausente.'}), 500
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        
        pkey = None
        ssh_key_content = server.get_ssh_key()
        if ssh_key_content:
            from io import StringIO
            for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                try: pkey = key_class.from_private_key(StringIO(ssh_key_content)); break
                except: continue
        
        client.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey, timeout=10)
        
        safe_backup_path = shlex.quote(backup_path)
        safe_target_path = shlex.quote(target_path)
        
        cmd = f"sudo cp {safe_backup_path} {safe_target_path} && sudo chown postgres:postgres {safe_target_path} && (sudo systemctl restart postgresql || sudo service postgresql restart)"
        
        stdin, stdout, stderr = client.exec_command(cmd)
        exit_status = stdout.channel.recv_exit_status()
        
        if exit_status != 0:
            err_msg = stderr.read().decode('utf-8', errors='ignore')
            client.close()
            return jsonify({'status': 'error', 'message': f'Falha ao restaurar/reiniciar: {err_msg}'}), 500
            
        client.close()
        
        audit_log = AuditLog(user_id=current_user.id, action='restore_conf_backup', target_type='Server', target_id=server.id, details={'backup': backup_path})
        db.session.add(audit_log)
        db.session.commit()

        return jsonify({'status': 'success', 'message': 'Configuração restaurada e serviço reiniciado com sucesso.'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro no processo: {str(e)}'}), 500


@bp.route('/server/get_wal_config/<string:server_id>')
@login_required
def get_wal_config(server_id):
    """Gera um snippet de configuração para o postgresql.conf do servidor de origem."""
    server = Server.query.get_or_404(server_id)
    config = []

    config.append(f"# ==========================================")
    config.append(f"# POSTGRESQL: Configuração para {server.name}")
    config.append(f"# ==========================================")
    config.append("# Adicione estas linhas ao final do arquivo postgresql.conf no servidor de origem e reinicie o serviço.")
    config.append("")
    config.append("wal_level = replica")
    config.append("archive_mode = on")
    config.append("max_wal_senders = 10")
    config.append("wal_keep_size = 512MB")
    config.append("")
    
    if server.wal_archive_path:
        wal_path = server.wal_archive_path.replace('\\', '/')
        config.append(f"# Opção A: Arquivamento Local")
        config.append(f"archive_command = 'test ! -f {wal_path}/%f && cp %p {wal_path}/%f'")
        config.append("")

    config.append("# Opção B: Arquivamento para Nuvem")
    config.append("archive_command = 'aws s3 ls s3://seu-bucket/wals/%f >/dev/null 2>&1 || aws s3 cp %p s3://seu-bucket/wals/%f'")
    config.append("")

    config.append(f"# ==========================================")
    config.append(f"# SQL SERVER: Script T-SQL para {server.name}")
    config.append(f"# ==========================================")
    config.append("-- Para SQL Server, o PITR depende de backups de log de transação frequentes.")
    config.append("")
    
    sql_path = server.remote_path or r'C:\Backups'
    config.append(f"DECLARE @path NVARCHAR(256) = N'{sql_path}\\';")
    config.append("DECLARE @dbName NVARCHAR(50) = N'NomeDoSeuBanco';")
    config.append("DECLARE @fileName NVARCHAR(256);")
    config.append("SET @fileName = @path + @dbName + '_Log_' + FORMAT(GETDATE(), 'yyyyMMdd_HHmmss') + '.trn';")
    config.append("")
    config.append("BACKUP LOG @dbName")
    config.append("TO DISK = @fileName")
    config.append("WITH NOFORMAT, NOINIT,")
    config.append("NAME = N'Transaction Log Backup',")
    config.append("SKIP, NOREWIND, NOUNLOAD, STATS = 10;")
    config.append("GO")
    
    return jsonify({'config': "\n".join(config)})
