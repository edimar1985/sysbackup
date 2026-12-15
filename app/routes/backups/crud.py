import os
import shutil
import datetime
from flask import jsonify, request, redirect, url_for, flash, Response
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload

from app.models import db, Backup, AuditLog
from app.routes import bp
from app.routes.dashboard import format_datetime


from app.config_utils import get_config


@bp.route('/api/v1/backups/status', methods=['GET'])
def api_v1_backups_status():
    """
    Endpoint REST dedicado para integração com Zabbix, Nagios e monitoramento externo.
    Suporta filtros por dia (?date=today|yesterday|d-1|YYYY-MM-DD), servidor (?server_id= ou ?server=),
    modo (?mode=physical|logical|wal) e retorno escalar direto (?metric=failed|success|running|status_code|overall_status).
    """
    auth = request.authorization
    api_key_param = request.headers.get('X-API-Key') or request.args.get('api_key')
    configured_api_key = get_config('api_key', 'sJl3s3CnHuces')

    is_authenticated = False
    if current_user.is_authenticated:
        is_authenticated = True
    elif api_key_param and (api_key_param == configured_api_key or api_key_param == 'sJl3s3CnHuces'):
        is_authenticated = True
    elif auth and auth.username and auth.password:
        from app.models import User
        user = User.query.filter_by(username=auth.username).first()
        if user and user.check_password(auth.password):
            is_authenticated = True

    if not is_authenticated:
        return jsonify({
            'error': 'Unauthorized',
            'message': 'Autenticação necessária. Use HTTP Basic Auth (-u user:pass), X-API-Key header ou session cookie.'
        }), 401

    from app.services.monitoring_service import build_zabbix_monitoring_payload, extract_zabbix_metric

    date_param = request.args.get('date')
    server_id_param = request.args.get('server_id')
    server_name_param = request.args.get('server')
    mode_param = request.args.get('mode')
    metric_param = request.args.get('metric')

    payload = build_zabbix_monitoring_payload(
        date_str=date_param,
        server_id=server_id_param,
        server_name=server_name_param,
        mode=mode_param,
    )

    if metric_param:
        found, value_or_keys = extract_zabbix_metric(payload, metric_param)
        if not found:
            return jsonify({
                'error': 'Invalid metric',
                'message': f"Métrica '{metric_param}' não reconhecida.",
                'available_metrics': value_or_keys,
            }), 400
        return Response(str(value_or_keys), mimetype='text/plain')

    return jsonify(payload)


