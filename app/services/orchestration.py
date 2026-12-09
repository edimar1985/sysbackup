import os
import time
import json
from uuid import uuid4
from datetime import datetime as dt, timedelta
from flask import current_app, Flask
import psycopg

try:
    from google import genai
except ImportError:
    genai = None

try:
    from openai import AzureOpenAI
except ImportError:
    AzureOpenAI = None

from app.models import db, Server, Backup, Log, Restore, Migration, BackupExplorer, TableExport, MaskingPolicy, SandboxTest, ensure_table_exports_table
from app.config_utils import get_config
from app.notifications import send_generic_notification

tasks = {}

def get_progress(task_id):
    """Placeholder for progress checking. Returns task status or a 'not found' message."""
    return tasks.get(task_id, {'percentage': 0, 'message': 'Task not found or already completed.'})

def cancel_task(task_id):
    """Placeholder for task cancellation."""
    from app.models import Backup
    b = Backup.query.filter_by(task_id=task_id).first()
    if b:
        b.status = 'Cancelled'
        db.session.commit()

def update_log(task_id, message, level='INFO'):
    log = Log(task_id=task_id, level=level, message=message)
    db.session.add(log)
    db.session.commit()

def run_sandbox_test_task(app, backup_id=None):
    """
    Inicia um teste de sandbox. Se backup_id não for fornecido, escolhe um aleatório dos últimos 7 dias.
    """
    if not backup_id:
        # Escolhe um backup aleatório dos últimos 7 dias que tenha sido bem sucedido e seja lógico
        import random
        cutoff = dt.utcnow() - timedelta(days=7)
        candidates = Backup.query.filter(
            Backup.created_at >= cutoff,
            Backup.status == 'Success',
            Backup.backup_format != 'tar' # Não testa backup físico por enquanto no sandbox automatizado
        ).all()
        if not candidates:
            return None
        backup = random.choice(candidates)
    else:
        backup = Backup.query.get(backup_id)
        if not backup: return None

    task_id = str(uuid4())
    test_entry = SandboxTest(task_id=task_id, backup_id=backup.id)
    db.session.add(test_entry)
    db.session.commit()

    from app.tasks import perform_sandbox_test
    perform_sandbox_test.apply_async(
        args=[task_id, app.instance_path, app.root_path],
        task_id=task_id,
        queue='queue_maintenance'
    )
    return test_entry

def run_export_table_task(app, server_id, db_name, schema_name, table_name, export_format):
    ensure_table_exports_table()
    server = Server.query.filter(Server.id == str(server_id)).first()
    if not server:
        return None

    task_id = str(uuid4())
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    clean_schema = str(schema_name or ('dbo' if getattr(server, 'db_type', '') == 'sqlserver' else 'public')).strip()
    ext = 'sql' if export_format in ['sql', 'sql_data', 'sql_schema', 'sql_all'] else export_format
    filename = f"{server.name}_{db_name}_{clean_schema}_{table_name}_{timestamp}.{ext}"

    export_entry = TableExport(
        task_id=task_id,
        server_id=str(server.id),
        database_name=str(db_name).strip(),
        schema_name=clean_schema,
        table_name=str(table_name).strip(),
        export_format=str(export_format).strip(),
        filename=filename
    )
    db.session.add(export_entry)
    db.session.commit()
    db.session.refresh(export_entry)

    # Dispara a tarefa do Celery
    from app.tasks import perform_export
    perform_export.apply_async(
        args=[task_id, app.root_path],
        task_id=task_id,
        queue='queue_maintenance'
    )
    return export_entry

