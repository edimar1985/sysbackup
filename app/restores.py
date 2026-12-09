import os
import json
import re
import datetime
from flask import Blueprint, jsonify, request, current_app, render_template, send_from_directory
from flask_login import login_required, current_user
from app.models import db, Restore, Backup, Server, Log, AuditLog
from app import services
from app.routes.dashboard import format_datetime
from app.utils import get_local_datetime
from app.config_utils import get_config

restores_bp = Blueprint('restores', __name__)

@restores_bp.route('/api/pitr_timeline', methods=['GET'])
@login_required
def pitr_timeline():
    """Retorna a linha do tempo do PITR com backup base, pacotes WAL validados e o ponto máximo seguro."""
    backup_path = request.args.get('backup_path')
    server_id = request.args.get('server_id')
    
    base_backup = None
    if backup_path:
        filename = os.path.basename(backup_path)
        base_backup = Backup.query.filter_by(filename=filename).first()
        if not base_backup:
            base_backup = Backup.query.filter(Backup.filename.endswith(filename)).first()

    target_server_id = base_backup.server_id if base_backup else server_id

    if not target_server_id:
        return jsonify({'status': 'error', 'message': 'Nenhum servidor ou backup selecionado.'}), 400

    # Busca o backup base físico mais recente para esse servidor se não informado
    if not base_backup:
        base_backup = Backup.query.filter(
            Backup.server_id == target_server_id,
            Backup.status == 'Success',
            Backup.mode.in_(['physical', 'full'])
        ).order_by(Backup.created_at.desc()).first()

    base_time = base_backup.created_at if base_backup else None
    
    # Busca pacotes de WAL para esse servidor
    wal_query = Backup.query.filter(
        Backup.server_id == target_server_id,
        Backup.mode == 'wal',
        Backup.status == 'Success'
    )
    if base_time:
        wal_query = wal_query.filter(Backup.created_at >= (base_time - datetime.timedelta(hours=1)))

    wal_backups = wal_query.order_by(Backup.created_at.asc()).all()

    last_wal = wal_backups[-1] if wal_backups else None
    max_safe_time = last_wal.created_at if last_wal else base_time

    base_time_local = get_local_datetime(base_time) if base_time else None
    max_safe_local = get_local_datetime(max_safe_time) if max_safe_time else None

    wal_list = []
    for w in wal_backups:
        w_local = get_local_datetime(w.created_at)
        created_str = w_local.strftime('%Y-%m-%d %H:%M:%S') if w_local else w.created_at.strftime('%Y-%m-%d %H:%M:%S')
        iso_str = w_local.strftime('%Y-%m-%dT%H:%M:%S') if w_local else w.created_at.strftime('%Y-%m-%dT%H:%M:%S')
        wal_list.append({
            'id': w.id,
            'filename': w.filename,
            'created_at': created_str,
            'iso_time': iso_str,
            'size_mb': f"{(w.size_bytes / (1024*1024)):.2f} MB" if w.size_bytes else "N/A"
        })

    return jsonify({
        'status': 'success',
        'has_base': bool(base_backup),
        'base_backup_filename': base_backup.filename if base_backup else None,
        'base_time': base_time_local.strftime('%Y-%m-%d %H:%M:%S') if base_time_local else None,
        'max_safe_time': max_safe_local.strftime('%Y-%m-%d %H:%M:%S') if max_safe_local else None,
        'max_safe_iso': max_safe_local.strftime('%Y-%m-%dT%H:%M:%S') if max_safe_local else None,
        'wal_count': len(wal_backups),
        'wal_list': wal_list
    })

@restores_bp.route('/api/recommended_wals', methods=['GET'])
@login_required
def recommended_wals():
    base_backup_path = request.args.get('base_backup_path')
    target_time_str = request.args.get('target_time')
    
    if not base_backup_path:
        return jsonify([])

    filename = os.path.basename(base_backup_path)
    base_backup = Backup.query.filter_by(filename=filename).first()
    
    if not base_backup:
        return jsonify([])
        
    query = Backup.query.filter(
        Backup.server_id == base_backup.server_id,
        Backup.mode.in_(['wal', 'files', 'directory', 'Files', 'Directory', 'Diretório']),
        Backup.status == 'Success',
        Backup.created_at >= base_backup.created_at
    )
    
    wals = query.order_by(Backup.created_at.asc()).all()
    
    target_dt = None
    if target_time_str:
        try:
            target_dt = datetime.datetime.strptime(target_time_str.replace('T', ' '), '%Y-%m-%d %H:%M:%S')
        except ValueError:
            try:
                target_dt = datetime.datetime.strptime(target_time_str.replace('T', ' '), '%Y-%m-%d %H:%M')
            except:
                pass
        if target_dt:
            # O target_time_str veio da interface no fuso local (America/Sao_Paulo).
            # Converte para naive UTC para comparação coerente com Backup.created_at no banco.
            try:
                from zoneinfo import ZoneInfo
            except ImportError:
                from dateutil.tz import gettz as ZoneInfo
            tz_name = get_config('system_timezone', 'America/Sao_Paulo')
            target_dt = target_dt.replace(tzinfo=ZoneInfo(tz_name)).astimezone(datetime.timezone.utc).replace(tzinfo=None)
                
    results = []
    for w in wals:
        # Check if this WAL is relevant (created before or close to target_time)
        # If no target_time, return all
        is_recommended = False
        if target_dt and w.created_at >= target_dt:
            is_recommended = True # It contains data up to target_dt
            
        results.append({
            'id': w.id,
            'filename': w.filename,
            'created_at': format_datetime(w.created_at),
            'size_mb': f"{(w.size_bytes / (1024*1024)):.2f} MB" if w.size_bytes else "N/A",
            'server_name': w.server.name if w.server else 'Local',
            'database_name': w.database_name,
            'is_recommended': is_recommended,
            'raw_created_at': w.created_at.timestamp()
        })
        
    # Sort so the recommended ones (closest to target_dt) appear first, but generally keep chronological order
    return jsonify(results)


