import os
import time
import shutil
import json
import datetime
from flask import render_template, redirect, url_for, current_app, jsonify, request, send_from_directory, after_this_request, Response, flash
from flask_login import login_required
from sqlalchemy.orm import joinedload

from app.models import db, Backup, Restore, Migration, TableExport, BackupExplorer, Log
from app.routes import bp, admin_required
from app.routes.dashboard import format_datetime


@bp.route('/download_log/<int:backup_id>')
@login_required
def download_log(backup_id):
    """
    Serve um arquivo de log de backup para download.
    """
    backup = Backup.query.get_or_404(backup_id)
    
    if not backup.destination_path or not backup.log_file:
        flash('Caminho do log não encontrado para este backup.', 'error')
        return redirect(url_for('main.index'))

    log_path_subdir = os.path.join(os.path.abspath(backup.destination_path), backup.filename, backup.log_file)
    log_path_flat = os.path.join(os.path.abspath(backup.destination_path), backup.log_file)
    original_dir_name = backup.log_file.replace('.log', '') if backup.log_file else ''
    log_path_restic_fix = os.path.join(os.path.abspath(backup.destination_path), original_dir_name, backup.log_file)
    
    final_log_path = log_path_subdir
    if not os.path.exists(final_log_path):
        if original_dir_name and os.path.exists(log_path_restic_fix):
            final_log_path = log_path_restic_fix
        elif os.path.exists(log_path_flat):
            final_log_path = log_path_flat

    if final_log_path and os.path.exists(final_log_path):
        return send_from_directory(directory=os.path.dirname(final_log_path), path=os.path.basename(final_log_path), as_attachment=True)
    else:
        flash(f'Arquivo de log "{backup.log_file}" não encontrado no diretório esperado.', 'error')
        return redirect(url_for('main.index'))


@bp.route('/backup_details/<int:backup_id>')
@login_required
def backup_details(backup_id):
    """Exibe os detalhes e o log completo de um backup."""
    backup = Backup.query.get_or_404(backup_id)
    log_content = "Arquivo de log não encontrado ou vazio."
    
    if backup.destination_path and backup.log_file:
        log_path_subdir = os.path.join(os.path.abspath(backup.destination_path), backup.filename, backup.log_file)
        log_path_flat = os.path.join(os.path.abspath(backup.destination_path), backup.log_file)
        original_dir_name = backup.log_file.replace('.log', '')
        log_path_restic_fix = os.path.join(os.path.abspath(backup.destination_path), original_dir_name, backup.log_file)
        
        log_filepath = log_path_subdir
        if not os.path.exists(log_filepath):
            if os.path.exists(log_path_restic_fix):
                log_filepath = log_path_restic_fix
            else:
                log_filepath = log_path_flat

        try:
            with open(log_filepath, 'r', encoding='utf-8') as f:
                log_content = f.read()
        except FileNotFoundError:
            db_logs = Log.query.filter_by(task_id=backup.task_id).order_by(Log.timestamp).all()
            if db_logs:
                log_content = f"AVISO: Arquivo de log físico não encontrado em '{log_filepath}'.\n"
                log_content += "Exibindo logs recuperados do banco de dados (tabela Logs):\n\n"
                for log in db_logs:
                    log_content += f"[{log.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] [{log.level}] {log.message}\n"
            elif backup.status in ['Pending', 'Queued']:
                log_content = f"Aguardando início do backup...\nStatus atual: {backup.status}\nO log será atualizado assim que a tarefa for iniciada pelo worker do Celery."
            else:
                log_content = f"Erro: Arquivo de log '{log_filepath}' não foi encontrado no servidor e não há registros no banco."
    
    return render_template('backup_details.html', backup=backup, log_content=log_content)


