"""
Rotas para gerenciamento de Armazenamento em Nuvem (Cloud Storage).

Fornece endpoints para:
- Visualização de detalhes (/cloud_storage/<id>)
- Edição de configurações (/cloud_storage/edit/<id>)
- Exclusão de provedor (/delete_cloud_storage/<id>)
- Adição de novo provedor (/add_cloud_storage)
- Teste de conexão (/test_cloud_connection, /test_saved_cloud_connection/<id>)
- Migração de agendamentos entre storages (/migrate_cloud_storage_schedules)
- Validação de integridade de backups (/api/validate_cloud_backups/<id>)
- Aplicação de política FinOps de ciclo de vida (/api/apply_lifecycle_policy)
"""

from flask import render_template, request, flash, redirect, url_for, jsonify
from flask_login import login_required, current_user

from app.models import db, Backup, Schedule, CloudStorage, AuditLog
from app.routes import bp, admin_required


class _TempStorage:
    """Classe auxiliar para testar credenciais em memória antes de persistir no banco."""
    def __init__(self, provider, bucket_name, access_key, secret_key, endpoint_url, region):
        self.provider = provider
        self.bucket_name = bucket_name
        self.access_key = access_key
        self._secret_key = secret_key
        self.endpoint_url = endpoint_url
        self.region = region

    def get_secret_key(self):
        return self._secret_key


@bp.route('/cloud_storage/<int:storage_id>')
@admin_required
def cloud_storage_details(storage_id):
    """Exibe página de detalhes com backups e agendamentos vinculados ao storage."""
    storage = CloudStorage.query.get_or_404(storage_id)
    backups = Backup.query.filter_by(cloud_storage_id=storage.id).order_by(Backup.created_at.desc()).all()
    schedules = Schedule.query.filter_by(cloud_storage_id=storage.id).all()
    return render_template('cloud_storage_details.html', storage=storage, backups=backups, schedules=schedules)


@bp.route('/cloud_storage/edit/<int:storage_id>', methods=['GET', 'POST'])
@admin_required
def edit_cloud_storage(storage_id):
    """Edita as configurações de um armazenamento em nuvem."""
    storage = CloudStorage.query.get_or_404(storage_id)
    if request.method == 'POST':
        try:
            form_data = request.form
            storage.name = form_data.get('name', '').strip()
            storage.provider = form_data.get('provider', '').strip()
            storage.bucket_name = form_data.get('bucket_name', '').strip()
            storage.region = form_data.get('region', '').strip()
            storage.endpoint_url = form_data.get('endpoint_url', '').strip()
            storage.access_key = form_data.get('access_key', '').strip()
            
            secret_key = form_data.get('secret_key', '').strip()
            if secret_key:
                storage.set_secret_key(secret_key)
            
            audit_log = AuditLog(
                user_id=current_user.id,
                action='edit_cloud_storage',
                target_type='CloudStorage',
                target_id=storage.id,
                details={'name': storage.name}
            )
            db.session.add(audit_log)
            db.session.commit()
            
            flash('Armazenamento em nuvem atualizado com sucesso!', 'success')
            return redirect(url_for('main.index'))
        except Exception as e:
            db.session.rollback()
            flash(f'Erro ao atualizar storage: {e}', 'error')
            
    return render_template('edit_cloud_storage.html', storage=storage)


@bp.route('/delete_cloud_storage/<int:storage_id>', methods=['POST'])
@admin_required
def delete_cloud_storage(storage_id):
    """Exclui um armazenamento em nuvem caso não possua dependências ativas."""
    storage = CloudStorage.query.get_or_404(storage_id)
    
    if storage.backups:
        flash(f'Não é possível excluir o Cloud Storage "{storage.name}" pois existem {len(storage.backups)} backups que dependem dele. Exclua os backups primeiro.', 'error')
        return redirect(url_for('main.index'))
        
    if storage.schedules:
        schedule_names = ", ".join([s.name for s in storage.schedules])
        flash(f'Você não pode excluir o Cloud Storage "{storage.name}" pois existem agendamentos utilizando ele: {schedule_names}', 'error')
        return redirect(url_for('main.index'))

    name = storage.name
    audit_log = AuditLog(
        user_id=current_user.id,
        action='delete_cloud_storage',
        target_type='CloudStorage',
        target_id=storage.id,
        details={'name': name}
    )
    db.session.add(audit_log)

    db.session.delete(storage)
    db.session.commit()
    
    flash('Armazenamento em nuvem excluído com sucesso.', 'success')
    return redirect(url_for('main.index'))