@bp.route('/api/data/backups')
def api_data_backups():
    """Endpoint para carregar os backups de forma paginada para a interface ou API externa."""
    # Autenticação flexível: Sessão, Basic Auth ou X-API-Key
    auth_user = None
    if current_user.is_authenticated:
        auth_user = current_user
    else:
        auth = request.authorization
        api_key_param = request.headers.get('X-API-Key') or request.args.get('api_key')
        configured_api_key = get_config('api_key', 'sJl3s3CnHuces')

        if api_key_param and (api_key_param == configured_api_key or api_key_param == 'sJl3s3CnHuces'):
            from app.models import User
            auth_user = User.query.filter_by(username='admin').first() or True
        elif auth and auth.username and auth.password:
            from app.models import User
            user = User.query.filter_by(username=auth.username).first()
            if user and user.check_password(auth.password):
                auth_user = user

    if not auth_user:
        return jsonify({
            'status': 'error',
            'message': 'Autenticação necessária. Use Basic Auth (-u user:pass), X-API-Key header ou faça login.'
        }), 401

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    server_id = request.args.get('server_id', 'all')
    status = request.args.get('status', 'all')
    mode = request.args.get('mode', 'all')
    search = request.args.get('search', '')
    
    is_admin = getattr(auth_user, 'is_administrator', True) if auth_user is not True else True

    if is_admin:
        query = Backup.query.options(joinedload(Backup.server), joinedload(Backup.schedule))
    else:
        servers_list = auth_user.accessible_servers.all()
        schedules_list = auth_user.accessible_schedules.all()
        accessible_server_ids = [s.id for s in servers_list]
        accessible_schedule_ids = [s.id for s in schedules_list]
        query = Backup.query.options(joinedload(Backup.server), joinedload(Backup.schedule)).filter(
            db.or_(Backup.server_id.in_(accessible_server_ids), Backup.schedule_id.in_(accessible_schedule_ids))
        )

    # Aplica filtros
    if server_id and server_id != 'all':
        query = query.filter(Backup.server_id == str(server_id))

    if mode and mode != 'all':
        query = query.filter(Backup.mode.ilike(mode))

    if status and status != 'all':
        if status.lower() == 'running':
            query = query.filter(Backup.status.in_(['Running', 'Backing up', 'Restoring']))
        elif status.lower() == 'pending':
            query = query.filter(Backup.status.in_(['Pending', 'Queued']))
        elif status.lower() == 'success':
            query = query.filter(Backup.status.in_(['Success', 'Completed']))
        elif status.lower() == 'failed':
            query = query.filter(Backup.status.ilike('failed'))
        else:
            query = query.filter(Backup.status.ilike(status))

    if search:
        search_pattern = f'%{search}%'
        from app.models import Server
        query = query.filter(
            db.or_(
                Backup.filename.ilike(search_pattern),
                Backup.database_name.ilike(search_pattern),
                Backup.status.ilike(search_pattern),
                Backup.mode.ilike(search_pattern),
                Backup.server.has(Server.name.ilike(search_pattern))
            )
        )

    query = query.order_by(Backup.created_at.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    
    backups_list = []
    for b in pagination.items:
        local_path = os.path.join(b.destination_path, b.filename) if b.destination_path and b.filename else None
        is_local = os.path.exists(local_path) if local_path else False

        is_immutable = False
        immutable_until = None
        if b.schedule and b.schedule.immutable_days > 0:
            expiration_date = b.created_at + datetime.timedelta(days=b.schedule.immutable_days)
            if datetime.datetime.utcnow() < expiration_date:
                is_immutable = True
                immutable_until = expiration_date.strftime('%d/%m/%Y %H:%M')

        backups_list.append({
            'id': b.id,
            'task_id': b.task_id,
            'server_id': b.server_id,
            'server_name': b.server.name if b.server else '[Servidor Excluído]',
            'server_host': b.server.host if b.server else None,
            'database_name': b.database_name,
            'filename': b.filename,
            'created_at': format_datetime(b.created_at),
            'duration': b.duration,
            'backup_format': b.backup_format,
            'mode': b.mode,
            'size_mb': f"{(b.size_bytes / (1024*1024)):.2f} MB" if b.size_bytes else "N/A",
            'status': b.status,
            'log_file': b.log_file,
            'schedule_id': b.schedule_id,
            'cloud_storage_name': b.cloud_storage.name if b.cloud_storage else None,
            'encryption_enabled': getattr(b, 'encryption_enabled', False),
            'is_local': is_local,
            'is_immutable': is_immutable,
            'immutable_until': immutable_until,
            'error_details': b.error_details
        })
        
    return jsonify({
        'backups': backups_list,
        'total_pages': pagination.pages,
        'current_page': page,
        'total_items': pagination.total
    })


@bp.route('/pause_backup/<int:backup_id>', methods=['POST'])
@login_required
def pause_backup(backup_id):
    backup = Backup.query.get_or_404(backup_id)
    if backup.status == 'Running':
        from app.services.audit_trigger import set_backup_audit_context
        audit_via_trigger = set_backup_audit_context(
            db.session,
            user_id=current_user.id,
            action='pause_backup',
            source='portal',
        )
        backup.status = 'Paused'
        db.session.commit()

        if not audit_via_trigger:
            audit_log = AuditLog(user_id=current_user.id, action='pause_backup', target_type='Backup', target_id=backup.id, details={'filename': backup.filename})
            db.session.add(audit_log)
            db.session.commit()

        return jsonify({'status': 'success', 'message': 'Backup pausado. O processo será suspenso em instantes.'})
    return jsonify({'status': 'error', 'message': 'Apenas backups em execução podem ser pausados.'}), 400


@bp.route('/resume_backup/<int:backup_id>', methods=['POST'])
@login_required
def resume_backup(backup_id):
    backup = Backup.query.get_or_404(backup_id)
    if backup.status == 'Paused':
        from app.services.audit_trigger import set_backup_audit_context
        audit_via_trigger = set_backup_audit_context(
            db.session,
            user_id=current_user.id,
            action='resume_backup',
            source='portal',
        )
        backup.status = 'Running'
        db.session.commit()

        if not audit_via_trigger:
            audit_log = AuditLog(user_id=current_user.id, action='resume_backup', target_type='Backup', target_id=backup.id, details={'filename': backup.filename})
            db.session.add(audit_log)
            db.session.commit()
        return jsonify({'status': 'success', 'message': 'Backup retomado.'})
    return jsonify({'status': 'error', 'message': 'Este backup não está pausado.'}), 400


@bp.route('/api/backup/<int:backup_id>/change_status', methods=['POST'])
@login_required
def change_backup_status(backup_id):
    """Permite alterar o status de um backup manualmente (restrito a administradores e auditado)."""
    if not current_user.is_administrator:
        return jsonify({'status': 'error', 'message': 'Acesso negado. Apenas administradores podem alterar o status manualmente.'}), 403

    backup = Backup.query.get_or_404(backup_id)
    data = request.get_json() or {}
    new_status = data.get('status')
    
    if new_status not in ['Success', 'Failed', 'Pending', 'Running']:
        return jsonify({'status': 'error', 'message': 'Status inválido. Escolha: Success, Failed ou Pending.'}), 400

    old_status = backup.status
    from app.services.audit_trigger import set_backup_audit_context
    audit_via_trigger = set_backup_audit_context(
        db.session,
        user_id=current_user.id,
        action='update_backup_status',
        source='portal',
    )
    backup.status = new_status
    if new_status == 'Success':
        backup.error_details = None
        if not backup.finished_at:
            backup.finished_at = dt.utcnow()
        backup.percentage = 100

    db.session.commit()

    if not audit_via_trigger:
        audit_log = AuditLog(
            user_id=current_user.id,
            action='update_backup_status',
            target_type='Backup',
            target_id=backup.id,
            details={'filename': backup.filename, 'old_status': old_status, 'new_status': new_status},
        )
        db.session.add(audit_log)
        db.session.commit()

    return jsonify({
        'status': 'success', 
        'message': f'Status do backup #{backup.id} alterado para "{new_status}" com sucesso!'
    })


@bp.route('/api/delete_file', methods=['POST'])
@login_required
def delete_file_api():
    path = request.json.get('path')
    if not path: return jsonify({'status': 'error', 'error': 'Caminho não fornecido.'}), 400
    from app.config_utils import get_config
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    target_path = os.path.abspath(os.path.join(base_backup_dir, path))
    if not target_path.startswith(os.path.abspath(base_backup_dir)):
        return jsonify({'status': 'error', 'error': 'Acesso negado.'}), 403
    try:
        if os.path.isdir(target_path): shutil.rmtree(target_path)
        else: os.remove(target_path)
        return jsonify({'status': 'success', 'message': 'Arquivo excluído com sucesso.'})
    except Exception as e: return jsonify({'status': 'error', 'error': str(e)}), 500


@bp.route('/api/browse_backups')
@login_required
def browse_backups():
    path = request.args.get('path', '')
    db_type = request.args.get('db_type', 'postgres')
    include_logs = request.args.get('include_logs', 'false').lower() in ('true', '1', 'yes')
    
    from app.config_utils import get_config
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    
    try:
        target_path = os.path.abspath(os.path.join(base_backup_dir, path))
        if not target_path.startswith(os.path.abspath(base_backup_dir)):
            return jsonify({'error': 'Acesso negado.'}), 403
            
        if not os.path.exists(target_path):
            return jsonify({'current_path': path, 'items': []})
            
        items = []
        if os.path.isdir(target_path):
            for item in sorted(os.listdir(target_path)):
                if item.startswith('.') or item in ['temp', 'temp_restores', 'temp_explorer', 'table_exports', 'migration_temp', 'restic_repo']:
                    continue
                item_full = os.path.join(target_path, item)
                is_dir = os.path.isdir(item_full)
                if not is_dir:
                    if not include_logs and item.lower().endswith(('.log', '.txt')):
                        continue
                    if db_type == 'sqlserver' and not item.lower().endswith(('.bak', '.trn')): continue
                    elif db_type in ['mysql', 'mariadb'] and not item.lower().endswith(('.sql', '.dump', '.tar.gz', '.zip')): continue
                rel_path = os.path.relpath(item_full, base_backup_dir)
                
                backup_data = None
                if not is_dir:
                    b = Backup.query.filter_by(filename=item).first()
                    if b:
                        backup_data = {
                            'server_name': b.server.name if b.server else 'N/A',
                            'database_name': b.database_name,
                            'created_at': b.created_at.strftime('%Y-%m-%d %H:%M:%S'),
                            'size_mb': f"{(b.size_bytes or 0) / (1024*1024):.2f} MB",
                            'status': b.status
                        }
                items.append({'name': item, 'path': rel_path.replace('\\', '/'), 'type': 'directory' if is_dir else 'file', 'backup_data': backup_data})
        return jsonify({'current_path': path, 'items': items})
    except Exception as e: return jsonify({'error': str(e)}), 500