@bp.route('/decrypt_download/<int:backup_id>')
@login_required
def decrypt_download(backup_id):
    """
    Descriptografa um backup temporariamente e oferece o download.
    """
    backup = Backup.query.get_or_404(backup_id)
    
    backup_dir = os.path.abspath(backup.destination_path)
    filename = backup.filename
    local_filepath = os.path.join(backup_dir, filename)
    
    if not os.path.exists(local_filepath):
        if getattr(backup, 'encryption_enabled', False):
             if os.path.exists(local_filepath + '.enc'):
                 local_filepath += '.enc'
                 filename += '.enc'
             elif os.path.exists(local_filepath + '.zip.enc'):
                 local_filepath += '.zip.enc'
                 filename += '.zip.enc'
        elif os.path.exists(local_filepath + '.zip'):
             local_filepath += '.zip'
             filename += '.zip'

    file_to_process = None
    is_temp_download = False

    if os.path.exists(local_filepath):
        file_to_process = local_filepath
    elif backup.cloud_storage:
        try:
            from app.cloud_service import download_backup_from_cloud
            temp_dir = os.path.join(current_app.instance_path, 'temp')
            os.makedirs(temp_dir, exist_ok=True)
            file_to_process = download_backup_from_cloud(backup, temp_dir)
            is_temp_download = True
            filename = os.path.basename(file_to_process)
            current_app.logger.info(f"Backup {backup.id} baixado da nuvem para: {file_to_process}")
        except Exception as e:
            current_app.logger.error(f"Erro ao baixar da nuvem: {e}")
            flash(f'Backup não encontrado localmente e erro ao baixar da nuvem: {e}', 'error')
            return redirect(url_for('main.index'))
    else:
        flash('Arquivo de backup não encontrado localmente e nuvem não configurada.', 'error')
        return redirect(url_for('main.index'))

    try:
        final_path = file_to_process
        final_name = filename

        if os.path.isdir(file_to_process):
            temp_dir = os.path.join(current_app.instance_path, 'temp')
            os.makedirs(temp_dir, exist_ok=True)
            zip_path = os.path.join(temp_dir, f"{backup.filename}.zip")
            shutil.make_archive(os.path.join(temp_dir, backup.filename), 'zip', file_to_process)
            
            final_path = zip_path
            final_name = f"{backup.filename}.zip"
            
            @after_this_request
            def remove_zip(response):
                try: os.remove(zip_path)
                except: pass
                return response

        elif getattr(backup, 'encryption_enabled', False) or filename.endswith('.enc'):
            from app.services import decrypt_file, calculate_file_hash
            
            if backup.checksum:
                current_hash = calculate_file_hash(file_to_process)
                if current_hash != backup.checksum:
                    raise Exception("Erro de integridade: Checksum inválido.")

            temp_dir = os.path.join(current_app.instance_path, 'temp')
            os.makedirs(temp_dir, exist_ok=True)
            
            dec_name = filename.replace('.enc', '')
            if not dec_name.endswith('.zip'): dec_name += '.zip'
            dec_path = os.path.join(temp_dir, dec_name)

            enc_key = os.environ.get('BACKUP_ENCRYPTION_KEY', current_app.config['ENCRYPTION_KEY'])
            decrypt_file(file_to_process, dec_path, enc_key)
            
            final_path = dec_path
            final_name = dec_name
            
            @after_this_request
            def remove_dec(response):
                try: os.remove(dec_path)
                except: pass
                if is_temp_download:
                    try: os.remove(file_to_process)
                    except: pass
                return response
        
        else:
            if is_temp_download:
                @after_this_request
                def remove_temp(response):
                    try: os.remove(file_to_process)
                    except: pass
                    return response

        return send_from_directory(directory=os.path.dirname(final_path), path=os.path.basename(final_path), as_attachment=True, download_name=final_name)

    except Exception as e:
        if is_temp_download and os.path.exists(file_to_process):
            try: os.remove(file_to_process)
            except: pass
        flash(f'Erro ao processar download: {str(e)}', 'error')
        return redirect(url_for('main.index'))


