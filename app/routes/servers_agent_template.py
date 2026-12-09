AGENT_CODE_TEMPLATE = r'''# agent.py
# Instalação: pip install flask waitress
# Execução: python agent.py
import os
import subprocess
import shutil
import time
import re
from datetime import datetime
from flask import Flask, request, Response, jsonify, send_file
from werkzeug.utils import secure_filename
from waitress import serve

app = Flask(__name__)

# CONFIGURAÇÃO
TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'token.secret')
FILE_TOKEN = None
print(f"DEBUG: Caminho esperado do token: {TOKEN_FILE}")
if os.path.exists(TOKEN_FILE):
    try:
        with open(TOKEN_FILE, 'r', encoding='utf-8-sig') as f:
            read_token = f.read().strip()
            if read_token and read_token != "TOKEN_NAO_CONFIGURADO":
                FILE_TOKEN = read_token
    except: pass
else:
    print("DEBUG: Arquivo token.secret nao encontrado. Crie-o manualmente para definir o token.")

EMBEDDED_TOKEN = 'seu-token-secreto-aqui'
ENV_TOKEN = os.environ.get('AGENT_TOKEN')
AGENT_TOKEN = None

if FILE_TOKEN:
    AGENT_TOKEN = FILE_TOKEN
    print(f"DEBUG: Fonte do Token: Arquivo token.secret (Prioridade Alta)")
elif EMBEDDED_TOKEN != "seu-token-secreto-aqui" and EMBEDDED_TOKEN != "TOKEN_NAO_CONFIGURADO":
    AGENT_TOKEN = EMBEDDED_TOKEN
    print(f"DEBUG: Fonte do Token: Embutido no Script")
elif ENV_TOKEN and ENV_TOKEN != "TOKEN_NAO_CONFIGURADO":
    AGENT_TOKEN = ENV_TOKEN
    print(f"DEBUG: Fonte do Token: Variável de Ambiente")
else:
    AGENT_TOKEN = "TOKEN_NAO_CONFIGURADO"
    print(f"DEBUG: Fonte do Token: Nenhum (Configuração Pendente)")

PG_BIN_DIR = os.environ.get('PG_BIN_DIR', '/usr/bin')
ALLOWED_DBS = [db.strip() for db in os.environ.get('ALLOWED_DBS', '').split(',') if db.strip()]
TEMP_DIR = os.path.join(os.getcwd(), 'temp_backups')
os.makedirs(TEMP_DIR, exist_ok=True)

def check_auth():
    token = request.headers.get('X-Agent-Token')
    if not token:
        return False, "Token ausente no header X-Agent-Token"
    if token != AGENT_TOKEN:
        print(f"Auth Failed: Received={repr(token)} (len={len(token)}) Expected={repr(AGENT_TOKEN)} (len={len(AGENT_TOKEN)})")
        return False, "Token incorreto."
    return True, None

@app.route('/status', methods=['GET'])
def status():
    auth_ok, auth_msg = check_auth()
    if not auth_ok: return jsonify({'error': 'Unauthorized', 'details': auth_msg}), 401
    return jsonify({'status': 'online', 'version': '1.2.0', 'os': os.name})

@app.route('/backup', methods=['POST'])
def backup():
    auth_ok, auth_msg = check_auth()
    if not auth_ok: return jsonify({'error': 'Unauthorized', 'details': auth_msg}), 401
    
    data = request.json
    db_name = data.get('db_name')
    db_type = data.get('db_type', 'postgres')
    mode = data.get('mode', 'logical')
    compression = data.get('compression', 'gzip')
    options = data.get('options', {})
    
    if mode != 'physical':
        if not db_name:
            return jsonify({'error': 'Nome do banco obrigatório para backup lógico.'}), 400
        if not re.match(r'^[a-zA-Z0-9_\-]+$', db_name):
             return jsonify({'error': 'Nome do banco contém caracteres inválidos.'}), 400
        if ALLOWED_DBS and db_name not in ALLOWED_DBS:
            return jsonify({'error': f'Backup não permitido para o banco "{db_name}".'}), 403

    env = os.environ.copy()
    if options.get('password'):
        env['PGPASSWORD'] = options['password']
    
    try:
        for old_f in os.listdir(TEMP_DIR):
            old_path = os.path.join(TEMP_DIR, old_f)
            if os.path.isfile(old_path):
                os.remove(old_path)
    except: pass
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"backup_{db_name}_{timestamp}"
    filepath = os.path.join(TEMP_DIR, filename)
    
    try:
        if db_type == 'sqlserver':
            ext = '.trn' if mode == 'log' else '.bak'
            backup_filename = f"{filename}{ext}"
            
            safe_db_name = db_name.replace(']', ']]')
            safe_backup_filename = backup_filename.replace("'", "''")
            if mode == 'log':
                sql = f"BACKUP LOG [{safe_db_name}] TO DISK='{safe_backup_filename}' WITH COMPRESSION, STATS=10"
            elif mode == 'diff':
                sql = f"BACKUP DATABASE [{safe_db_name}] TO DISK='{safe_backup_filename}' WITH DIFFERENTIAL, COMPRESSION, STATS=10"
            else:
                sql = f"BACKUP DATABASE [{safe_db_name}] TO DISK='{safe_backup_filename}' WITH FORMAT, COMPRESSION, STATS=10"

            cmd = [
                'sqlcmd',
                '-S', options.get('host', 'localhost'),
                '-U', options.get('username', 'sa'),
                '-P', options.get('password', ''),
                '-Q', sql
            ]
            subprocess.run(cmd, check=True)
            
            type_map = {'log': 'L', 'diff': 'I', 'full': 'D'}
            bkp_type = type_map.get(mode, 'D')
            sql_path = f"set nocount on; SELECT TOP 1 bm.physical_device_name FROM msdb.dbo.backupset bs JOIN msdb.dbo.backupmediafamily bm ON bs.media_set_id = bm.media_set_id WHERE bs.database_name = '{db_name}' AND bs.type = '{bkp_type}' ORDER BY bs.backup_finish_date DESC"
            
            cmd_path = ['sqlcmd', '-S', options.get('host', 'localhost'), '-U', options.get('username', 'sa'), '-P', options.get('password', ''), '-Q', sql_path, '-h', '-1', '-W']
            res = subprocess.run(cmd_path, capture_output=True, text=True, check=True)
            
            lines = [l.strip() for l in res.stdout.splitlines() if l.strip()]
            final_path = lines[-1] if lines else None
            
            if not final_path or not os.path.exists(final_path):
                raise Exception(f"Backup realizado, mas arquivo não encontrado. Path: '{final_path}'.")

            temp_dest = filepath + ext
            try:
                shutil.copy2(final_path, temp_dest)
            except PermissionError:
                time.sleep(2)
                shutil.copy2(final_path, temp_dest)
            
            try: os.remove(final_path)
            except: pass
            final_path = temp_dest

        elif mode == 'physical':
            final_path = filepath + ".tar.gz"
            cmd = [
                os.path.join(PG_BIN_DIR, 'pg_basebackup'),
                '-h', options.get('host', 'localhost'),
                '-p', str(options.get('port', 5432)),
                '-U', options.get('username', 'postgres'),
                '-D', '-',
                '-Ft',
                '-X', 'stream'
            ]
            cmd.extend(['-z'])

            with open(final_path, 'wb') as f:
                subprocess.run(cmd, env=env, stdout=f, check=True)
                
        else:
            final_path = filepath + ".dump"
            cmd = [
                os.path.join(PG_BIN_DIR, 'pg_dump'),
                '-h', options.get('host', 'localhost'),
                '-p', str(options.get('port', 5432)),
                '-U', options.get('username', 'postgres'),
                '-d', db_name,
                '-Fc',
                '-f', final_path
            ]
            subprocess.run(cmd, env=env, check=True)

        return send_file(final_path, as_attachment=True, download_name=os.path.basename(final_path))

    except subprocess.CalledProcessError as e:
        return jsonify({'error': f'Erro no comando de backup: {e}'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/upload', methods=['POST'])
def upload():
    auth_ok, auth_msg = check_auth()
    if not auth_ok: return jsonify({'error': 'Unauthorized', 'details': auth_msg}), 401
    
    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    
    file = request.files['file']
    if not file.filename:
        return jsonify({'error': 'No selected file'}), 400
        
    filename = secure_filename(file.filename)
    filepath = os.path.join(TEMP_DIR, filename)
    file.save(filepath)
    
    return jsonify({'status': 'success', 'path': os.path.abspath(filepath)})

@app.route('/delete_file', methods=['POST'])
def delete_file():
    auth_ok, auth_msg = check_auth()
    if not auth_ok: return jsonify({'error': 'Unauthorized', 'details': auth_msg}), 401
    
    data = request.json
    path = data.get('path')
    if not path: return jsonify({'error': 'Path required'}), 400
    
    try:
        abs_path = os.path.abspath(path)
        abs_temp = os.path.abspath(TEMP_DIR)
        if not abs_path.startswith(abs_temp):
            return jsonify({'error': 'Access denied'}), 403
            
        if os.path.exists(abs_path):
            os.remove(abs_path)
            return jsonify({'status': 'success'})
        return jsonify({'status': 'error', 'message': 'File not found'}), 404
    except Exception as e:
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    print("Iniciando Agente de Backup na porta 5001...")
    app.run(host='0.0.0.0', port=5001, threaded=True)
'''
