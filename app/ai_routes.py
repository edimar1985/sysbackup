import os
import json
import datetime
import re
import time
from flask import Blueprint, jsonify, request, current_app
from flask_login import login_required, current_user
from functools import wraps
from flask import abort
import psycopg

from .models import db, Server, Backup, Restore, Migration, AuditLog, CloudStorage, SandboxTest, MaskingPolicy, MaskingRule
from .config_utils import get_config, save_config
from .cloud_service import apply_cloud_lifecycle_policy

try:
    from google import genai
except ImportError:
    genai = None
try:
    from openai import AzureOpenAI
except ImportError:
    AzureOpenAI = None

bp = Blueprint('ai', __name__)

def admin_required(f):
    @wraps(f)
    @login_required
    def decorated_function(*args, **kwargs):
        if not current_user.is_administrator:
            abort(403)
        return f(*args, **kwargs)
    return decorated_function

# --- Helpers Internos de IA ---

def _get_ai_client_helper():
    """Helper interno para obter cliente de IA (Gemini ou Azure)."""
    provider = get_config('ai_provider', 'gemini')
    if provider == 'azure':
        if not AzureOpenAI: return None, 'Biblioteca openai não instalada.'
        # Passa None como default para o get_config validar se há algo útil
        # Prioriza DB, depois ENV. Se get_config retornar o token criptografado (falha na descriptografia),
        # ele será passado e a biblioteca AzureOpenAI falhará, o que é o comportamento esperado.
        api_key_val = get_config('azure_api_key', None) or os.environ.get('AZURE_OPENAI_API_KEY')
        endpoint_val = get_config('azure_endpoint', None) or os.environ.get('AZURE_OPENAI_ENDPOINT')
        deployment_val = get_config('azure_deployment', None) or os.environ.get('AZURE_OPENAI_DEPLOYMENT')
        
        if not api_key_val or not endpoint_val or not deployment_val:
            msg = "Configurações Azure OpenAI incompletas (API Key, Endpoint ou Deployment)."
            current_app.logger.warning(msg)
            return None, msg

        api_key = str(api_key_val)
        endpoint = str(endpoint_val).split('?')[0].split('/openai')[0].split('/responses')[0].strip('/')
        deployment = str(deployment_val)

        if api_key.startswith('gAAAAA'):
            return None, "Erro de Criptografia: Chave de API inválida no banco de dados."
            
        try:
            return AzureOpenAI(api_key=api_key, api_version="2024-02-15-preview", azure_endpoint=endpoint), 'azure'
        except Exception as e: return None, str(e)
    else:
        if not genai: return None, 'Biblioteca google-genai não instalada.'
        api_key_val = get_config('gemini_api_key', None) or os.environ.get('GEMINI_API_KEY')
        if not api_key_val: return None, 'Chave Gemini não configurada.'
        
        api_key = str(api_key_val)
        if api_key.startswith('gAAAAA'):
            return None, "Erro de Criptografia: Chave Gemini inválida."
            
        try:
            return genai.Client(api_key=api_key), 'gemini'
        except Exception as e: return None, str(e)

def _query_ai(client, provider, prompt):
    """Executa a query na IA de forma agnóstica escolhendo o melhor modelo."""
    if provider == 'azure':
        deployment = get_config('azure_deployment', os.environ.get('AZURE_OPENAI_DEPLOYMENT'))
        response = client.chat.completions.create(model=deployment, messages=[{"role": "user", "content": prompt}])
        return response.choices[0].message.content
    elif provider == 'gemini':
        # Seleciona o modelo: Flash para logs longos ou Pro para tarefas complexas
        model_name = 'gemini-2.0-flash'
        if len(prompt) < 5000:
            model_name = 'gemini-1.5-pro'
            
        try:
            response = client.models.generate_content(model=model_name, contents=prompt)
            return response.text
        except Exception as e:
            # Fallback para o modelo flash se o pro falhar/não disponível
            if model_name != 'gemini-2.0-flash':
                response = client.models.generate_content(model='gemini-2.0-flash', contents=prompt)
                return response.text
            raise e
    else:
        raise ValueError(f"Provedor {provider} não suportado.")

