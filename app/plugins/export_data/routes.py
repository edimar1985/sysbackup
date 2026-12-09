import os
from flask import jsonify, request, current_app, send_from_directory, flash, redirect, url_for
from flask_login import login_required
from . import export_data_bp
from app.models import Server, TableExport
from app.services import run_export_table_task

@export_data_bp.route('/export_table', methods=['POST'])
@login_required
def export_table():
    data = request.get_json() or {}
    server_id = data.get('server_id')
    db_name = data.get('db_name')
    schema_name = data.get('schema_name')
    table_name = data.get('table_name')
    export_format = data.get('export_format')
    
    if not all([server_id, db_name, table_name, export_format]):
        return jsonify({'status': 'error', 'message': 'Faltam campos obrigatórios (servidor, banco, tabela ou formato).'}), 400
        
    try:
        export_entry = run_export_table_task(
            current_app._get_current_object(),
            str(server_id).strip(), db_name, schema_name, table_name, export_format
        )
        if not export_entry:
            return jsonify({'status': 'error', 'message': 'Servidor não encontrado.'}), 404
            
        export_details = export_entry.to_dict()
        if export_entry.created_at:
            export_details['created_at'] = export_entry.created_at.strftime('%Y-%m-%d %H:%M:%S')
        
        return jsonify({
            'status': 'success',
            'message': 'Tarefa de exportação iniciada com sucesso!',
            'export_details': export_details
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@export_data_bp.route('/download_export/<int:export_id>', methods=['GET'])
@login_required
def download_export(export_id):
    export_entry = TableExport.query.get_or_404(export_id)
    if export_entry.status != 'Success':
        flash('Esta exportação ainda não foi concluída ou falhou.', 'error')
        return redirect(url_for('main.index'))
        
    from app.config_utils import get_config
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    exports_dir = export_entry.destination_path or os.path.join(base_backup_dir, 'table_exports')
    
    if os.path.exists(os.path.join(exports_dir, export_entry.filename)):
        return send_from_directory(directory=exports_dir, path=export_entry.filename, as_attachment=True)
    
    fallback_dir = os.path.join(current_app.instance_path, 'table_exports')
    if os.path.exists(os.path.join(fallback_dir, export_entry.filename)):
        return send_from_directory(directory=fallback_dir, path=export_entry.filename, as_attachment=True)
        
    flash('Arquivo de exportação não encontrado no disco.', 'error')
    return redirect(url_for('main.index'))