@bp.route('/progress/<string:task_id>')
@login_required
def progress(task_id):
    """
    Endpoint de Server-Sent Events (SSE) para monitorar o progresso de uma tarefa.
    """
    app_obj = current_app._get_current_object()
    from app import services
    def generate(app_context):
        while True:
            task_data = None
            should_break = False

            with app_context.app_context():
                backup = Backup.query.options(joinedload(Backup.server), joinedload(Backup.cloud_storage)).filter_by(task_id=task_id).first()
                restore = Restore.query.options(joinedload(Restore.server)).filter_by(task_id=task_id).first()
                migration = Migration.query.options(joinedload(Migration.source_server), joinedload(Migration.destination_server)).filter_by(task_id=task_id).first()
                table_export = TableExport.query.options(joinedload(TableExport.server)).filter_by(task_id=task_id).first()
                explorer = BackupExplorer.query.filter_by(task_id=task_id).first()
                task_object = backup or restore or migration or table_export or explorer
            
                if not task_object:
                    data = {'status': 'Not Found', 'message': 'Tarefa não encontrada.'}
                    yield f"data: {json.dumps(data)}\n\n"
                    break

                task_dict = task_object.to_dict()
                
                if 'created_at' in task_dict and task_object.created_at:
                    task_dict['created_at'] = format_datetime(task_object.created_at)
                if 'started_at' in task_dict and task_object.started_at:
                    task_dict['started_at'] = format_datetime(task_object.started_at)
                if 'finished_at' in task_dict and task_object.finished_at:
                    task_dict['finished_at'] = format_datetime(task_object.finished_at)
                if hasattr(task_object, 'expires_at') and task_object.expires_at:
                    task_dict['expires_at'] = format_datetime(task_object.expires_at)

                if backup:
                    task_dict['type'] = 'backup'
                elif restore:
                    task_dict['type'] = 'restore'
                elif migration:
                    task_dict['type'] = 'migration'
                    task_dict['backup_share_path'] = migration.backup_share_path
                elif table_export:
                    task_dict['type'] = 'export'
                elif explorer:
                    task_dict['type'] = 'explorer'
                
                task_data = json.dumps(task_dict)

                if task_object.status in ['Success', 'Failed', 'Cancelled'] and task_id not in services.tasks:
                    should_break = True

            if task_data:
                yield f"data: {task_data}\n\n"

            if should_break:
                time.sleep(1)
                break

            time.sleep(2)

    return Response(generate(app_obj), mimetype='text/event-stream')


@bp.route('/api/backup_upload_progress/<int:backup_id>')
@login_required
def backup_upload_progress(backup_id):
    """Retorna o progresso detalhado do upload multipart (partes enviadas)."""
    backup = Backup.query.get_or_404(backup_id)
    base_path = os.path.join(backup.destination_path, backup.filename)
    possible_paths = [
        f"{base_path}.zip.s3state",
        f"{base_path}.zip.upload_history",
        f"{base_path}.s3state",
        f"{base_path}.upload_history",
        f"{base_path}.enc.s3state",
        f"{base_path}.enc.upload_history",
        f"{base_path}.zip.enc.s3state",
        f"{base_path}.zip.enc.upload_history"
    ]
    
    state_file = None
    for p in possible_paths:
        if os.path.exists(p):
            state_file = p
            break
            
    if not state_file:
        return jsonify({'status': 'no_state', 'message': 'Upload não iniciado ou já concluído.'})
        
    try:
        with open(state_file, 'r') as f:
            state = json.load(f)
            
        if state.get('status') == 'completed':
            return jsonify({
                'status': 'completed',
                'file_size': state.get('file_size'),
                'total_bytes_sent': state.get('total_bytes_sent'),
                'duration': state.get('duration'),
                'avg_speed': state.get('avg_speed'),
                'finished_at': state.get('finished_at'),
                'total_parts': state.get('parts_count', 1),
                'uploaded_parts': list(range(1, state.get('parts_count', 1) + 1)),
                'percent': 100
            })
            
        file_size = state.get('file_size', 0)
        chunk_size = state.get('chunk_size', 100 * 1024 * 1024)
        total_parts = (file_size + chunk_size - 1) // chunk_size
        uploaded_parts = [p['PartNumber'] for p in state.get('parts', [])]
        
        return jsonify({
            'status': 'uploading',
            'total_parts': total_parts,
            'uploaded_parts': uploaded_parts,
            'percent': int((len(uploaded_parts) / total_parts) * 100) if total_parts > 0 else 0,
            'chunk_size': chunk_size
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)})


@bp.route('/api/test_backup_cycle', methods=['POST'])
@admin_required
def test_backup_cycle():
    """Dispara um teste de ciclo de backup (Full/Diff/Log) para validação."""
    server_id = request.json.get('server_id')
    if not server_id:
        return jsonify({'status': 'error', 'message': 'Server ID obrigatório.'}), 400

    from app import services
    try:
        results = services.run_backup_cycle_test(current_app._get_current_object(), server_id)
        return jsonify({'status': 'success', 'message': 'Ciclo de teste iniciado.', 'details': results})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@bp.route('/api/test_restore_safety', methods=['POST'])
@admin_required
def test_restore_safety():
    """Simula falha no restore para validar preservação do banco."""
    server_id = request.json.get('server_id')
    if not server_id: return jsonify({'status': 'error', 'message': 'Server ID required'}), 400
    
    from app import services
    try:
        result = services.run_restore_safety_test(current_app._get_current_object(), server_id)
        return jsonify({'status': 'success', 'details': result})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