@bp.route('/add_cloud_storage', methods=['POST'])
@admin_required
def add_cloud_storage():
    """Adiciona um novo armazenamento em nuvem."""
    try:
        form_data = request.form
        name = form_data.get('name', '').strip()
        provider = form_data.get('provider', '').strip()
        bucket_name = form_data.get('bucket_name', '').strip()
        region = form_data.get('region', '').strip()
        endpoint_url = form_data.get('endpoint_url', '').strip()
        access_key = form_data.get('access_key', '').strip()
        secret_key = form_data.get('secret_key', '').strip()

        if not all([name, provider, bucket_name]):
            return jsonify({'status': 'error', 'message': 'Nome, Provedor e Bucket são obrigatórios.'}), 400

        new_storage = CloudStorage(
            name=name,
            provider=provider,
            bucket_name=bucket_name,
            region=region,
            endpoint_url=endpoint_url,
            access_key=access_key
        )
        if secret_key:
            new_storage.set_secret_key(secret_key)
        
        db.session.add(new_storage)
        db.session.commit()

        audit_log = AuditLog(
            user_id=current_user.id,
            action='create_cloud_storage',
            target_type='CloudStorage',
            target_id=new_storage.id,
            details={'name': new_storage.name}
        )
        db.session.add(audit_log)
        db.session.commit()

        return jsonify({
            'status': 'success',
            'message': 'Armazenamento em nuvem adicionado com sucesso!',
            'storage': new_storage.to_dict()
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': f'Erro ao adicionar storage: {e}'}), 500


@bp.route('/test_cloud_connection', methods=['POST'])
@admin_required
def test_cloud_connection_route():
    """Testa credenciais transitórias de conexão antes do cadastro."""
    try:
        data = request.form
        provider = data.get('provider', '').strip()
        bucket_name = data.get('bucket_name', '').strip()
        access_key = data.get('access_key', '').strip()
        secret_key = data.get('secret_key', '').strip()
        region = data.get('region', '').strip()
        endpoint_url = data.get('endpoint_url', '').strip()

        if not all([bucket_name, access_key, secret_key]):
            return jsonify({'status': 'error', 'message': 'Bucket, Access Key e Secret Key são obrigatórios para o teste.'}), 400

        temp_storage = _TempStorage(provider, bucket_name, access_key, secret_key, endpoint_url, region)
        from app.cloud_service import test_cloud_connection
        success, msg = test_cloud_connection(temp_storage)
        return jsonify({'status': 'success' if success else 'error', 'message': msg})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro no teste: {str(e)}'}), 500


@bp.route('/test_saved_cloud_connection/<int:storage_id>', methods=['POST'])
@admin_required
def test_saved_cloud_connection(storage_id):
    """Testa a conexão de um storage já cadastrado."""
    try:
        storage = CloudStorage.query.get_or_404(storage_id)
        from app.cloud_service import test_cloud_connection
        success, msg = test_cloud_connection(storage)
        return jsonify({'status': 'success' if success else 'error', 'message': msg})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro no teste: {str(e)}'}), 500


@bp.route('/migrate_cloud_storage_schedules', methods=['POST'])
@admin_required
def migrate_cloud_storage_schedules():
    """Migra agendamentos (e opcionalmente backups) entre provedores de armazenamento."""
    source_id = request.form.get('source_id')
    target_id = request.form.get('target_id')
    migrate_backups_flag = request.form.get('migrate_backups') == 'on'
    
    if not source_id or not target_id:
        return jsonify({'status': 'error', 'message': 'Origem e Destino são obrigatórios.'}), 400
    
    if source_id == target_id:
        return jsonify({'status': 'error', 'message': 'Origem e Destino devem ser diferentes.'}), 400

    source_storage = CloudStorage.query.get_or_404(source_id)
    target_storage = CloudStorage.query.get_or_404(target_id)
    
    # Migrar Agendamentos
    schedules = Schedule.query.filter_by(cloud_storage_id=source_id).all()
    schedules_count = len(schedules)
    for sched in schedules:
        sched.cloud_storage_id = target_id
    
    # Migrar Backups (se a flag estiver marcada)
    backups_count = 0
    if migrate_backups_flag:
        backups_to_migrate = Backup.query.filter_by(cloud_storage_id=source_id).all()
        backups_count = len(backups_to_migrate)
        for backup in backups_to_migrate:
            backup.cloud_storage_id = target_id

    audit_log = AuditLog(
        user_id=current_user.id,
        action='migrate_cloud_storage',
        target_type='CloudStorage',
        target_id=source_id,
        details={'target_id': target_id, 'schedules_moved': schedules_count, 'backups_moved': backups_count}
    )
    db.session.add(audit_log)
    db.session.commit()
    
    message = f'{schedules_count} agendamentos migrados com sucesso de "{source_storage.name}" para "{target_storage.name}".'
    if backups_count > 0:
        message += f' {backups_count} registros de backup também foram migrados.'

    return jsonify({'status': 'success', 'message': message})


@bp.route('/api/validate_cloud_backups/<int:storage_id>', methods=['POST'])
@admin_required
def validate_cloud_backups(storage_id):
    """Valida se os arquivos de backup listados no banco realmente existem na nuvem."""
    from app.cloud_service import check_cloud_file_exists
    storage = CloudStorage.query.get_or_404(storage_id)
    backups = Backup.query.filter_by(cloud_storage_id=storage.id).order_by(Backup.created_at.desc()).all()
    
    results = []
    for backup in backups:
        if backup.status == 'Success':
            exists, msg = check_cloud_file_exists(backup)
            results.append({
                'id': backup.id,
                'filename': backup.filename,
                'exists': exists,
                'message': msg
            })
    
    return jsonify({'status': 'success', 'results': results})


@bp.route('/api/apply_lifecycle_policy', methods=['POST'])
@admin_required
def apply_lifecycle_policy():
    """Aplica regra de ciclo de vida (FinOps) no bucket configurado."""
    from app.cloud_service import apply_cloud_lifecycle_policy
    data = request.get_json(silent=True) or request.form
    storage_id = data.get('storage_id')
    if not storage_id:
        return jsonify({'status': 'error', 'message': 'Storage ID é obrigatório.'}), 400
    storage = CloudStorage.query.get_or_404(storage_id)
    rules = {
        'ia_days': data.get('ia_days'),
        'archive_days': data.get('archive_days')
    }
    success, msg = apply_cloud_lifecycle_policy(storage, rules)
    if success:
        audit_log = AuditLog(
            user_id=current_user.id,
            action='apply_lifecycle_policy',
            target_type='CloudStorage',
            target_id=storage.id,
            details={'rules': rules, 'msg': msg}
        )
        db.session.add(audit_log)
        db.session.commit()
        return jsonify({'status': 'success', 'message': msg or 'Política de ciclo de vida aplicada com sucesso!'})
    else:
        return jsonify({'status': 'error', 'message': msg or 'Falha ao aplicar política.'}), 400
