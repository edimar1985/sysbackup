from flask import Blueprint, jsonify, redirect, url_for, flash
from flask_login import login_required, current_user
from app.models import db, Server, AuditLog

servers_bp = Blueprint('servers', __name__)

@servers_bp.route('/api/list_servers_debug')
@login_required
def list_servers_debug():
    """Rota de debug para listar IDs dos servidores quando a UI falha."""
    servers = Server.query.all()
    return jsonify([{'name': s.name, 'id': s.id} for s in servers])

@servers_bp.route('/server/delete/<string:server_id>', methods=['POST'])
@login_required
def delete_server(server_id):
    from flask import current_app, request
    from app.routes.servers.agent import delete_server_and_dependencies

    server = Server.query.get_or_404(server_id)
    server_name = server.name
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json

    try:
        audit_log = AuditLog(
            user_id=current_user.id,
            action='delete_server',
            target_type='Server',
            target_id=server_id,
            details={'name': server_name},
        )
        db.session.add(audit_log)
        delete_server_and_dependencies(server)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(f"Erro ao excluir servidor {server_id} ({server_name}): {e}")
        if is_ajax:
            return jsonify({'status': 'error', 'message': f'Erro ao excluir servidor: {str(e)}'}), 500
        flash(f'Erro ao excluir servidor: {str(e)}', 'error')
        return redirect(url_for('main.index'))

    if is_ajax:
        return jsonify({'status': 'success', 'message': f'Servidor "{server_name}" excluído com sucesso.'})

    flash('Servidor excluído com sucesso.', 'success')
    return redirect(url_for('main.index'))