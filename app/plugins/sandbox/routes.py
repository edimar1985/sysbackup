import os
from flask import jsonify, current_app, send_from_directory, render_template, abort
from flask_login import login_required, current_user
from . import sandbox_bp
from app.models import SandboxTest
from app.services import run_sandbox_test_task

@sandbox_bp.route('/trigger', methods=['POST'])
@login_required
def trigger_sandbox_test():
    """Dispara manualmente um teste de sandbox."""
    if not current_user.is_administrator:
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403
        
    try:
        test_entry = run_sandbox_test_task(current_app._get_current_object())
        if not test_entry:
            return jsonify({'status': 'error', 'message': 'Nenhum backup elegível encontrado.'}), 404
            
        return jsonify({'status': 'success', 'message': 'Teste de Sandbox iniciado.', 'test_id': test_entry.id})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@sandbox_bp.route('/download_log/<int:test_id>')
@login_required
def download_sandbox_log(test_id):
    """Serve o arquivo de log de um teste de sandbox."""
    if not current_user.is_administrator: abort(403)
    test = SandboxTest.query.get_or_404(test_id)
    log_dir = os.path.join(current_app.instance_path, 'logs', 'sandbox')
    if not test.log_file: abort(404, description="Log não encontrado.")
    return send_from_directory(directory=log_dir, path=test.log_file, as_attachment=True)

@sandbox_bp.route('/details/<int:test_id>')
@login_required
def sandbox_details(test_id):
    """Exibe os detalhes e o log completo de um teste de sandbox."""
    if not current_user.is_administrator: abort(403)
    test = SandboxTest.query.get_or_404(test_id)
    log_content = "Arquivo de log não encontrado ou vazio."
    if test.log_file:
        log_filepath = os.path.join(current_app.instance_path, 'logs', 'sandbox', test.log_file)
        try:
            with open(log_filepath, 'r', encoding='utf-8') as f: log_content = f.read()
        except FileNotFoundError: log_content = f"Erro: Arquivo '{log_filepath}' não encontrado."
    return render_template('sandbox_details.html', test=test, log_content=log_content)