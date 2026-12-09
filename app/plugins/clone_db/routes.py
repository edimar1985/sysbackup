import re
from flask import jsonify, request, current_app
from flask_login import login_required
from . import clone_db_bp
from app.models import db, Migration, Server
from app.services import run_migration_task, cancel_task

@clone_db_bp.route('/cancel_migration_execution/<int:migration_id>', methods=['POST'])
@login_required
def cancel_migration_execution(migration_id):
    migration = Migration.query.get_or_404(migration_id)
    if migration.status in ['Running', 'Pending', 'Backing up', 'Restoring']:
        migration.status = 'Cancelling'
        db.session.commit()
        cancel_task(migration.task_id)
        return jsonify({'status': 'success', 'message': f'Solicitação de cancelamento para Clone DB "{migration.new_db_name}" enviada.'})
    return jsonify({'status': 'error', 'message': 'O Clone DB não está em um estado que possa ser cancelado.'}), 400

@clone_db_bp.route('/retry_migration/<int:migration_id>', methods=['POST'])
@login_required
def retry_migration(migration_id):
    migration = Migration.query.get_or_404(migration_id)
    if migration.status != 'Failed':
        return jsonify({'status': 'error', 'message': 'Só é possível retentar Clone DB que falharam.'}), 400

    app = current_app._get_current_object()
    new_migration = run_migration_task(
        app,
        migration.source_server_id,
        migration.source_database_name,
        migration.destination_server_id,
        migration.new_db_name,
        migration.new_db_owner,
        migration.backup_share_path,
        backup_filename=getattr(migration, 'backup_filename', None)
    )

    if not new_migration:
        return jsonify({'status': 'error', 'message': 'Falha ao iniciar a nova tarefa de Clone DB.'}), 500

    migration_details = new_migration.to_dict()
    migration_details['backup_share_path'] = new_migration.backup_share_path
    return jsonify({'status': 'success', 'message': 'Processo de Clone DB retentado com sucesso.', 'migration_details': migration_details})

@clone_db_bp.route('/start_migration', methods=['POST'])
@login_required
def start_migration():
    data = request.form
    source_server_id = data.get('source_server_id')
    source_db = data.get('source_database_name')
    dest_server_id = data.get('destination_server_id')
    new_db_name = data.get('new_db_name')
    new_db_owner = data.get('new_db_owner')
    source_version = data.get('source_server_version') or None
    dest_version = data.get('destination_server_version') or None
    parallelism = data.get('parallelism', 1)
    masking_enabled = data.get('masking_enabled') == 'on'
    schemas_only = data.get('schemas_only') == 'on'
    schemas = data.get('schemas') or None

    if schemas_only and not schemas:
        schemas = 'all'

    if not all([source_server_id, source_db, dest_server_id, new_db_name, new_db_owner]):
        return jsonify({'status': 'error', 'message': 'Todos os campos do formulário são obrigatórios.'}), 400

    # Validação de Compatibilidade PG
    source_server = Server.query.get(source_server_id)
    dest_server = Server.query.get(dest_server_id)
    if source_server and dest_server and getattr(source_server, 'db_type', 'postgres') == 'postgres' and getattr(dest_server, 'db_type', 'postgres') == 'postgres':
        # Se for migração por schemas específicos, o pg_dump usa formato Plain SQL, que é compatível com downgrade
        if not schemas_only and not schemas:
            s_ver_str, d_ver_str = source_version or source_server.version, dest_version or dest_server.version
            if s_ver_str and d_ver_str:
                try:
                    if int(re.search(r'^(\d+)', str(s_ver_str)).group(1)) > int(re.search(r'^(\d+)', str(d_ver_str)).group(1)):
                        return jsonify({'status': 'error', 'message': f'Bloqueio de Compatibilidade: Formato binário não suporta downgrade. Atualize o destino.'}), 400
                except: pass

    new_migration = run_migration_task(current_app._get_current_object(), source_server_id, source_db, dest_server_id, new_db_name, new_db_owner, "migration_temp", source_version, dest_version, parallelism=int(parallelism), masking_enabled=masking_enabled, schemas=schemas)
    if not new_migration: return jsonify({'status': 'error', 'message': 'Falha ao iniciar a tarefa de Clone DB.'}), 500
    migration_details = new_migration.to_dict()
    migration_details['backup_share_path'] = new_migration.backup_share_path
    return jsonify({'status': 'success', 'message': 'Processo de Clone DB iniciado.', 'migration_details': migration_details})