@restores_bp.route('/start_restore', methods=['POST'])
@login_required
def start_restore():
    form_data = request.form
    server_id = form_data.get('server_destino') or None
    new_db_name = form_data.get('new_db_name')
    db_owner = form_data.get('db_owner') or 'postgres'
    backup_path = form_data.get('backup_path') # Agora vem do navegador de arquivos
    parallelism = form_data.get('parallelism', 1)
    server_version = form_data.get('server_version') or None
    target_time = form_data.get('target_time') or None
    target_action = form_data.get('target_action') or 'promote'
    client_offset = form_data.get('client_timezone_offset')
    masking_enabled = form_data.get('masking_enabled') == 'on'
    restic_snapshot_id = form_data.get('restic_snapshot_id')
    pitr_source_server_id = form_data.get('pitr_source_server_id')
    pitr_source_db_name = form_data.get('pitr_source_db_name')
    restore_mode = form_data.get('restore_mode', 'clean')
    move_files_json = form_data.get('move_files_json')
    move_files = json.loads(move_files_json) if move_files_json else None
    destination_mode = form_data.get('restore_destination_mode', 'remote')  # 'remote' ou 'local'
    is_local_container = destination_mode == 'local'
    wal_backup_id = form_data.get('wal_backup_id') or None
    skip_base_extraction = form_data.get('skip_base_extraction') == 'true'
    custom_wal_path = form_data.get('custom_wal_path') or None
    schemas_only = form_data.get('schemas_only') == 'on'
    schemas = form_data.get('schemas') if schemas_only else None

    backup_obj = None
    if backup_path:
        filename = os.path.basename(backup_path)
        backup_obj = Backup.query.filter_by(filename=filename).first()
        if not backup_obj:
            backup_obj = Backup.query.filter(Backup.filename.endswith(filename)).first()

    is_physical = False
    if backup_obj:
        if (backup_obj.mode in ['physical', 'wal'] or 
            backup_obj.backup_format in ['physical', 'tar', 'pg_basebackup', 'directory'] or
            backup_obj.database_name in ['ALL', 'FULL_CLUSTER', 'cluster']):
            is_physical = True
    
    if not is_physical and backup_path:
        b_path_upper = backup_path.upper()
        if any(keyword in b_path_upper for keyword in ['FULL_CLUSTER', 'PHYSICAL', 'PG_BASEBACKUP', 'BASE.TAR', 'PG_WAL', 'CLUSTER', 'WAL']):
            is_physical = True
        elif backup_path.lower().endswith(('.zip', '.tar', '.tgz', '.tar.gz')):
            from app.config_utils import get_config
            base_backup_dir = get_config('local_backup_path', '/app/backups')
            full_abs_path = os.path.join(base_backup_dir, backup_path)
            if not os.path.exists(full_abs_path):
                full_abs_path = backup_path
            if os.path.exists(full_abs_path):
                if full_abs_path.lower().endswith('.zip'):
                    try:
                        import zipfile
                        with zipfile.ZipFile(full_abs_path, 'r') as zf:
                            names = zf.namelist()
                            if any(n.endswith(('base.tar', 'base.tar.gz', 'backup_manifest', 'pg_wal.tar')) for n in names):
                                is_physical = True
                    except Exception:
                        pass
                elif full_abs_path.lower().endswith(('.tar', '.tgz', '.tar.gz')):
                    try:
                        import tarfile
                        with tarfile.open(full_abs_path, 'r') as tf:
                            names = tf.getnames()
                            if any(n.endswith(('base.tar', 'base.tar.gz', 'backup_manifest', 'pg_wal.tar')) for n in names):
                                is_physical = True
                    except Exception:
                        pass

    # Se for físico, o nome do banco e owner não importam (o cluster inteiro é restaurado)
    if is_physical:
        if not new_db_name:
            new_db_name = 'ALL'
        if not db_owner:
            db_owner = 'postgres'
        
    # Validação: modo remoto exige servidor; modo local exige apenas backup_path
    if is_local_container:
        if not is_physical and not new_db_name:
            return jsonify({'status': 'error', 'message': 'Informe o nome do banco de dados de destino.'}), 400
        if not backup_path and not restic_snapshot_id:
            return jsonify({'status': 'error', 'message': 'Selecione um arquivo de backup para o restore local.'}), 400
    else:
        if not server_id and (not backup_path and not restic_snapshot_id and not (pitr_source_server_id and pitr_source_db_name)):
            return jsonify({'status': 'error', 'message': 'Servidor de destino é obrigatório.'}), 400
        if not is_physical and not all([new_db_name, db_owner]):
            return jsonify({'status': 'error', 'message': 'Para restores lógicos, informe o Novo Banco e o Proprietário (Owner).'}), 400

    backup_id = backup_obj.id if backup_obj else None
    # Validação PITR: Target Time >= Backup Time
    if target_time:
        try:
            # O input datetime-local envia 'YYYY-MM-DDTHH:MM:SS' ou 'YYYY-MM-DDTHH:MM'
            try:
                target_dt = datetime.datetime.strptime(target_time, '%Y-%m-%dT%H:%M:%S')
            except ValueError:
                target_dt = datetime.datetime.strptime(target_time, '%Y-%m-%dT%H:%M')
            
            # Se o offset do cliente foi enviado, converte para UTC
            if client_offset:
                # getTimezoneOffset retorna minutos positivos se estiver atrás do UTC (ex: Brasil = 180)
                # Adicionamos esses minutos para chegar no horário UTC
                target_dt = target_dt + datetime.timedelta(minutes=int(client_offset))
                # Atualiza a string target_time para o formato UTC explícito que o Postgres entende
                target_time = target_dt.strftime('%Y-%m-%d %H:%M:%S+00')
            
            backup_dt = None

            if backup_path:
                filename = os.path.basename(backup_path)
                # 1. Tenta buscar metadados no banco
                backup = Backup.query.filter_by(filename=filename).first()
                if backup:
                    backup_dt = backup.created_at
                    backup_id = backup.id
                else:
                    # 2. Fallback: Tenta extrair timestamp do nome do arquivo (ex: ..._20231027-153000)
                    match = re.search(r'_(\d{8}-\d{6})', filename)
                    if match:
                        backup_dt = datetime.datetime.strptime(match.group(1), '%Y%m%d-%H%M%S')
            
            if backup_dt and target_dt < backup_dt:
                return jsonify({
                    'status': 'error', 
                    'message': f'Erro PITR: O Target Time ({target_dt}) não pode ser anterior à data do backup ({backup_dt}).'
                }), 400
            

        except ValueError:
            return jsonify({'status': 'error', 'message': 'Formato de data inválido para Target Time.'}), 400
        except Exception as e:
            current_app.logger.warning(f"Erro na validação PITR: {e}")
    else:
        # Se não tem target_time, ainda tentamos achar o ID do backup para permitir restore da nuvem (se não for restic)
        if backup_path:
            filename = os.path.basename(backup_path)
            backup = Backup.query.filter_by(filename=filename).first()
            if backup: backup_id = backup.id

    # Validação de Compatibilidade de Tipos (Cross-DB Protection) - apenas modo remoto
    if server_id and not is_local_container:
        dest_server = Server.query.get(server_id)
        src_type = None
        
        if backup_id:
            source_backup = Backup.query.get(backup_id)
            if source_backup and source_backup.server:
                src_type = getattr(source_backup.server, 'db_type', 'postgres')
        elif pitr_source_server_id:
            src_server = Server.query.get(pitr_source_server_id)
            if src_server:
                src_type = getattr(src_server, 'db_type', 'postgres')
        
        if dest_server and src_type:
            dest_type = getattr(dest_server, 'db_type', 'postgres')
            # Normaliza mysql/mariadb como compatíveis
            norm_src = 'mysql' if src_type in ['mysql', 'mariadb'] else src_type
            norm_dest = 'mysql' if dest_type in ['mysql', 'mariadb'] else dest_type
            
            if norm_src != norm_dest:
                return jsonify({
                    'status': 'error', 
                    'message': f'Bloqueio de Segurança: Incompatibilidade de tipos. Origem ({src_type}) vs Destino ({dest_type}).'
                }), 400

    try:
        new_restore = services.run_restore_task(current_app._get_current_object(), server_id, new_db_name, db_owner, backup_path=backup_path, parallelism=int(parallelism), server_version=server_version, target_time=target_time, target_action=target_action, masking_enabled=masking_enabled, backup_id=backup_id, restic_snapshot_id=restic_snapshot_id, source_server_id=pitr_source_server_id, source_db_name=pitr_source_db_name, restore_mode=restore_mode, move_files=move_files, wal_backup_id=wal_backup_id, skip_base_extraction=skip_base_extraction, custom_wal_path=custom_wal_path, schemas=schemas)

        if not new_restore:
            return jsonify({'status': 'error', 'message': 'Falha ao iniciar a tarefa de restore.'}), 500
        
        return jsonify({'status': 'success', 'message': 'Processo de restore iniciado.', 'restore_details': new_restore.to_dict()})
    except Exception as e:
        current_app.logger.error(f"Erro interno ao iniciar restore: {e}")
        return jsonify({'status': 'error', 'message': f'Erro interno do servidor: {str(e)}'}), 500

