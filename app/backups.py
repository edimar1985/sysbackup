import os
import time
import datetime
from flask import Blueprint, jsonify, request, current_app
from flask_login import login_required, current_user
from app.models import db, Backup, AuditLog, Permission
from app.routes import is_configured
from app import services

backups_bp = Blueprint('backups', __name__)

@backups_bp.route('/create_backup', methods=['POST'])
@login_required
def create_backup():
    if not is_configured():
        return jsonify({"status": "error", "message": "Sistema não configurado."}) , 503

    data = request.get_json()
    parallelism = data.get('parallelism', 1)
    
    mode = data.get('mode', 'logical')
    compression = data.get('compression', 'gzip')
    if mode in ['physical', 'wal']:
        data['db_origem'] = 'ALL'

    cloud_storage_id = data.get('cloud_storage_id')
    cloud_storage_id = int(cloud_storage_id) if cloud_storage_id else None
    raw_encryption = data.get('encryption_enabled', False)
    encryption_enabled = raw_encryption in [True, 'on', 'true']
    raw_dedup = data.get('deduplication_enabled', False)
    deduplication_enabled = raw_dedup in [True, 'on', 'true']
    raw_verify = data.get('verify_backup', False)
    verify_backup = raw_verify in [True, 'on', 'true']

    required_fields = ['server_origem', 'db_origem']
    if not all(field in data for field in required_fields):
        return jsonify({"status": "error", "message": "Dados incompletos (servidor e banco são obrigatórios)."}), 400

    user_destination_path = data.get('backup_destination_path', '').strip('/').strip('\\')
    if not user_destination_path:
        destination_path = os.path.join(time.strftime('%Y%m%d'), 'Manual')
    else:
        destination_path = user_destination_path

    try:
        backup_type = data.get('backup_type', 'full')
        lock_wait_timeout = data.get('lock_wait_timeout')
        new_backup = services.run_backup_task(
            current_app._get_current_object(),
            data['server_origem'], 
            data['db_origem'],
            backup_destination_path=destination_path,
            schedule_id=None,
            parallelism=int(parallelism),
            cloud_storage_id=cloud_storage_id,
            encryption_enabled=encryption_enabled,
            verify_backup=verify_backup,
            mode=mode,
            compression=compression,
            deduplication_enabled=deduplication_enabled,
            priority=9,
            backup_type=backup_type,
            lock_wait_timeout=lock_wait_timeout
        )

        if not new_backup:
            return jsonify({"status": "error", "message": "Falha ao registrar o backup no banco de dados."}), 500

        return jsonify({"status": "success", "message": "Processo de backup iniciado.", "backup_details": new_backup.to_dict()})
    except Exception as e:
        current_app.logger.error(f"Erro interno ao iniciar backup: {e}")
        return jsonify({"status": "error", "message": f"Erro interno do servidor: {str(e)}"}), 500

@backups_bp.route('/delete_backup/<int:backup_id>', methods=['POST'])
@login_required
def delete_backup(backup_id):
    backup = Backup.query.get_or_404(backup_id)
    
    if not current_user.is_administrator and not current_user.can(Permission.EXECUTE_BACKUP):
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    if backup.schedule and backup.schedule.immutable_days > 0:
        expiration_date = backup.created_at + datetime.timedelta(days=backup.schedule.immutable_days)
        if datetime.datetime.utcnow() < expiration_date:
            return jsonify({
                'status': 'error', 
                'message': f'Ação Bloqueada: Este backup está protegido por imutabilidade até {expiration_date.strftime("%d/%m/%Y %H:%M")}.'
            }), 403
    try:
        from .cloud_service import delete_backup_from_cloud
        delete_backup_from_cloud(backup)
        
        full_path = os.path.join(backup.destination_path, backup.filename)
        if os.path.exists(full_path):
            services.set_linux_immutability(full_path, immutable=False)
            if os.path.isdir(full_path):
                import shutil
                shutil.rmtree(full_path)
            else:
                os.remove(full_path)
        
        from app.services.audit_trigger import set_backup_audit_context
        audit_via_trigger = set_backup_audit_context(
            db.session,
            user_id=current_user.id,
            action='delete_backup',
            source='portal',
        )
        db.session.delete(backup)
        db.session.commit()

        if not audit_via_trigger:
            audit_log = AuditLog(user_id=current_user.id, action='delete_backup', target_type='Backup', target_id=backup.id, details={'filename': backup.filename})
            db.session.add(audit_log)
            db.session.commit()

        return jsonify({'status': 'success', 'message': 'Backup excluído com sucesso.'})
    except PermissionError:
        return jsonify({'status': 'error', 'message': 'Permissão negada ao excluir arquivos locais. O backup está travado como imutável e o container Docker não tem permissão (LINUX_IMMUTABLE) para destravar.'}), 500
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao excluir backup: {str(e)}'}), 500

@backups_bp.route('/cancel_backup/<int:backup_id>', methods=['POST'])
@login_required
def cancel_backup(backup_id):
    backup = Backup.query.get_or_404(backup_id)
    from app.services.audit_trigger import set_backup_audit_context
    audit_via_trigger = set_backup_audit_context(
        db.session,
        user_id=current_user.id,
        action='cancel_backup',
        source='portal',
    )
    backup.status = 'Failed'
    backup.error_details = 'Cancelado manualmente pelo usuário.'
    backup.finished_at = datetime.datetime.utcnow()
    db.session.commit()

    if not audit_via_trigger:
        try:
            audit_log = AuditLog(
                user_id=current_user.id,
                action='cancel_backup',
                target_type='Backup',
                target_id=backup.id,
                details={'filename': backup.filename}
            )
            db.session.add(audit_log)
            db.session.commit()
        except Exception:
            pass
        
    return jsonify({'status': 'success', 'message': 'Backup cancelado com sucesso.'})

@backups_bp.route('/retry_backup/<int:backup_id>', methods=['POST'])
@login_required
def retry_backup(backup_id):
    backup = Backup.query.get_or_404(backup_id)
    if backup.status != 'Failed':
        return jsonify({'status': 'error', 'message': 'Só é possível retentar backups que falharam.'}), 400

    new_backup = services.run_backup_task(
        current_app._get_current_object(),
        backup.server_id,
        backup.database_name,
        backup_destination_path=backup.destination_path,
        schedule_id=backup.schedule_id,
        parallelism=backup.schedule.parallelism if backup.schedule else 1,
        cloud_storage_id=backup.cloud_storage_id,
        encryption_enabled=backup.encryption_enabled,
        mode=backup.mode,
        compression=backup.compression,
        deduplication_enabled=(backup.backup_format == 'restic'),
        priority=9
    )

    if not new_backup:
        return jsonify({"status": "error", "message": "Falha ao registrar o backup no banco de dados."}), 500

    return jsonify({
        "status": "success",
        "message": "Processo de backup retentado com sucesso.",
        "backup_details": new_backup.to_dict()
    })