def _get_server_hardware_specs(server):
    """Coleta especificações de hardware via SSH."""
    if not server.ssh_user: return None, "SSH não configurado."
    try:
        import paramiko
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
        
        # Coleta dados básicos
        specs = {}
        _, stdout, _ = client.exec_command("nproc")
        specs['cpu_cores'] = stdout.read().decode().strip()
        _, stdout, _ = client.exec_command("free -m | grep Mem | awk '{print $2}'")
        specs['ram_mb'] = stdout.read().decode().strip()
        
        # Verifica o disco onde os dados estão (ou raiz se não definido)
        target_path = server.remote_path if server.remote_path else '/'
        _, stdout, _ = client.exec_command(f"df -h '{target_path}' | tail -1 | awk '{{print $2}}'")
        specs['disk_total'] = stdout.read().decode().strip()
        
        client.close()
        return specs, None
    except Exception as e:
        return None, str(e)

# --- Rotas Core de IA (Exceto Chatbot) ---

@bp.route('/analyze_log/<string:task_type>/<string:task_id>', methods=['GET', 'POST'])
@login_required
def analyze_log(task_type, task_id):
    client, provider_name_or_err = _get_ai_client_helper()
    if not client:
        return jsonify({'analysis': f"❌ **Erro de Configuração de IA:** {provider_name_or_err}"}), 200

    log_content = ""
    log_path = ""
    task = None

    # Busca robusta: tenta converter para ID numérico (PK), senão busca pelo task_id (UUID string)
    try:
        db_id = int(task_id)
    except (ValueError, TypeError):
        db_id = None

    if task_type == 'backup':
        task = Backup.query.get(db_id) if db_id is not None else Backup.query.filter_by(task_id=task_id).first()
        if task and getattr(task, 'destination_path', None) and getattr(task, 'log_file', None):
            p1 = os.path.join(task.destination_path, getattr(task, 'filename', ''), task.log_file)
            p2 = os.path.join(task.destination_path, task.log_file)
            original_dir_name = task.log_file.replace('.log', '') if task.log_file else ''
            p3 = os.path.join(task.destination_path, original_dir_name, task.log_file) if original_dir_name else p2
            if os.path.exists(p1): log_path = p1
            elif os.path.exists(p3): log_path = p3
            else: log_path = p2
    elif task_type == 'restore':
        task = Restore.query.get(db_id) if db_id else Restore.query.filter_by(task_id=task_id).first()
        if task and task.destination_path and task.log_file:
            log_path = os.path.join(task.destination_path, task.log_file)
    elif task_type == 'migration':
        task = Migration.query.get(db_id) if db_id else Migration.query.filter_by(task_id=task_id).first()
        if task and task.log_path and task.log_file:
            log_path = os.path.join(task.log_path, task.log_file)
    elif task_type == 'sandbox':
        task = SandboxTest.query.get(db_id) if db_id is not None else SandboxTest.query.filter_by(task_id=task_id).first()
        if task and task.log_file:
            log_path = os.path.join(current_app.instance_path, 'logs', 'sandbox', task.log_file)
    else:
        return jsonify({'analysis': '❌ Tipo de tarefa inválido para análise.'}), 200

    if not task:
        return jsonify({'analysis': '⚠️ **Tarefa não encontrada no banco de dados.**'}), 200

    # 0. Verifica se já existe análise persistida para economizar tokens
    if hasattr(task, 'ai_analysis') and task.ai_analysis:
        return jsonify({'analysis': task.ai_analysis})

    # 1. Tenta ler o log físico (Se existir)
    if log_path and os.path.exists(log_path):
        try:
            with open(log_path, 'r', encoding='utf-8', errors='ignore') as f:
                log_content = f.read()
        except Exception:
            log_content = ""

    # 2. Fallback para o banco de dados (Obrigatório se log físico falhar)
    if not log_content or len(log_content.strip()) < 10:
        from .models import Log
        # CRÍTICO: Registros de log usam o UUID (task_id), não o ID incremental.
        uuid_to_search = getattr(task, 'task_id', None)
        logs_db = Log.query.filter_by(task_id=uuid_to_search).order_by(Log.timestamp.desc()).limit(100).all()
        if logs_db:
            log_content = "\n".join([f"[{l.timestamp}] {l.message}" for l in reversed(logs_db)])
            log_content = f"⚠️ *Arquivo físico ausente. Analisando registros do DB (últimos 100):*\n\n{log_content}"
        else:
            return jsonify({'analysis': f"⚠️ **Nenhum log encontrado.**\n\nID: `{uuid_to_search}`\nPath: `{log_path}`"}), 200

    prompt = f"""
    Você é um especialista em PostgreSQL e DevOps. Analise o seguinte log de {task_type} e forneça um resumo em português.
    Sua análise deve incluir:
    1. **Resumo da Operação**: Resultado final.
    2. **Erros Críticos**: Liste erros e causas prováveis.
    3. **Ações Recomendadas**: Passos técnicos para correção.
    
    Formate em Markdown.
    --- LOG ---
    {log_content[-10000:]} 
    """

    try:
        analysis = _query_ai(client, provider_name_or_err, prompt)
        
        # Salva a análise no banco de dados para consultas futuras
        if hasattr(task, 'ai_analysis'):
            task.ai_analysis = analysis
            db.session.commit()
            
        return jsonify({'analysis': analysis})
    except Exception as e:
        return jsonify({'analysis': f"❌ **Erro na comunicação com a IA:** {str(e)}"}), 200