@restores_bp.route('/retry_restore/<int:restore_id>', methods=['POST'])
@login_required
def retry_restore(restore_id):
    """Retenta uma tarefa de restore que falhou."""
    restore = Restore.query.get_or_404(restore_id)
    if restore.status != 'Failed':
        return jsonify({'status': 'error', 'message': 'Só é possível retentar restores que falharam.'}), 400

    app = current_app._get_current_object()
    new_restore = services.run_restore_task(
        app,
        restore.server_id,
        restore.new_db_name,
        restore.db_owner,
        backup_path=restore.source_filename # Assuming source_filename stores the path
    )

    if not new_restore:
        return jsonify({'status': 'error', 'message': 'Falha ao iniciar a tarefa de restore.'}), 500

    return jsonify({
        'status': 'success',
        'message': 'Processo de restore retentado com sucesso.',
        'restore_details': new_restore.to_dict()
    })

@restores_bp.route('/cancel_restore/<int:restore_id>', methods=['POST'])
@login_required
def cancel_restore(restore_id):
    """Cancela uma tarefa de restore em execução."""
    restore = Restore.query.get_or_404(restore_id)
    if restore.status not in ['Running', 'Pending', 'Restoring']:
        return jsonify({'status': 'error', 'message': 'Apenas restores em execução podem ser cancelados.'}), 400

    from app.celery_app import celery
    
    if restore.task_id:
        try:
            celery.control.revoke(restore.task_id, terminate=True, signal='SIGKILL')
        except Exception as e:
            current_app.logger.error(f"Erro ao revogar task do Celery: {e}")
            
    restore.status = 'Cancelled'
    restore.error_details = 'Cancelado pelo usuário.'
    db.session.commit()
    
    return jsonify({'status': 'success', 'message': 'Restore cancelado com sucesso.'})


@restores_bp.route('/restore_details/<int:restore_id>')
@login_required
def restore_details(restore_id):
    """Exibe os detalhes e o log completo de um restore."""
    restore = Restore.query.get_or_404(restore_id)
    log_content = None
    
    if restore.destination_path and restore.log_file:
        log_filepath = os.path.join(restore.destination_path, restore.log_file)
        try:
            with open(log_filepath, 'r', encoding='utf-8') as f:
                log_content = f.read()
        except FileNotFoundError:
            pass

    if not log_content:
        db_logs = Log.query.filter_by(task_id=restore.task_id).order_by(Log.timestamp).all()
        if db_logs:
            log_content = f"Logs recuperados do banco de dados (Task ID: {restore.task_id}):\n\n"
            for log in db_logs:
                log_content += f"[{log.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] [{log.level}] {log.message}\n"
        elif restore.error_details:
            log_content = f"DETALHES DO ERRO REGISTRADO:\n\n{restore.error_details}"
        else:
            log_content = "Nenhum registro de log encontrado para esta tarefa."

    return render_template('restore_details.html', restore=restore, backup=restore, log_content=log_content)

