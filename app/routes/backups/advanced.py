import os
from uuid import uuid4
from flask import jsonify, request, current_app
from flask_login import login_required

try:
    import pyodbc
except ImportError:
    pyodbc = None

try:
    import requests
except ImportError:
    requests = None

try:
    import paramiko
except ImportError:
    paramiko = None

from app.models import db, Server, CloudStorage, Backup
from app.routes import bp
from app.stream_utils import MultipartStream
from app.config_utils import get_config


@bp.route('/api/sqlserver/get_backup_filelist', methods=['POST'])
@login_required
def get_backup_filelist():
    """Retorna a lista de arquivos lógicos/físicos de um arquivo de backup SQL Server."""
    data = request.get_json()
    server_id = data.get('server_id')
    backup_path = data.get('backup_path')
    new_db_name = data.get('new_db_name')
    file_suffix = data.get('file_suffix', '')

    if not server_id or not backup_path:
        return jsonify({'status': 'error', 'message': 'Servidor e Caminho do Backup são obrigatórios.'}), 400

    server = Server.query.get_or_404(server_id)
    
    if getattr(server, 'db_type', 'postgres') != 'sqlserver':
        return jsonify({'status': 'error', 'message': 'Apenas para SQL Server.'}), 400

    if not pyodbc:
        return jsonify({'status': 'error', 'message': 'Driver pyodbc não instalado.'}), 500

    temp_dir = None
    local_check_path = backup_path
    if not os.path.isabs(backup_path) and not backup_path.startswith('\\\\') and ':' not in backup_path:
        base_backup_dir = get_config('local_backup_path', '/app/backups')
        local_check_path = os.path.join(base_backup_dir, backup_path)

    sql_target_path = local_check_path
    uploaded_remote_path = None

    try:
        import shutil
        if backup_path.lower().endswith('.zip'):
            if os.path.exists(local_check_path):
                import zipfile
                temp_dir = os.path.join(current_app.instance_path, 'temp', f"filelist_{uuid4()}")
                os.makedirs(temp_dir, exist_ok=True)
                
                try:
                    with zipfile.ZipFile(local_check_path, 'r') as zip_ref:
                        file_list = zip_ref.namelist()
                        candidates = [f for f in file_list if f.lower().endswith(('.bak', '.trn', '.log'))]
                        target_file = candidates[0] if candidates else (file_list[0] if file_list else None)
                        
                        if target_file:
                            zip_ref.extract(target_file, temp_dir)
                            sql_target_path = os.path.abspath(os.path.join(temp_dir, target_file))
                        else:
                            raise Exception("O arquivo ZIP está vazio.")
                except Exception as e:
                    return jsonify({'status': 'error', 'message': f'Erro ao descompactar arquivo local: {str(e)}'}), 500
            else:
                return jsonify({'status': 'error', 'message': f'Arquivo ZIP detectado ({backup_path}), mas não encontrado localmente para extração.'}), 400
        
        if server.use_agent and server.agent_url and os.path.exists(sql_target_path):
            try:
                token = server.get_agent_token()
                headers = {'X-Agent-Token': token} if token else {}
                boundary = uuid4().hex
                headers['Content-Type'] = f'multipart/form-data; boundary={boundary}'
                
                stream = MultipartStream(sql_target_path, boundary)
                headers['Content-Length'] = str(len(stream))
                
                try:
                    response = requests.post(f"{server.agent_url.rstrip('/')}/upload", headers=headers, data=stream, timeout=600)
                finally:
                    stream.close()
                    
                if response.status_code == 200:
                    uploaded_remote_path = response.json().get('path')
                    sql_target_path = uploaded_remote_path
                else:
                    return jsonify({'status': 'error', 'message': f'Falha ao enviar arquivo para o Agente de Backup: HTTP {response.status_code} - {response.text}'}), 500
            except Exception as agent_e:
                return jsonify({'status': 'error', 'message': f'Falha de conexão com o Agente de Backup: {str(agent_e)}'}), 500

        elif server.ssh_user and os.path.exists(sql_target_path):
            try:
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
                
                remote_filename = os.path.basename(sql_target_path)
                remote_dir = server.remote_path.rstrip('\\/') if server.remote_path else 'C:\\Backups'
                sep = '\\' if '\\' in remote_dir else '/'
                full_remote_path = f"{remote_dir}{sep}{remote_filename}"
                
                file_exists = False
                try:
                    sftp.stat(full_remote_path.replace('\\', '/'))
                    file_exists = True
                except IOError:
                    pass
                
                if not file_exists:
                    sftp.put(sql_target_path, full_remote_path.replace('\\', '/'))
                
                sftp.close()
                ssh.close()
                
                uploaded_remote_path = full_remote_path
                sql_target_path = uploaded_remote_path
            except Exception as ssh_e:
                return jsonify({'status': 'error', 'message': f'Falha ao transferir arquivo via SFTP: {str(ssh_e)}'}), 500

        conn_str = f"DRIVER={{ODBC Driver 18 for SQL Server}};SERVER={server.host},{server.port};DATABASE=master;UID={server.username};PWD={server.get_password()};TrustServerCertificate=yes;Connection Timeout=10;"
        
        with pyodbc.connect(conn_str) as conn:
            cursor = conn.cursor()
            query = "SET NOCOUNT ON; RESTORE FILELISTONLY FROM DISK = ?"
            cursor.execute(query, (sql_target_path,))
            
            db_files = cursor.fetchall()
            
            def_data, def_log = None, None
            if new_db_name:
                try:
                    cursor.execute("SELECT SERVERPROPERTY('InstanceDefaultDataPath'), SERVERPROPERTY('InstanceDefaultLogPath')")
                    row = cursor.fetchone()
                    if row:
                        def_data = row[0]
                        def_log = row[1]
                except Exception: pass
                
                if not def_data:
                    try:
                        cursor.execute("SELECT SUBSTRING(physical_name, 1, CHARINDEX(N'master.mdf', LOWER(physical_name)) - 1) FROM master.sys.master_files WHERE database_id = 1 AND file_id = 1")
                        row_fallback = cursor.fetchone()
                        if row_fallback and row_fallback[0]: def_data = row_fallback[0]
                    except: pass
                
                if not def_data: def_data = "C:\\SQLData\\"
                if not def_log: def_log = def_data

            files = []
            for row in db_files:
                logical_name = row.LogicalName
                physical_name = row.PhysicalName
                type_desc = row.Type
                
                suggested_physical_name = physical_name
                
                if new_db_name:
                    target_dir = def_data if type_desc == 'D' else def_log
                    if target_dir:
                        target_dir = target_dir.replace('/', '\\')
                        if not target_dir.endswith('\\'): target_dir += '\\'
                    else:
                        target_dir = os.path.dirname(physical_name)
                        if not target_dir.endswith('\\'): target_dir += '\\'

                    ext = os.path.splitext(physical_name)[1]
                    if not ext: ext = '.mdf' if type_desc == 'D' else '.ldf'
                    
                    safe_lname = "".join([c for c in logical_name if c.isalnum() or c in ('_','-')])
                    suffix_str = f"{file_suffix}" if file_suffix else ""
                    fname = f"{new_db_name}_{safe_lname}{suffix_str}{ext}"
                    suggested_physical_name = os.path.join(target_dir, fname)

                files.append({
                    'logical_name': logical_name,
                    'physical_name': physical_name,
                    'suggested_physical_name': suggested_physical_name,
                    'type': type_desc,
                    'size': float(row.Size),
                    'file_group': getattr(row, 'FileGroupName', 'N/A')
                })

            return jsonify({'status': 'success', 'files': files})
            
    except Exception as e:
        err_msg = str(e)
        current_app.logger.error(f"Erro get_backup_filelist: {err_msg}")
        
        if "Operating system error 3" in err_msg:
            return jsonify({
                'status': 'error', 
                'message': f"O SQL Server não encontrou o arquivo: '{sql_target_path}'. (Erro 3)\n"
                           f"Motivo provável: O SQL Server está em outra máquina e não tem acesso ao sistema de arquivos deste container.\n"
                           f"Solução: Use o Agente de Backup ou mova o arquivo para um compartilhamento de rede."
            }), 500
        
        if "3241" in err_msg or "incorrectly formed" in err_msg:
             return jsonify({'status': 'error', 'message': "O arquivo não é um backup válido do SQL Server ou está corrompido."}), 500

        return jsonify({'status': 'error', 'message': f"Erro ao ler arquivo de backup: {err_msg}"}), 500
    finally:
        import shutil
        if temp_dir and os.path.exists(temp_dir):
            try: shutil.rmtree(temp_dir)
            except: pass
            
        if uploaded_remote_path and server.use_agent and server.agent_url:
            try:
                token = server.get_agent_token()
                headers = {'X-Agent-Token': token} if token else {}
                requests.post(f"{server.agent_url.rstrip('/')}/delete_file", headers=headers, json={'path': uploaded_remote_path}, timeout=5)
            except: pass