@bp.route('/api/suggest_masking_rules/<string:server_id>/<string:db_name>/<string:schema_name>', methods=['GET'])
@login_required
def suggest_masking_rules(server_id, db_name, schema_name):
    client, provider_or_err = _get_ai_client_helper()
    if not client: return jsonify({'error': provider_or_err}), 500

    server = Server.query.get_or_404(server_id)
    if server.environment == 'Production':
        return jsonify({'error': 'Bloqueado em Produção.'}), 403

    try:
        conn_string = f"host='{server.host}' port='{server.port}' dbname='{db_name}' user='{server.username}' password='{server.get_password()}'"
        with psycopg.connect(conn_string, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT table_name, column_name, data_type 
                    FROM information_schema.columns 
                    WHERE table_schema = %s
                    ORDER BY table_name, ordinal_position
                """, (schema_name,))
                rows = cur.fetchall()
                
        schema_text = "\n".join([f"{r[0]}.{r[1]} ({r[2]})" for r in rows])
        
        prompt = f"""
        Analise este schema PostgreSQL e sugira regras de mascaramento LGPD.
        Retorne JSON: {{ "masking_policies": [ {{ "table": "...", "columns": [ {{ "name": "...", "method": "fake_name" }} ] }} ] }}
        Schema: {schema_text}
        """
        
        resp = _query_ai(client, provider_or_err, prompt)
        try:
            if "```json" in resp:
                resp = resp.split("```json")[1].split("```")[0].strip()
            elif "```" in resp:
                resp = resp.split("```")[1].split("```")[0].strip()
            return jsonify(json.loads(resp))
        except Exception as e:
            return jsonify({'error': 'Erro ao processar JSON da IA.', 'details': str(e)}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@bp.route('/api/predictive_analysis', methods=['POST'])
@login_required
def predictive_analysis():
    client, provider = _get_ai_client_helper()
    if not client: return jsonify({'error': provider}), 500

    start_date = datetime.datetime.utcnow() - datetime.timedelta(days=60)
    backups = Backup.query.filter(Backup.created_at >= start_date, Backup.status == 'Success').order_by(Backup.created_at.asc()).all()

    if not backups:
        return jsonify({'analysis': 'Histórico insuficiente.'})

    csv_data = ["Data,Servidor,Banco,TamanhoMB"]
    for b in backups:
        size_mb = round((b.size_bytes or 0) / (1024 * 1024), 2)
        csv_data.append(f"{b.created_at.strftime('%Y-%m-%d')},{b.server.name if b.server else 'N/A'},{b.database_name},{size_mb}")
    
    csv_content = "\n".join(csv_data)
    prompt = f"""
    Atue como DBA. Analise os metadados de backup (CSV) e gere um relatório.
    DADOS:
    {csv_content}
    TAREFAS:
    1. Previsão de Storage.
    2. Detecção de Ransomware (variações bruscas de tamanho).
    Retorne em Markdown.
    """
    try:
        analysis = _query_ai(client, provider, prompt)
        return jsonify({'analysis': analysis})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@bp.route('/test_gemini_connection', methods=['POST'])
@admin_required
def test_gemini_connection():
    api_key = request.form.get('api_key') or get_config('gemini_api_key', None)
    if not api_key or not genai: return jsonify({'status': 'error', 'message': 'Configuração inválida.'}), 400
    try:
        client = genai.Client(api_key=api_key)
        client.models.generate_content(model='gemini-2.0-flash', contents='Ping')
        return jsonify({'status': 'success', 'message': 'Conexão Gemini OK!'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@bp.route('/test_azure_connection', methods=['POST'])
@admin_required
def test_azure_connection():
    if not AzureOpenAI: return jsonify({'status': 'error', 'message': 'Lib openai ausente.'}), 500
    
    # Tenta pegar do formulário, se vazio, tenta o que está salvo no sistema
    api_key = request.form.get('azure_api_key') or get_config('azure_api_key', None)
    endpoint = request.form.get('azure_endpoint') or get_config('azure_endpoint', None)
    deployment = request.form.get('azure_deployment') or get_config('azure_deployment', None)

    if not api_key:
        return jsonify({'status': 'error', 'message': 'API Key não fornecida ou falha na descriptografia.'}), 400

    if endpoint and isinstance(endpoint, str):
        endpoint = endpoint.split('?')[0].split('/openai')[0].split('/responses')[0].strip('/')

    try:
        client = AzureOpenAI(
            api_key=api_key,
            api_version="2024-02-15-preview",
            azure_endpoint=endpoint
        )
        client.chat.completions.create(model=deployment, messages=[{"role":"user","content":"Ping"}], max_tokens=5)
        return jsonify({'status': 'success', 'message': f'Conexão Azure OK! (Modelo: {deployment})'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@bp.route('/api/suggest_migration_sizing/<string:server_id>', methods=['GET'])
@login_required
def suggest_migration_sizing(server_id):
    source_server = Server.query.get_or_404(server_id)
    dest_server_id = request.args.get('dest_id')
    
    source_specs, source_error = _get_server_hardware_specs(source_server)
    if not source_specs: return jsonify({'status': 'error', 'message': f'Erro Origem: {source_error}'}), 400

    client, provider = _get_ai_client_helper()
    if not client: return jsonify({'status': 'error', 'message': provider}), 500

    if dest_server_id:
        dest_server = Server.query.get_or_404(dest_server_id)
        dest_specs, dest_error = _get_server_hardware_specs(dest_server)
        if not dest_specs: return jsonify({'status': 'error', 'message': f'Erro Destino: {dest_error}'}), 400

        prompt = f"""
        Comparativo de Migração PostgreSQL:
        ORIGEM ({source_server.name}): CPU {source_specs.get('cpu_cores')}, RAM {source_specs.get('ram_mb')}MB.
        DESTINO ({dest_server.name}): CPU {dest_specs.get('cpu_cores')}, RAM {dest_specs.get('ram_mb')}MB.
        Avalie se o destino suporta a carga. Responda em Markdown.
        """
    else:
        prompt = f"Avalie este servidor PostgreSQL: CPU {source_specs.get('cpu_cores')}, RAM {source_specs.get('ram_mb')}MB."

    try:
        analysis = _query_ai(client, provider, prompt)
        return jsonify({'status': 'success', 'analysis': analysis})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@bp.route('/api/suggest_cloud_cost_optimization/<int:storage_id>', methods=['GET'])
@login_required
def suggest_cloud_cost_optimization(storage_id):
    storage = CloudStorage.query.get_or_404(storage_id)
    client, provider = _get_ai_client_helper()
    if not client: return jsonify({'status': 'error', 'message': provider}), 500

    prompt = f"Analise custos para bucket {storage.bucket_name} ({storage.provider}). Sugira Lifecycle Policy. Markdown."
    try:
        analysis = _query_ai(client, provider, prompt)
        return jsonify({'status': 'success', 'analysis': analysis})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@bp.route('/api/suggest_postgres_tuning/<string:server_id>', methods=['GET'])
@login_required
def suggest_postgres_tuning(server_id):
    server = Server.query.get_or_404(server_id)
    specs, error = _get_server_hardware_specs(server)
    if not specs: return jsonify({'status': 'error', 'message': error}), 400

    client, provider = _get_ai_client_helper()
    if not client: return jsonify({'status': 'error', 'message': provider}), 500

    prompt = f"Sugira tuning de postgresql.conf para: {specs['cpu_cores']} vCPUs, {specs['ram_mb']} MB RAM. Markdown."
    try:
        analysis = _query_ai(client, provider, prompt)
        return jsonify({'status': 'success', 'analysis': analysis})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@bp.route('/api/generate_dr_playbook', methods=['POST'])
@login_required
def generate_dr_playbook():
    from .models import ServerSpecsHistory
    server_id = request.json.get('server_id')
    snapshot_id = request.json.get('snapshot_id')
    server = Server.query.get_or_404(server_id)
    last_backup = Backup.query.filter_by(server_id=server.id, status='Success').order_by(Backup.created_at.desc()).first()
    
    if not last_backup: return jsonify({'status': 'error', 'message': 'Sem backups válidos.'}), 404

    client, provider = _get_ai_client_helper()
    if not client: return jsonify({'status': 'error', 'message': provider}), 500

    # Determina qual especificações usar (específica do histórico ou a última do Server)
    specs_data = None
    if snapshot_id:
        try:
            snap_id_int = int(snapshot_id)
            snap = ServerSpecsHistory.query.get(snap_id_int)
            if snap and snap.specs:
                specs_data = json.loads(snap.specs)
        except Exception as e:
            current_app.logger.warning(f"Aviso: Erro ao obter snapshot {snapshot_id}: {e}")
    
    if not specs_data and server.hardware_specs:
        try:
            specs_data = json.loads(server.hardware_specs)
        except Exception:
            pass

    specs_str = ""
    if specs_data:
        specs_str = f"""
        Informações Técnicas do Servidor (Snapshot):
        - Data da Coleta: {specs_data.get('last_updated')}
        - OS Distro/Versão: {specs_data.get('os_distro', 'N/A')}
        - OS Kernel: {specs_data.get('os_kernel', 'N/A')}
        - Hostname: {specs_data.get('hostname', 'N/A')}
        - Timezone: {specs_data.get('timezone', 'N/A')}
        - Locale: {specs_data.get('locale', 'N/A')}
        - CPU: {specs_data.get('cpu', 'N/A')}
        - RAM: {specs_data.get('ram', 'N/A')}
        - Arquitetura: {specs_data.get('arch', 'N/A')}
        - Armazenamento (Partições/Discos):
        {specs_data.get('disk', 'N/A')}
        - LVM:
        {specs_data.get('lvm', 'N/A')}
        - Interfaces de Rede e Rotas:
        {specs_data.get('network', 'N/A')}
        - Servidores DNS: {specs_data.get('dns', 'N/A')}
        - Status do Firewall: {specs_data.get('firewall', 'N/A')}
        - SELinux / AppArmor: {specs_data.get('selinux', 'N/A')}
        - Ulimits Ativos: {specs_data.get('ulimit', 'N/A')}
        - Versão do OpenSSH: {specs_data.get('openssh_version', 'N/A')}
        - Status do Serviço Systemd: {specs_data.get('service_status', 'N/A')}
        - Versão do PostgreSQL: {specs_data.get('pg_version', 'N/A')}
        - Diretório PGDATA: {specs_data.get('pg_data_directory', 'N/A')}
        - Encoding/Collation PostgreSQL: {specs_data.get('pg_collation', 'N/A')}
        - Extensões PostgreSQL Instaladas: {", ".join(specs_data.get('pg_extensions', []))}
        - Tablespaces PostgreSQL: {", ".join(specs_data.get('pg_tablespaces', []))}
        - Configurações do postgresql.conf Ativas: {json.dumps(specs_data.get('pg_settings', {}), indent=2)}
        """

    prompt = f"""
    Gere um Playbook de DR (Recuperação de Desastre) para o servidor '{server.name}'.
    Último Backup: {last_backup.filename} ({last_backup.mode}).
    {specs_str}
    
    O Playbook deve ser extremamente detalhado e focado em reconstruir exatamente o ambiente usando essas informações de hardware, rede, discos/volumes e configuração do Postgres, fornecendo comandos de instalação, download do backup, reconfiguração dos arquivos de configuração e comandos específicos para restaurar o banco PostgreSQL com sucesso. Use Markdown.
    """
    try:
        playbook = _query_ai(client, provider, prompt)
        return jsonify({'status': 'success', 'playbook': playbook})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@bp.route('/api/server_snapshots/<string:server_id>', methods=['GET'])
@login_required
def server_snapshots(server_id):
    from .models import ServerSpecsHistory
    snapshots = ServerSpecsHistory.query.filter_by(server_id=server_id).order_by(ServerSpecsHistory.timestamp.desc()).all()
    results = []
    for snap in snapshots:
        cpu_info = "N/A"
        ram_info = "N/A"
        pg_ver = "N/A"
        try:
            data = json.loads(snap.specs)
            cpu_val = data.get('cpu', 'N/A')
            if cpu_val and cpu_val != "N/A":
                cpu_match = re.search(r'CPU\(s\):\s+(\d+)', cpu_val)
                cpu_info = f"{cpu_match.group(1)} vCPUs" if cpu_match else "CPU Coletada"
            ram_val = data.get('ram', 'N/A')
            if ram_val and ram_val != "N/A":
                ram_lines = ram_val.split('\n')
                if len(ram_lines) > 1:
                    mem_cols = re.split(r'\s+', ram_lines[1].strip())
                    if len(mem_cols) > 1:
                        ram_info = mem_cols[1]
            pg_ver = data.get('pg_version', 'N/A').split(',')[0].replace('PostgreSQL ', '')[:15]
        except Exception:
            pass
            
        ts_formatted = snap.timestamp.strftime('%d/%m/%Y %H:%M:%S')
        try:
            from zoneinfo import ZoneInfo
            tz_name = get_config('system_timezone', 'America/Sao_Paulo')
            if snap.timestamp.tzinfo is None:
                utc_dt = snap.timestamp.replace(tzinfo=datetime.timezone.utc)
            else:
                utc_dt = snap.timestamp
            ts_formatted = utc_dt.astimezone(ZoneInfo(tz_name)).strftime('%d/%m/%Y %H:%M:%S')
        except Exception:
            pass
            
        results.append({
            'id': snap.id,
            'timestamp': ts_formatted,
            'cpu': cpu_info,
            'ram': ram_info,
            'pg_version': pg_ver
        })
    return jsonify(results)

@bp.route('/api/suggest_backup_window/<string:server_id>', methods=['GET'])
@login_required
def suggest_backup_window(server_id):
    client, provider = _get_ai_client_helper()
    if not client: return jsonify({'status': 'error', 'message': provider}), 500
    
    prompt = "Sugira melhor janela de backup baseada em histórico (simulado). Markdown."
    try:
        analysis = _query_ai(client, provider, prompt)
        return jsonify({'status': 'success', 'analysis': analysis})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@bp.route('/api/suggest_gfs_policy/<string:server_id>', methods=['GET'])
@login_required
def suggest_gfs_policy(server_id):
    client, provider = _get_ai_client_helper()
    if not client: return jsonify({'status': 'error', 'message': provider}), 500
    
    prompt = "Sugira política GFS (Grandfather-Father-Son) para servidor. Markdown."
    try:
        analysis = _query_ai(client, provider, prompt)
        return jsonify({'status': 'success', 'analysis': analysis})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500