@restores_bp.route('/api/restore/<int:restore_id>/status')
@login_required
def api_restore_status(restore_id):
    """Retorna o status, duração, porcentagem e logs atuais de um restore em tempo real."""
    restore = Restore.query.get_or_404(restore_id)
    log_content = "Arquivo de log não encontrado ou vazio."
    
    if restore.destination_path and restore.log_file:
        log_filepath = os.path.join(restore.destination_path, restore.log_file)
        try:
            with open(log_filepath, 'r', encoding='utf-8') as f:
                log_content = f.read()
        except FileNotFoundError:
            db_logs = Log.query.filter_by(task_id=restore.task_id).order_by(Log.timestamp).all()
            if db_logs:
                log_content = f"AVISO: Arquivo de log físico não encontrado em '{log_filepath}'.\n"
                log_content += "Exibindo logs recuperados do banco de dados (tabela Logs):\n\n"
                for log in db_logs:
                    log_content += f"[{log.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] [{log.level}] {log.message}\n"
            else:
                log_content = f"Erro: Arquivo de log '{log_filepath}' não foi encontrado no servidor."
    else:
        db_logs = Log.query.filter_by(task_id=restore.task_id).order_by(Log.timestamp).all()
        if db_logs:
            log_content = "Exibindo logs recuperados do banco de dados (tabela Logs):\n\n"
            for log in db_logs:
                log_content += f"[{log.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] [{log.level}] {log.message}\n"

    return jsonify({
        'status': restore.status,
        'created_at': restore.created_at.strftime('%d/%m/%Y %H:%M:%S') if restore.created_at else 'N/A',
        'duration': restore.duration or 'N/A',
        'percentage': restore.percentage,
        'log_content': log_content
    })