def reset_stuck_tasks():
    """
    Reseta tarefas que ficaram presas com status 'Running' ou 'Backing up' 
    devido a falhas abruptas (ex: reinício do container), liberando a concorrência.
    """
    count = 0
    
    # Reseta Backups travados
    stuck_backups = Backup.query.filter(Backup.status.in_(['Running', 'Backing up'])).all()
    for b in stuck_backups:
        b.status = 'Failed'
        b.error_details = 'Tarefa interrompida abruptamente (Reset manual).'
        b.finished_at = dt.utcnow()
        count += 1
        
    # Reseta Restores travados
    stuck_restores = Restore.query.filter(Restore.status == 'Running').all()
    for r in stuck_restores:
        r.status = 'Failed'
        r.error_details = 'Tarefa interrompida abruptamente (Reset manual).'
        r.finished_at = dt.utcnow()
        count += 1
        
    # Reseta Migrações travadas
    stuck_migrations = Migration.query.filter(Migration.status.in_(['Running', 'Backing up', 'Restoring'])).all()
    for m in stuck_migrations:
        m.status = 'Failed'
        m.error_details = 'Tarefa interrompida abruptamente (Reset manual).'
        m.finished_at = dt.utcnow()
        count += 1
        
    # Reseta Explorers travados
    stuck_explorers = BackupExplorer.query.filter(BackupExplorer.status.in_(['Pending', 'Restoring'])).all()
    for e in stuck_explorers:
        e.status = 'Failed'
        e.error_details = 'Sessão interrompida abruptamente (Reset manual).'
        count += 1

    # Limpa todos os locks distribuídos residuais no Redis
    try:
        from app.services.lock_service import clear_all_task_locks
        clear_all_task_locks()
    except Exception as lock_err:
        print(f"Erro ao limpar locks do Redis em reset_stuck_tasks: {lock_err}", flush=True)

    db.session.commit()
    return count

def apply_masking(server_id, db_name, policy_id, log_callback=print):
    """Aplica as regras de mascaramento no banco de dados de destino."""
    if not policy_id:
        return

    policy = MaskingPolicy.query.get(policy_id)
    if not policy:
        log_callback(f"Aviso: Política de mascaramento ID {policy_id} não encontrada.")
        return

    log_callback(f"\n--- INICIANDO MASCARAMENTO DE DADOS (Política: {policy.name}) ---")
    
    # Agrupa regras por tabela para otimizar o log e a lógica
    rules_by_table = {}
    for rule in policy.rules:
        if rule.table_name not in rules_by_table:
            rules_by_table[rule.table_name] = []
        rules_by_table[rule.table_name].append(rule)

    server = Server.query.get(server_id)
    
    # Failsafe de segurança: Bloqueia execução em Produção
    if server.environment == 'Production':
        log_callback(f"SEGURANÇA CRÍTICA: Tentativa de mascaramento abortada. O servidor '{server.name}' está classificado como Produção.")
        return

    conn_string = f"host='{server.host}' port='{server.port}' dbname='{db_name}' user='{server.username}' password='{server.get_password()}'"

    try:
        with psycopg.connect(conn_string, connect_timeout=10) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                for table, rules in rules_by_table.items():
                    log_callback(f"Mascarando tabela: {table}")
                    
                    for rule in rules:
                        col_name = rule.column_name
                        method = rule.method
                        params = json.loads(rule.params) if rule.params else {}
                        
                        sql = None

                        if method == 'fixed_value':
                            val = params.get('value', 'MASKED')
                            sql = psycopg.sql.SQL("UPDATE {} SET {} = %s").format(
                                psycopg.sql.Identifier(table), psycopg.sql.Identifier(col_name))
                            cur.execute(sql, (val,))
                            sql = None # avoid re-execution below
                        elif method == 'nullify':
                            sql = psycopg.sql.SQL("UPDATE {} SET {} = NULL").format(
                                psycopg.sql.Identifier(table), psycopg.sql.Identifier(col_name))
                        elif method == 'fake_name':
                            sql = psycopg.sql.SQL("UPDATE {} SET {} = 'User ' || md5(random()::text)").format(
                                psycopg.sql.Identifier(table), psycopg.sql.Identifier(col_name))
                        elif method == 'pattern_replace':
                            pattern = params.get('pattern', 'user_{id}')
                            # Substitui {id} por id::text (assumindo coluna id)
                            tbl_id = table.replace('"', '""')
                            col_id = col_name.replace('"', '""')
                            safe_pattern = pattern.replace("'", "''").replace("{id}", "' || id::text || '")
                            sql = f'UPDATE "{tbl_id}" SET "{col_id}" = \'{safe_pattern}\''
                        elif method == 'random_numeric':
                            sql = psycopg.sql.SQL("UPDATE {} SET {} = (random() * 100000)::int").format(
                                psycopg.sql.Identifier(table), psycopg.sql.Identifier(col_name))
                        
                        if sql:
                            cur.execute(sql)
                            log_callback(f" - Coluna {col_name}: {method} aplicado.")
    except Exception as e:
        log_callback(f"Erro crítico ao aplicar mascaramento: {e}")

