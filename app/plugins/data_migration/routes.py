from flask import jsonify, request, current_app
from flask_login import login_required
from . import data_migration_bp
from app.services import analyze_migration_schema_service, validate_ai_mapping_service, run_data_migration_task

@data_migration_bp.route('/api/analyze_migration_schema', methods=['POST'])
@login_required
def analyze_migration_schema():
    data = request.json or {}
    source_server_id = data.get('source_server_id')
    source_db = data.get('source_database_name')
    source_schema = data.get('source_schema') or data.get('dm_source_schema') or None
    if source_schema in ('all', 'todos', ''):
        source_schema = None
    try:
        schema_result = analyze_migration_schema_service(source_server_id, source_db, source_schema=source_schema)
        return jsonify({'status': 'success', 'schema': schema_result})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@data_migration_bp.route('/api/validate_ai_mapping', methods=['POST'])
@login_required
def validate_ai_mapping():
    data = request.json
    try:
        validation = validate_ai_mapping_service(
            data.get('source_server_id'),
            data.get('source_database_name'),
            data.get('destination_server_id'),
            data.get('new_db_name'),
            data.get('ai_type_mapping', {})
        )
        return jsonify({'status': 'success', 'validation': validation})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@data_migration_bp.route('/start_data_migration', methods=['POST'])
@login_required
def start_data_migration():
    data = request.form
    try:
        source_schema = data.get('dm_source_schema') or None
        if source_schema in ('all', 'todos', ''):
            source_schema = None
        dest_schema = data.get('dm_dest_schema') or None
        if dest_schema in ('all', 'todos', ''):
            dest_schema = None
        migration = run_data_migration_task(
            current_app._get_current_object(),
            data.get('dm_source_server'),
            data.get('dm_source_db'),
            data.get('dm_dest_server'),
            data.get('dm_new_db_name'),
            source_schema=source_schema,
            dest_schema=dest_schema,
            selected_tables=data.getlist('selected_tables'),
            convert_empty_to_null=data.get('convert_empty_to_null') == 'on',
            truncate_dest=data.get('truncate_dest') == 'on',
            ignore_duplicates=data.get('ignore_duplicates') == 'on'
        )
        return jsonify({'status': 'success', 'message': 'Migração de Dados iniciada.', 'migration_details': migration.to_dict()})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500