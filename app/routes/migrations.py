import os
from flask import render_template, redirect, url_for, current_app, jsonify, request, send_from_directory, abort, Response
from flask_login import login_required, current_user

from app.models import db, Migration, TableExport, Log, ensure_table_exports_table
from app.config_utils import get_config
from . import bp
from .dashboard import format_datetime

@bp.route('/api/data/migrations')
@login_required
def api_data_migrations():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    
    query = Migration.query.order_by(Migration.created_at.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    
    migrations_list = []
    for m in pagination.items:
        m_dict = m.to_dict()
        m_dict['created_at'] = format_datetime(m.created_at)
        m_dict['backup_share_path'] = m.backup_share_path
        migrations_list.append(m_dict)
        
    return jsonify({
        'migrations': migrations_list,
        'total_pages': pagination.pages,
        'current_page': page,
        'total_items': pagination.total
    })

@bp.route('/migration_details/<int:migration_id>')
@login_required
def migration_details(migration_id):
    """
    Exibe os detalhes e o log completo de uma tarefa de migração.
    """
    migration = Migration.query.get_or_404(migration_id)
    log_content = "Arquivo de log não encontrado ou vazio."
    
    if migration.log_path and migration.log_file:
        log_filepath = os.path.join(migration.log_path, migration.log_file)
        try:
            with open(log_filepath, 'r', encoding='utf-8', errors='ignore') as f:
                f.seek(0, os.SEEK_END)
                file_size = f.tell()
                # Limite elevado para 50MB para exibir logs extensos sem truncamento
                max_bytes = 50 * 1024 * 1024
                if file_size > max_bytes and not request.args.get('full'):
                    f.seek(file_size - max_bytes)
                    log_content = "... [LOG TRUNCADO DEVIDO AO TAMANHO EXCESSIVO (>50MB) - Baixe o arquivo completo via botão abaixo] ...\n" + f.read()
                else:
                    f.seek(0)
                    log_content = f.read()
        except FileNotFoundError:
            db_logs = Log.query.filter_by(task_id=migration.task_id).order_by(Log.timestamp).all()
            if db_logs:
                from app.utils import get_local_datetime
                log_content = f"AVISO: Arquivo de log físico não encontrado em '{log_filepath}'.\n"
                log_content += "Exibindo logs recuperados do banco de dados (tabela Logs):\n\n"
                for log in db_logs:
                    local_ts = get_local_datetime(log.timestamp)
                    ts_str = local_ts.strftime('%Y-%m-%d %H:%M:%S') if local_ts else log.timestamp.strftime('%Y-%m-%d %H:%M:%S')
                    log_content += f"[{ts_str}] [{log.level}] {log.message}\n"
            else:
                log_content = f"Erro: Arquivo de log '{log_filepath}' não foi encontrado no servidor."

    return render_template('migration_details.html', migration=migration, log_content=log_content)

@bp.route('/api/migration/<int:migration_id>/status')
@login_required
def api_migration_status(migration_id):
    """Retorna o status, duração e logs atuais de uma migração em tempo real."""
    migration = Migration.query.get_or_404(migration_id)
    log_content = "Arquivo de log não encontrado ou vazio."
    
    if migration.log_path and migration.log_file:
        log_filepath = os.path.join(migration.log_path, migration.log_file)
        try:
            with open(log_filepath, 'r', encoding='utf-8', errors='ignore') as f:
                f.seek(0, os.SEEK_END)
                file_size = f.tell()
                max_bytes = 50 * 1024 * 1024
                if file_size > max_bytes and not request.args.get('full'):
                    f.seek(file_size - max_bytes)
                    log_content = "... [LOG TRUNCADO DEVIDO AO TAMANHO EXCESSIVO (>50MB)] ...\n" + f.read()
                else:
                    f.seek(0)
                    log_content = f.read()
        except FileNotFoundError:
            db_logs = Log.query.filter_by(task_id=migration.task_id).order_by(Log.timestamp).all()
            if db_logs:
                from app.utils import get_local_datetime
                log_content = f"AVISO: Arquivo de log físico não encontrado em '{log_filepath}'.\n"
                log_content += "Exibindo logs recuperados do banco de dados (tabela Logs):\n\n"
                for log in db_logs:
                    local_ts = get_local_datetime(log.timestamp)
                    ts_str = local_ts.strftime('%Y-%m-%d %H:%M:%S') if local_ts else log.timestamp.strftime('%Y-%m-%d %H:%M:%S')
                    log_content += f"[{ts_str}] [{log.level}] {log.message}\n"
            else:
                log_content = f"Erro: Arquivo de log '{log_filepath}' não foi encontrado no servidor."
    else:
        db_logs = Log.query.filter_by(task_id=migration.task_id).order_by(Log.timestamp).all()
        if db_logs:
            from app.utils import get_local_datetime
            log_content = "Exibindo logs recuperados do banco de dados (tabela Logs):\n\n"
            for log in db_logs:
                local_ts = get_local_datetime(log.timestamp)
                ts_str = local_ts.strftime('%Y-%m-%d %H:%M:%S') if local_ts else log.timestamp.strftime('%Y-%m-%d %H:%M:%S')
                log_content += f"[{ts_str}] [{log.level}] {log.message}\n"

    from app.utils import get_local_datetime
    local_started = migration.started_at_local
    local_finished = migration.finished_at_local

    return jsonify({
        'status': migration.status,
        'started_at': local_started.strftime('%d/%m/%Y %H:%M:%S') if local_started else 'N/A',
        'finished_at': local_finished.strftime('%d/%m/%Y %H:%M:%S') if local_finished else 'N/A',
        'duration': migration.duration or 'N/A',
        'percentage': migration.percentage,
        'log_content': log_content
    })

@bp.route('/download_migration_log/<int:migration_id>')
@login_required
def download_migration_log(migration_id):
    """Serve o arquivo de log de uma migração ou reconstrói a partir do banco de dados caso não exista no disco."""
    migration = Migration.query.get_or_404(migration_id)
    
    # 1. Tenta servir o arquivo físico no disco se ele existir e tiver conteúdo
    if migration.log_path and migration.log_file:
        log_filepath = os.path.join(migration.log_path, migration.log_file)
        if os.path.exists(log_filepath) and os.path.getsize(log_filepath) > 0:
            return send_from_directory(directory=migration.log_path, path=migration.log_file, as_attachment=True)

    # 2. Se o arquivo físico não existe ou está zerado, recria a partir dos registros na tabela Log do banco de dados
    db_logs = Log.query.filter_by(task_id=migration.task_id).order_by(Log.timestamp).all()
    if not db_logs:
        abort(404, description="Arquivo de log físico não encontrado e nenhum registro salvo no banco de dados.")

    started_str = migration.started_at_local.strftime('%d/%m/%Y %H:%M:%S') if migration.started_at_local else 'N/A'
    finished_str = migration.finished_at_local.strftime('%d/%m/%Y %H:%M:%S') if migration.finished_at_local else 'N/A'
    log_text = f"=== LOG RECONSTRUÍDO DO BANCO DE DADOS (Migração #{migration.id} - Task ID: {migration.task_id}) ===\n"
    log_text += f"Origem: {migration.source_server_name}/{migration.source_database_name}\n"
    log_text += f"Destino: {migration.destination_server_name}/{migration.new_db_name}\n"
    log_text += f"Status: {migration.status}\n"
    log_text += f"Iniciado em: {started_str}\n"
    log_text += f"Finalizado em: {finished_str}\n"
    log_text += "=" * 70 + "\n\n"

    from app.utils import get_local_datetime
    for log in db_logs:
        local_ts = get_local_datetime(log.timestamp)
        ts_str = local_ts.strftime('%Y-%m-%d %H:%M:%S') if local_ts else log.timestamp.strftime('%Y-%m-%d %H:%M:%S')
        log_text += f"[{ts_str}] [{log.level}] {log.message}\n"

    # Salva o log recriado no disco para futuras consultas
    if migration.log_path and migration.log_file:
        try:
            os.makedirs(migration.log_path, exist_ok=True)
            with open(os.path.join(migration.log_path, migration.log_file), 'w', encoding='utf-8') as f_rec:
                f_rec.write(log_text)
        except Exception as e_rec:
            print(f"Aviso ao recriar arquivo de log no disco: {e_rec}", flush=True)

    filename = migration.log_file if migration.log_file else f"migration_{migration.id}.log"
    return Response(
        log_text,
        mimetype="text/plain",
        headers={"Content-disposition": f"attachment; filename={filename}"}
    )

@bp.route('/api/migration/<int:migration_id>/regenerate_log', methods=['POST'])
@login_required
def regenerate_migration_log(migration_id):
    """Regera o arquivo de log no disco a partir dos dados gravados na tabela Log do banco de dados."""
    migration = Migration.query.get_or_404(migration_id)
    db_logs = Log.query.filter_by(task_id=migration.task_id).order_by(Log.timestamp).all()
    
    if not db_logs:
        return jsonify({'status': 'error', 'message': 'Nenhum registro de log encontrado no banco de dados para esta tarefa.'}), 404

    from app.utils import get_local_datetime
    started_str = migration.started_at_local.strftime('%d/%m/%Y %H:%M:%S') if migration.started_at_local else 'N/A'
    finished_str = migration.finished_at_local.strftime('%d/%m/%Y %H:%M:%S') if migration.finished_at_local else 'N/A'

    log_text = f"=== LOG RECONSTRUÍDO DO BANCO DE DADOS (Migração #{migration.id} - Task ID: {migration.task_id}) ===\n"
    log_text += f"Origem: {migration.source_server_name}/{migration.source_database_name}\n"
    log_text += f"Destino: {migration.destination_server_name}/{migration.new_db_name}\n"
    log_text += f"Status: {migration.status}\n"
    log_text += f"Iniciado em: {started_str}\n"
    log_text += f"Finalizado em: {finished_str}\n"
    log_text += "=" * 70 + "\n\n"

    for log in db_logs:
        local_ts = get_local_datetime(log.timestamp)
        ts_str = local_ts.strftime('%Y-%m-%d %H:%M:%S') if local_ts else log.timestamp.strftime('%Y-%m-%d %H:%M:%S')
        log_text += f"[{ts_str}] [{log.level}] {log.message}\n"

    if not migration.log_path:
        base_backup_dir = get_config('local_backup_path', '/app/backups')
        migration.log_path = os.path.join(base_backup_dir, 'migrations')
    if not migration.log_file:
        migration.log_file = f"migration_{migration.id}.log"

    os.makedirs(migration.log_path, exist_ok=True)
    filepath = os.path.join(migration.log_path, migration.log_file)
    with open(filepath, 'w', encoding='utf-8') as f:
        f.write(log_text)

    db.session.commit()
    return jsonify({
        'status': 'success', 
        'message': 'Log regerado com sucesso no disco a partir dos registros do banco de dados!',
        'filepath': filepath
    })

@bp.route('/api/table_exports', methods=['GET'])
@login_required
def api_table_exports():
    """Retorna o histórico de exportações de tabelas em JSON para o Console SQL e abas."""
    try:
        ensure_table_exports_table()
        from sqlalchemy.orm import joinedload
        query = TableExport.query.options(joinedload(TableExport.server)).order_by(TableExport.created_at.desc())
        if not current_user.is_administrator:
            accessible_server_ids = [s.id for s in current_user.accessible_servers.all()]
            query = query.filter(TableExport.server_id.in_(accessible_server_ids))
        
        exports_list = query.limit(100).all()
        res = []
        for exp in exports_list:
            item = exp.to_dict()
            item['created_at'] = format_datetime(exp.created_at)
            res.append(item)
        return jsonify(res)
    except Exception as e:
        current_app.logger.error(f"Erro em api_table_exports: {e}")
        return jsonify({'error': str(e)}), 500

@bp.route('/api/export_table', methods=['POST'])
@login_required
def api_export_table():
    """Rota nativa para exportar uma tabela (independente de plugins)."""
    ensure_table_exports_table()
    data = request.json or {}
    server_id = data.get('server_id')
    db_name = data.get('db_name')
    schema_name = data.get('schema_name')
    table_name = data.get('table_name')
    export_format = data.get('export_format')

    if not all([server_id, db_name, table_name, export_format]):
        return jsonify({'status': 'error', 'message': 'Faltam parâmetros obrigatórios.'}), 400

    from app.services import run_export_table_task
    try:
        export_entry = run_export_table_task(
            current_app._get_current_object(),
            str(server_id).strip(),
            db_name,
            schema_name,
            table_name,
            export_format
        )
        if not export_entry:
            return jsonify({'status': 'error', 'message': 'Servidor não encontrado ou erro ao gerar tarefa.'}), 400
        
        entry_dict = export_entry.to_dict()
        entry_dict['created_at'] = format_datetime(export_entry.created_at)
        return jsonify({
            'status': 'success', 
            'message': 'Exportação iniciada.', 
            'export_details': entry_dict
        })
    except Exception as e:
        current_app.logger.error(f"Erro ao iniciar exportação de tabela: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500

@bp.route('/api/download_export/<int:export_id>')
@login_required
def download_export_native(export_id):
    """Rota nativa para baixar arquivos exportados."""
    export_entry = TableExport.query.get_or_404(export_id)
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    export_dir = export_entry.destination_path or os.path.join(base_backup_dir, 'table_exports')
    
    if not os.path.exists(os.path.join(export_dir, export_entry.filename)):
        fallback_dir = os.path.join(current_app.instance_path, 'table_exports')
        if os.path.exists(os.path.join(fallback_dir, export_entry.filename)):
            export_dir = fallback_dir
        else:
            abort(404, description='Arquivo de exportação não encontrado no disco.')
            
    return send_from_directory(directory=export_dir, path=export_entry.filename, as_attachment=True)