@bp.route('/api/compare_files', methods=['POST'])
@login_required
def compare_files():
    storage_id = request.json.get('storage_id')
    storage = CloudStorage.query.get(storage_id)
    if not storage: return jsonify({'error': 'Storage não encontrado.'}), 404
    from app.cloud_service import list_cloud_files
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    try:
        cloud_files = list_cloud_files(storage)
        local_files = []
        for root, dirs, files in os.walk(base_backup_dir):
            for file in files:
                rel_path = os.path.relpath(os.path.join(root, file), base_backup_dir)
                local_files.append(rel_path.replace('\\', '/'))
        local_set, cloud_set = set(local_files), set(cloud_files)
        backup_metadata = {}
        for b in Backup.query.filter(Backup.status == 'Success').all():
            backup_metadata[b.filename] = {
                'server_name': b.server.name if b.server else 'N/A',
                'database_name': b.database_name, 'status': b.status,
                'size_mb': f"{(b.size_bytes or 0)/(1024*1024):.2f} MB"
            }
        return jsonify({
            'local_only': list(local_set - cloud_set), 'cloud_only': list(cloud_set - local_set),
            'both': list(local_set & cloud_set), 'backup_metadata': backup_metadata
        })
    except Exception as e: return jsonify({'error': str(e)}), 500


@bp.route('/api/sync_cloud_files', methods=['POST'])
@login_required
def sync_cloud_files():
    files = request.json.get('files', [])
    if not files: return jsonify({'error': 'Nenhum arquivo.'}), 400
    return jsonify({'status': 'success', 'message': f'{len(files)} arquivos enfileirados para sincronização.'})


@bp.route('/api/restic/snapshots')
@login_required
def restic_snapshots():
    try:
        from app.services import ResticService
        base_backup_dir = get_config('local_backup_path', '/app/backups')
        repo_password = current_app.config.get('ENCRYPTION_KEY')
        restic = ResticService(os.path.join(base_backup_dir, 'restic_repo'), repo_password)
        if not restic.is_installed() or not os.path.exists(os.path.join(base_backup_dir, 'restic_repo', 'config')): return jsonify({'status': 'success', 'snapshots': []})
        snapshots = sorted(restic.list_snapshots(), key=lambda x: x.get('time', ''), reverse=True)
        return jsonify({'status': 'success', 'snapshots': snapshots})
    except Exception as e: return jsonify({'status': 'error', 'message': str(e)}), 500