def check_predictive_analysis(db_uri, encryption_key, instance_path):
    """
    Tarefa agendada para rodar a análise preditiva e alertar se houver perigo.
    """
    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = db_uri
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['ENCRYPTION_KEY'] = encryption_key
    
    db.init_app(app)
    with app.app_context():
        # 1. Coleta dados
        start_date = dt.utcnow() - timedelta(days=60)
        backups = Backup.query.filter(Backup.created_at >= start_date, Backup.status == 'Success').order_by(Backup.created_at.asc()).all()
        
        if not backups: return

        csv_data = ["Data,Servidor,Banco,TamanhoMB"]
        for b in backups:
            size_mb = round((b.size_bytes or 0) / (1024 * 1024), 2)
            csv_data.append(f"{b.created_at.strftime('%Y-%m-%d')},{b.server.name if b.server else 'N/A'},{b.database_name},{size_mb}")
        
        context_text = "\n".join(csv_data)

        # 2. Configura IA
        primary_provider = get_config('ai_provider', 'gemini')
        client = None
        
        # Lógica simplificada de cliente (similar ao routes.py)
        if primary_provider == 'azure' and AzureOpenAI:
            api_key = get_config('azure_api_key', os.environ.get('AZURE_OPENAI_API_KEY'))
            endpoint = get_config('azure_endpoint', os.environ.get('AZURE_OPENAI_ENDPOINT'))
            if endpoint: endpoint = endpoint.split('/openai')[0].strip('/')
            try: client = AzureOpenAI(api_key=api_key, api_version="2024-02-15-preview", azure_endpoint=endpoint)
            except: pass
        elif genai:
            api_key = get_config('gemini_api_key', os.environ.get('GEMINI_API_KEY'))
            try: client = genai.Client(api_key=api_key)
            except: pass
            
        if not client: return

        prompt = f"""
        Analise os metadados de backup abaixo (CSV) procurando por anomalias graves de segurança (Ransomware) ou falhas críticas.
        
        DADOS:
        {context_text}

        INSTRUÇÃO:
        Se você detectar variações bruscas de tamanho (ex: aumento > 100% ou queda > 50% repentina) que indiquem criptografia por ransomware ou corrupção, inicie sua resposta EXATAMENTE com a string "**[ALERTA]**".
        Caso contrário, inicie com "Normal".
        
        Se houver alerta, explique brevemente o motivo.
        """

        try:
            analysis_text = ""
            if primary_provider == 'azure':
                deployment = get_config('azure_deployment', os.environ.get('AZURE_OPENAI_DEPLOYMENT'))
                response = client.chat.completions.create(model=deployment, messages=[{"role": "user", "content": prompt}])
                analysis_text = response.choices[0].message.content
            else:
                response = client.models.generate_content(model='gemini-2.0-flash', contents=prompt)
                analysis_text = response.text

            # 3. Verifica Alerta
            if "**[ALERTA]**" in analysis_text or "[ALERTA]" in analysis_text:
                # Remove a tag para a mensagem ficar limpa
                clean_msg = analysis_text.replace("**[ALERTA]**", "").replace("[ALERTA]", "").strip()
                send_generic_notification(
                    title="⚠️ ALERTA DE SEGURANÇA: Anomalia em Backups",
                    message=f"A IA detectou um padrão suspeito nos backups recentes:\n\n{clean_msg}",
                    color="dc3545"
                )
                print("Alerta de anomalia enviado para o Teams.")
            else:
                print("Análise preditiva automática: Tudo normal.")

        except Exception as e:
            print(f"Erro na análise preditiva automática: {e}")