def _inspect_live_postgres_via_tcp(host, port, username, password, dbname):
    """Coleta metadados e status em tempo real de uma instância PostgreSQL aberta via TCP (psycopg)."""
    import psycopg

    conn_str = f"host={host} port={port} dbname={dbname} user={username} password={password} connect_timeout=10"
    with psycopg.connect(conn_str) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    version(),
                    pg_is_in_recovery(),
                    to_char(pg_postmaster_start_time() AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI:SS'),
                    to_char(current_timestamp AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI:SS'),
                    CASE WHEN pg_is_in_recovery()
                         THEN COALESCE(pg_last_wal_replay_lsn()::text, 'N/A')
                         ELSE COALESCE(pg_current_wal_lsn()::text, 'N/A')
                    END,
                    COALESCE(to_char(pg_last_xact_replay_timestamp() AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI:SS'), '')
            """)
            row = cur.fetchone()
            pg_version = row[0]
            in_recovery = bool(row[1])
            start_time = row[2]
            curr_time = row[3]
            lsn = row[4]
            last_xact = row[5] or None

            cur.execute("""
                SELECT datname, pg_size_pretty(pg_database_size(datname)), pg_database_size(datname)
                FROM pg_database
                WHERE datistemplate = false
                ORDER BY datname;
            """)
            databases = [
                {'name': r[0], 'size': r[1], 'size_bytes': int(r[2] or 0)}
                for r in cur.fetchall()
            ]

            cur.execute("""
                SELECT oid::text, spcname, COALESCE(pg_tablespace_location(oid), '(padrão PGDATA)')
                FROM pg_tablespace
                ORDER BY oid;
            """)
            tablespaces = [
                {'oid': r[0], 'name': r[1], 'location': r[2]}
                for r in cur.fetchall()
            ]

    return {
        'connection_method': 'tcp',
        'host': host,
        'port': port,
        'database_checked': dbname,
        'version': pg_version,
        'in_recovery': in_recovery,
        'state_label': 'Em Recuperação (Somente Leitura)' if in_recovery else 'Promovido (Leitura/Escrita)',
        'postmaster_start_time': start_time,
        'current_timestamp': curr_time,
        'lsn': lsn,
        'last_xact_replay_timestamp': last_xact,
        'databases': databases,
        'total_databases': len(databases),
        'tablespaces': tablespaces,
    }


def _inspect_live_postgres_via_ssh(server, dbname):
    """Fallback via SSH + sudo -u postgres psql (útil após restore físico que sobrescreveu pg_hba/senhas)."""
    import paramiko
    import shlex
    from io import StringIO

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    pkey = None
    ssh_key_content = server.get_ssh_key()
    if ssh_key_content:
        for key_cls in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey]:
            try:
                pkey = key_cls.from_private_key(StringIO(ssh_key_content))
                break
            except Exception:
                continue

    client.connect(
        server.host,
        port=server.ssh_port or 22,
        username=server.ssh_user,
        password=server.get_ssh_password(),
        pkey=pkey,
        timeout=15,
    )
    try:
        def _run_psql(sql):
            q_db = shlex.quote(dbname)
            q_sql = shlex.quote(sql)
            cmd = f"sudo -u postgres psql -d {q_db} -t -A -F '|' -c {q_sql}"
            _, stdout, stderr = client.exec_command(cmd, timeout=20)
            rc = stdout.channel.recv_exit_status()
            out = stdout.read().decode('utf-8', errors='ignore').strip()
            err = stderr.read().decode('utf-8', errors='ignore').strip()
            if rc != 0:
                raise RuntimeError(err or f"psql retornou código {rc}")
            return out

        meta_out = _run_psql(
            "SELECT version(), pg_is_in_recovery(), "
            "to_char(pg_postmaster_start_time() AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI:SS'), "
            "to_char(current_timestamp AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI:SS'), "
            "CASE WHEN pg_is_in_recovery() THEN COALESCE(pg_last_wal_replay_lsn()::text, 'N/A') "
            "ELSE COALESCE(pg_current_wal_lsn()::text, 'N/A') END, "
            "COALESCE(to_char(pg_last_xact_replay_timestamp() AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI:SS'), '');"
        )
        parts = meta_out.splitlines()[0].split('|')
        pg_version = parts[0] if len(parts) > 0 else 'N/A'
        in_recovery = (parts[1].strip().lower() in ('t', 'true')) if len(parts) > 1 else False
        start_time = parts[2] if len(parts) > 2 else 'N/A'
        curr_time = parts[3] if len(parts) > 3 else 'N/A'
        lsn = parts[4] if len(parts) > 4 else 'N/A'
        last_xact = (parts[5].strip() or None) if len(parts) > 5 else None

        dbs_out = _run_psql(
            "SELECT datname, pg_size_pretty(pg_database_size(datname)), pg_database_size(datname) "
            "FROM pg_database WHERE datistemplate = false ORDER BY datname;"
        )
        databases = []
        for line in dbs_out.splitlines():
            cols = line.split('|')
            if len(cols) >= 3 and cols[0].strip():
                databases.append({
                    'name': cols[0].strip(),
                    'size': cols[1].strip(),
                    'size_bytes': int(cols[2].strip() or 0),
                })

        ts_out = _run_psql(
            "SELECT oid::text, spcname, COALESCE(pg_tablespace_location(oid), '(padrão PGDATA)') "
            "FROM pg_tablespace ORDER BY oid;"
        )
        tablespaces = []
        for line in ts_out.splitlines():
            cols = line.split('|')
            if len(cols) >= 3 and cols[0].strip():
                tablespaces.append({
                    'oid': cols[0].strip(),
                    'name': cols[1].strip(),
                    'location': cols[2].strip() or '(padrão PGDATA)',
                })

        return {
            'connection_method': 'ssh_psql',
            'host': server.host,
            'port': server.port or 5432,
            'database_checked': dbname,
            'version': pg_version,
            'in_recovery': in_recovery,
            'state_label': 'Em Recuperação (Somente Leitura)' if in_recovery else 'Promovido (Leitura/Escrita)',
            'postmaster_start_time': start_time,
            'current_timestamp': curr_time,
            'lsn': lsn,
            'last_xact_replay_timestamp': last_xact,
            'databases': databases,
            'total_databases': len(databases),
            'tablespaces': tablespaces,
        }
    finally:
        client.close()


def _inspect_live_postgres_for_restore(restore):
    """
    Conecta ao PostgreSQL de destino de um restore (via TCP direto ou fallback SSH psql)
    para validar que a instância está aberta e coletar seus metadados reais.
    """
    target_db = 'postgres'
    if restore.new_db_name and restore.new_db_name.upper() not in ('ALL', 'FULL_CLUSTER', 'CLUSTER'):
        target_db = restore.new_db_name

    server = restore.server
    tcp_error = None

    if server:
        if getattr(server, 'db_type', 'postgres') != 'postgres':
            raise RuntimeError(f"A validação automática do Postgres aberto é suportada apenas para servidores PostgreSQL (atual: {server.db_type}).")

        # Tenta primeiro conexão TCP direta (no banco específico e fallback em 'postgres')
        dbs_to_try = [target_db] if target_db == 'postgres' else [target_db, 'postgres']
        for db_cand in dbs_to_try:
            try:
                return _inspect_live_postgres_via_tcp(
                    server.host,
                    server.port or 5432,
                    server.username,
                    server.get_password(),
                    db_cand,
                )
            except Exception as e_tcp:
                tcp_error = e_tcp

        # Fallback via SSH (essencial quando restore físico substituiu pg_hba.conf / senhas da origem)
        if server.ssh_user:
            try:
                return _inspect_live_postgres_via_ssh(server, 'postgres')
            except Exception as e_ssh:
                raise RuntimeError(
                    f"Não foi possível conectar ao PostgreSQL de destino ({server.host}:{server.port}). "
                    f"Erro TCP: {tcp_error} | Erro SSH/psql: {e_ssh}"
                )

        raise RuntimeError(f"Não foi possível conectar ao PostgreSQL em {server.host}:{server.port}: {tcp_error}")

    if restore.ephemeral_host and restore.ephemeral_port:
        return _inspect_live_postgres_via_tcp(
            restore.ephemeral_host,
            restore.ephemeral_port,
            restore.ephemeral_user or 'postgres',
            restore.ephemeral_password or '',
            'postgres',
        )

    raise RuntimeError("Este restore não possui servidor de destino nem container efêmero associado para validação.")


def _parse_pg_log_timestamp_to_utc(line):
    """
    Extrai o timestamp de uma linha de log do PostgreSQL (ex: '2026-12-08 08:23:38.689 -03')
    e retorna (display_str, dt_utc_naive).
    """
    from datetime import timezone
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from dateutil.tz import gettz as ZoneInfo

    # Formato padrão PostgreSQL: 2026-12-08 08:23:38.689 -03 ou UTC ou BRT
    m = re.search(r'(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:\s*([+-]\d{2}(?::?\d{2})?|UTC|GMT|BRT|-03))?', line)
    if not m:
        return None, None

    base_str = m.group(1)
    tz_token = (m.group(2) or '').strip()
    try:
        dt_naive = datetime.datetime.strptime(base_str, '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None, None

    if tz_token in ('UTC', 'GMT', '+00', '+0000', '+00:00'):
        dt_aware = dt_naive.replace(tzinfo=timezone.utc)
    elif re.match(r'^[+-]\d{2}(:?\d{2})?$', tz_token):
        sign = 1 if tz_token[0] == '+' else -1
        digits = tz_token[1:].replace(':', '')
        hrs = int(digits[:2])
        mins = int(digits[2:4]) if len(digits) >= 4 else 0
        tz_obj = timezone(datetime.timedelta(hours=sign * hrs, minutes=sign * mins))
        dt_aware = dt_naive.replace(tzinfo=tz_obj)
    else:
        local_tz = ZoneInfo(get_config('system_timezone', 'America/Sao_Paulo'))
        dt_aware = dt_naive.replace(tzinfo=local_tz)

    dt_utc_naive = dt_aware.astimezone(timezone.utc).replace(tzinfo=None)
    local_tz = ZoneInfo(get_config('system_timezone', 'America/Sao_Paulo'))
    display_str = dt_aware.astimezone(local_tz).strftime('%d/%m/%Y %H:%M:%S')
    return display_str, dt_utc_naive


def _parse_pg_recovery_log_events(raw_log_text):
    """
    Analisa o log do PostgreSQL no destino e extrai a sequência cronológica dos
    marcos do recovery/PITR, contagem de WALs aplicados e o horário exato de
    finalização da aplicação dos WALs.
    """
    if not raw_log_text:
        return {
            'events': [],
            'wal_restored_count': 0,
            'first_wal': None,
            'last_wal': None,
            'recovery_started_at': None,
            'recovery_finished_at': None,
            'recovery_finished_at_utc': None,
            'recovery_phase_duration': None,
        }

    milestone_patterns = [
        ('Início do PostgreSQL', r'starting PostgreSQL'),
        ('Início do Recovery / PITR', r'starting (archive|point-in-time) recovery'),
        ('Backup Recovery Concluído', r'completed backup recovery with redo LSN'),
        ('Estado Consistente Alcançado', r'consistent recovery state reached at'),
        ('Pronto para Leitura (Read-Only)', r'database system is ready to accept read-only connections'),
        ('Parada do PITR / Target Atingido', r'recovery stopping (before|after|at)'),
        ('Redo / Aplicação de WALs Finalizada', r'redo done at'),
        ('Última Transação Aplicada', r'last completed transaction was at log time'),
        ('Nova Timeline Selecionada', r'selected new timeline ID'),
        ('Archive Recovery Completo', r'archive recovery complete'),
        ('Banco Aberto (Leitura/Escrita)', r'database system is ready to accept connections'),
        ('Alerta Tablespace', r'unexpected directory entry .* found in pg_tblspc'),
    ]

    wal_count = 0
    first_wal = None
    first_wal_ts = None
    last_wal = None
    last_wal_ts = None
    events = []
    seen_event_keys = set()

    recovery_start_utc = None
    recovery_start_disp = None
    # Prioridade para determinar o momento exato de fim da aplicação dos WALs:
    # 1) database system is ready to accept connections
    # 2) archive recovery complete
    # 3) redo done at
    # 4) consistent recovery state reached at
    finish_candidates = {}

    for raw_line in raw_log_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        m_wal = re.search(r'restored log file "([0-9A-Fa-f]{24})"', line)
        if m_wal:
            wal_name = m_wal.group(1)
            wal_count += 1
            disp_ts, dt_utc = _parse_pg_log_timestamp_to_utc(line)
            if first_wal is None:
                first_wal = wal_name
                first_wal_ts = disp_ts
                if recovery_start_utc is None and dt_utc is not None:
                    recovery_start_utc = dt_utc
                    recovery_start_disp = disp_ts
            last_wal = wal_name
            last_wal_ts = disp_ts
            continue

        for label, pat in milestone_patterns:
            if re.search(pat, line, re.IGNORECASE):
                disp_ts, dt_utc = _parse_pg_log_timestamp_to_utc(line)
                # Extrai somente a mensagem a partir de LOG:/WARNING:/DETAIL:
                m_msg = re.search(r'((?:LOG|WARNING|FATAL|DETAIL):\s*.+)$', line)
                clean_msg = m_msg.group(1).strip() if m_msg else line[-180:]
                ev_key = f"{disp_ts}|{clean_msg}"
                if ev_key in seen_event_keys:
                    break
                seen_event_keys.add(ev_key)

                events.append({
                    'timestamp': disp_ts or 'N/A',
                    'label': label,
                    'message': clean_msg,
                })

                if label in ('Início do PostgreSQL', 'Início do Recovery / PITR') and dt_utc is not None:
                    if recovery_start_utc is None:
                        recovery_start_utc = dt_utc
                        recovery_start_disp = disp_ts

                if dt_utc is not None:
                    if label == 'Banco Aberto (Leitura/Escrita)':
                        finish_candidates[1] = (disp_ts, dt_utc)
                    elif label == 'Archive Recovery Completo':
                        finish_candidates[2] = (disp_ts, dt_utc)
                    elif label == 'Redo / Aplicação de WALs Finalizada':
                        finish_candidates[3] = (disp_ts, dt_utc)
                    elif label == 'Estado Consistente Alcançado':
                        finish_candidates[4] = (disp_ts, dt_utc)
                break

    # Insere resumo dos WALs aplicados na sequência cronológica
    if wal_count > 0:
        wal_summary_ev = {
            'timestamp': f"{first_wal_ts or '?'} -> {last_wal_ts or '?'}",
            'label': 'Aplicação de WALs (Archive)',
            'message': f"{wal_count} arquivo(s) WAL restaurado(s) do archive ({first_wal} -> {last_wal})",
        }
        # Posiciona logo após o início do recovery (ou no início da lista)
        insert_idx = 0
        for i, ev in enumerate(events):
            if ev['label'] in ('Início do PostgreSQL', 'Início do Recovery / PITR'):
                insert_idx = i + 1
        events.insert(insert_idx, wal_summary_ev)

    recovery_finish_disp = None
    recovery_finish_utc = None
    for prio in (1, 2, 3, 4):
        if prio in finish_candidates:
            recovery_finish_disp, recovery_finish_utc = finish_candidates[prio]
            break

    phase_duration = None
    if recovery_start_utc and recovery_finish_utc and recovery_finish_utc >= recovery_start_utc:
        phase_duration = str(recovery_finish_utc - recovery_start_utc).split('.')[0]

    return {
        'events': events[-40:],  # mantém até 40 marcos mais recentes (evita logs gigantes)
        'wal_restored_count': wal_count,
        'first_wal': first_wal,
        'last_wal': last_wal,
        'recovery_started_at': recovery_start_disp,
        'recovery_finished_at': recovery_finish_disp,
        'recovery_finished_at_utc': recovery_finish_utc,
        'recovery_phase_duration': phase_duration,
    }


def _collect_remote_pg_recovery_events(server):
    """Coleta via SSH os logs do PostgreSQL de destino para extrair a sequência de eventos do recovery/WAL."""
    if not server or not server.ssh_user:
        return _parse_pg_recovery_log_events("")

    import paramiko
    import shlex
    from io import StringIO

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    pkey = None
    ssh_key_content = server.get_ssh_key()
    if ssh_key_content:
        for key_cls in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey]:
            try:
                pkey = key_cls.from_private_key(StringIO(ssh_key_content))
                break
            except Exception:
                continue

    try:
        client.connect(
            server.host,
            port=server.ssh_port or 22,
            username=server.ssh_user,
            password=server.get_ssh_password(),
            pkey=pkey,
            timeout=15,
        )
        remote_data_dir = (server.remote_path or '/var/lib/postgresql').rstrip('/')
        q_log_dir = shlex.quote(f"{remote_data_dir}/log")
        # Filtra no servidor remoto apenas as linhas de marcos do recovery + contagem de WALs
        # (evita trafegar dezenas de milhares de linhas repetitivas pela rede)
        filter_regex = (
            'starting PostgreSQL|starting archive recovery|starting point-in-time recovery|'
            'restored log file "|completed backup recovery|consistent recovery state reached|'
            'ready to accept read-only connections|recovery stopping|redo done at|'
            'last completed transaction was at log time|selected new timeline ID|'
            'archive recovery complete|ready to accept connections|unexpected directory entry'
        )
        cmd = (
            f"sudo bash -c '"
            f"PG_SERVICE=$(systemctl list-units --type=service --all | grep -Eo \"postgresql(-[0-9]+)?\\.service\" | head -n 1); "
            f"if [ -d {q_log_dir} ]; then "
            f"  LOG_FILES=$(ls -tr {q_log_dir}/*.log {q_log_dir}/postgresql* 2>/dev/null | tail -n 3); "
            f"  if [ -n \"$LOG_FILES\" ]; then grep -hE {shlex.quote(filter_regex)} $LOG_FILES 2>/dev/null; fi; "
            f"fi; "
            f"if [ -n \"$PG_SERVICE\" ]; then "
            f"  journalctl -u \"$PG_SERVICE\" --no-pager -n 4000 2>/dev/null | grep -E {shlex.quote(filter_regex)}; "
            f"fi'"
        )
        _, stdout, _ = client.exec_command(cmd, timeout=30)
        raw_text = stdout.read().decode('utf-8', errors='ignore')
        return _parse_pg_recovery_log_events(raw_text)
    except Exception as e:
        current_app.logger.warning(f"Aviso ao coletar sequência de eventos do log remoto ({server.host}): {e}")
        return _parse_pg_recovery_log_events("")
    finally:
        try:
            client.close()
        except Exception:
            pass


@restores_bp.route('/complete_restore/<int:restore_id>', methods=['POST'])
@login_required
def complete_restore(restore_id):
    """
    Valida o PostgreSQL aberto no servidor de destino, coleta dados reais da instância
    (versão, estado de recovery, LSN, bases de dados, tablespaces e sequência de eventos
    de aplicação dos WALs no log remoto), calcula a duração real do início até a conclusão
    dos WALs e marca o restore como concluído (Success / 100%).
    """
    restore = Restore.query.get_or_404(restore_id)
    if restore.status == 'Success':
        return jsonify({'status': 'error', 'message': 'Este restore já está marcado como concluído (Success).'}), 400

    data = request.get_json(silent=True) or {}
    force_in_recovery = bool(data.get('force_in_recovery', False))
    operator_note = (data.get('note') or '').strip()

    try:
        pg_info = _inspect_live_postgres_for_restore(restore)
    except Exception as e:
        return jsonify({
            'status': 'error',
            'message': str(e),
        }), 400

    # Coleta sequência de eventos do log remoto do PostgreSQL (aplicação de WALs e marcos PITR)
    recovery_timeline = _collect_remote_pg_recovery_events(restore.server) if restore.server else _parse_pg_recovery_log_events("")
    pg_info['recovery_events'] = recovery_timeline.get('events', [])
    pg_info['wal_restored_count'] = recovery_timeline.get('wal_restored_count', 0)
    pg_info['first_wal'] = recovery_timeline.get('first_wal')
    pg_info['last_wal'] = recovery_timeline.get('last_wal')
    pg_info['recovery_started_at'] = recovery_timeline.get('recovery_started_at')
    pg_info['recovery_finished_at'] = recovery_timeline.get('recovery_finished_at')
    pg_info['recovery_phase_duration'] = recovery_timeline.get('recovery_phase_duration')

    if pg_info.get('in_recovery') and not force_in_recovery:
        return jsonify({
            'status': 'in_recovery',
            'message': (
                'O PostgreSQL de destino está ONLINE, porém ainda em modo de recuperação '
                '(pg_is_in_recovery = true / somente leitura). Aguarde o promote ou confirme '
                'se deseja concluir o restore mesmo em modo somente leitura.'
            ),
            'pg_info': pg_info,
        }), 409

    now_utc = datetime.datetime.utcnow()
    # Garante started_at preenchido (usa created_at como fallback caso started_at não tenha sido gravado)
    if not restore.started_at:
        restore.started_at = restore.created_at or now_utc

    # Usa o horário EXATO de conclusão da aplicação dos WALs extraído do log do PostgreSQL (quando válido)
    wal_finish_utc = recovery_timeline.get('recovery_finished_at_utc')
    if wal_finish_utc and wal_finish_utc >= restore.started_at:
        effective_finish_utc = wal_finish_utc
        finish_source = 'log PostgreSQL (conclusão da aplicação dos WALs)'
    else:
        effective_finish_utc = now_utc
        finish_source = 'horário da validação manual'

    now_local = get_local_datetime(now_utc)
    start_local = get_local_datetime(restore.started_at)
    finish_local = get_local_datetime(effective_finish_utc)

    ts_str = now_local.strftime('%Y-%m-%d %H:%M:%S') if now_local else now_utc.strftime('%Y-%m-%d %H:%M:%S')
    start_str = start_local.strftime('%d/%m/%Y %H:%M:%S') if start_local else restore.started_at.strftime('%d/%m/%Y %H:%M:%S')
    finish_str = finish_local.strftime('%d/%m/%Y %H:%M:%S') if finish_local else effective_finish_utc.strftime('%d/%m/%Y %H:%M:%S')

    restore.status = 'Success'
    restore.percentage = 100
    restore.finished_at = effective_finish_utc
    restore.error_details = None

    total_duration_str = restore.duration or '0:00:00'
    pg_info['restore_started_at'] = start_str
    pg_info['wal_finished_at'] = finish_str
    pg_info['finish_source'] = finish_source
    pg_info['total_duration'] = total_duration_str

    # Monta bloco detalhado com os dados reais coletados do PostgreSQL aberto e sequência de eventos
    db_lines = "\n".join(
        [f"  • {d['name']} ({d['size']})" for d in pg_info.get('databases', [])]
    ) or "  • (nenhum banco listado)"
    ts_lines = "\n".join(
        [f"  • OID {t['oid']} | {t['name']} -> {t['location']}" for t in pg_info.get('tablespaces', [])]
    ) or "  • (padrão)"
    event_lines = "\n".join(
        [f"  [{ev['timestamp']}] {ev['label']}: {ev['message']}" for ev in pg_info.get('recovery_events', [])]
    )

    report_block = (
        f"\n=================================================================\n"
        f"[{ts_str}] ✅ VALIDAÇÃO MANUAL E CONCLUSÃO DE RESTORE (POSTGRES ABERTO)\n"
        f"Operador:           {getattr(current_user, 'username', 'admin')}\n"
        f"Status Final:       Success (100%)\n"
        f"Início do Restore:  {start_str}\n"
        f"Fim (WALs/Aberto):  {finish_str} ({finish_source})\n"
        f"Duração Total:      {total_duration_str}\n"
        + (f"Fase Recovery/WAL:  {pg_info['recovery_phase_duration']}\n" if pg_info.get('recovery_phase_duration') else "")
        + (f"WALs Aplicados:     {pg_info['wal_restored_count']} ({pg_info['first_wal']} -> {pg_info['last_wal']})\n" if pg_info.get('wal_restored_count') else "")
        + f"Método de Coleta:   {pg_info.get('connection_method')} ({pg_info.get('host')}:{pg_info.get('port')})\n"
        f"Versão Postgres:    {pg_info.get('version')}\n"
        f"Estado Atual:       {pg_info.get('state_label')} (pg_is_in_recovery={pg_info.get('in_recovery')})\n"
        f"Início Instância:   {pg_info.get('postmaster_start_time')}\n"
        f"LSN Atual/Replay:   {pg_info.get('lsn')}\n"
        + (f"Última Transação:   {pg_info.get('last_xact_replay_timestamp')}\n" if pg_info.get('last_xact_replay_timestamp') else "")
        + (f"Observação DBA:     {operator_note}\n" if operator_note else "")
        + f"Bancos Ativos ({pg_info.get('total_databases', 0)}):\n{db_lines}\n"
        + f"Tablespaces:\n{ts_lines}\n"
        + (f"Sequência de Eventos do Recovery / WAL (Log PostgreSQL):\n{event_lines}\n" if event_lines else "")
        + f"=================================================================\n"
    )

    # Anexa ao arquivo de log físico (se existir) e grava na tabela Log
    if restore.destination_path and restore.log_file:
        log_filepath = os.path.join(restore.destination_path, restore.log_file)
        try:
            if os.path.isdir(restore.destination_path):
                with open(log_filepath, 'a', encoding='utf-8') as f:
                    f.write(report_block)
        except Exception as e_log:
            current_app.logger.warning(f"Não foi possível anexar validação manual ao arquivo de log {log_filepath}: {e_log}")

    db.session.add(Log(
        task_id=restore.task_id,
        level='INFO',
        message=report_block.strip(),
    ))
    db.session.add(AuditLog(
        user_id=current_user.id,
        action='manual_complete_restore',
        target_type='Restore',
        target_id=str(restore.id),
        details={
            'task_id': restore.task_id,
            'host': pg_info.get('host'),
            'in_recovery': pg_info.get('in_recovery'),
            'total_databases': pg_info.get('total_databases'),
            'lsn': pg_info.get('lsn'),
            'total_duration': total_duration_str,
            'wal_finished_at': finish_str,
            'wal_restored_count': pg_info.get('wal_restored_count', 0),
            'note': operator_note,
        },
    ))
    db.session.commit()

    return jsonify({
        'status': 'success',
        'message': (
            f"Restore validado com o PostgreSQL aberto ({pg_info.get('total_databases', 0)} bancos ativos, "
            f"duração total: {total_duration_str}) e marcado como concluído (100%)!"
        ),
        'pg_info': pg_info,
        'restore': {
            'id': restore.id,
            'status': restore.status,
            'percentage': restore.percentage,
            'duration': total_duration_str,
            'started_at': start_str,
            'finished_at': finish_str,
        },
    })


@restores_bp.route('/download_restore_log/<int:restore_id>')
@login_required
def download_restore_log(restore_id):
    """Serve um arquivo de log de restore para download."""
    restore = Restore.query.get_or_404(restore_id)
    
    log_directory = restore.destination_path
    log_filename = restore.log_file

    if not log_directory or not log_filename:
        return "Caminho do log não encontrado para este restore.", 404

    try:
        return send_from_directory(directory=log_directory, path=log_filename, as_attachment=True)
    except FileNotFoundError:
        return f'Arquivo de log "{log_filename}" não encontrado.', 404

@restores_bp.route('/api/data/restores')
@login_required
def api_data_restores():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    
    query = db.session.query(Restore, Server, Backup).outerjoin(
        Server, Restore.server_id == Server.id
    ).outerjoin(
        Backup, Restore.backup_id == Backup.id
    )
    
    if not current_user.is_administrator:
        accessible_server_ids = [s.id for s in current_user.accessible_servers]
        query = query.filter(Restore.server_id.in_(accessible_server_ids))
        
    query = query.order_by(Restore.created_at.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    
    restores_list = []
    for restore, server, backup in pagination.items:
        server_obj = server
        if not server_obj and restore.ephemeral_host:
            server_obj = Server.query.filter_by(host=restore.ephemeral_host).first()
        if not server_obj and backup and backup.server:
            server_obj = backup.server
        if not server_obj and (restore.source_filename or (backup and backup.filename)):
            fname = restore.source_filename or backup.filename
            prefix = fname.split('_')[0]
            if prefix:
                server_obj = Server.query.filter(Server.name.ilike(prefix)).first()

        server_name = server_obj.name if server_obj else '[Servidor Excluído]'
        server_host = server_obj.host if server_obj else (restore.ephemeral_host or None)

        restores_list.append({
            'id': restore.id,
            'task_id': restore.task_id,
            'created_at': format_datetime(restore.created_at),
            'duration': restore.duration,
            'status': restore.status,
            'server_id': restore.server_id or (server_obj.id if server_obj else None),
            'server_name': server_name,
            'server_host': server_host,
            'new_db_name': restore.new_db_name,
            'backup_filename': backup.filename if backup else restore.source_filename,
            'log_file': restore.log_file,
            'error_details': restore.error_details
        })
        
    return jsonify({'restores': restores_list, 'total_pages': pagination.pages, 'current_page': page, 'total_items': pagination.total})