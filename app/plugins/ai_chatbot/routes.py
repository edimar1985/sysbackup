import json
import datetime
from flask import jsonify, request, current_app
from flask_login import login_required, current_user
from . import ai_chatbot_bp

# Importa models e helpers da aplicação base
from app.models import db, Server, Backup, AuditLog
from app.ai_routes import _get_ai_client_helper, _query_ai

@ai_chatbot_bp.route('/api/chat_command', methods=['POST'])
@login_required
def chat_command():
    """Processa comandos em linguagem natural via Chat."""
    user_input = request.json.get('message')
    if not user_input: return jsonify({'error': 'Mensagem vazia'}), 400

    servers = Server.query.all()
    recent_backups = Backup.query.order_by(Backup.created_at.desc()).limit(20).all()
    
    context = {
        "current_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "servers": [{"id": s.id, "name": s.name, "env": s.environment} for s in servers],
        "recent_backups": [
            {
                "id": b.id,
                "server": b.server.name if b.server else "Unknown",
                "db": b.database_name,
                "date": b.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                "status": b.status,
                "filename": b.filename
            } for b in recent_backups
        ]
    }

    history_logs = AuditLog.query.filter_by(
        user_id=current_user.id, 
        action='chat_interaction'
    ).order_by(AuditLog.timestamp.desc()).limit(10).all()
    
    history_text = ""
    if history_logs:
        history_logs.reverse()
        history_text = "HISTÓRICO RECENTE:\n"
        for log in history_logs:
            if log.details and isinstance(log.details, dict):
                u_msg = log.details.get('user_message', '')
                a_msg = log.details.get('ai_message', '')
                if u_msg: history_text += f"User: {u_msg}\n"
                if a_msg: history_text += f"Assistant: {a_msg}\n"
        history_text += "\n"

    client, provider = _get_ai_client_helper()
    if not client: return jsonify({'intent': 'ERROR', 'message': 'IA não configurada no sistema.'})

    prompt = f"""
    Você é um assistente especialista do Backup Database Manager.
    CONTEXTO DO SISTEMA: {json.dumps(context, indent=2)}
    {history_text}
    USUÁRIO ATUAL: "{user_input}"
    INSTRUÇÕES:
    Identifique a intenção: EXECUTE_BACKUP, EXECUTE_RESTORE, EXECUTE_MIGRATION, SETUP_RESTORE, EXPLAIN, CHAT.
    Responda em JSON estrito: {{ "intent": "...", "message": "Texto em Markdown", "data": {{ ... }} }}
    """
    
    try:
        response_text = _query_ai(client, provider, prompt)
        if "```json" in response_text: response_text = response_text.split("```json")[1].split("```")[0].strip()
        elif "```" in response_text: response_text = response_text.split("```")[1].split("```")[0].strip()
        
        response_data = json.loads(response_text)

        try:
            audit_log = AuditLog(user_id=current_user.id, action='chat_interaction', target_type='Chatbot', target_id=0, details={'user_message': user_input, 'ai_intent': response_data.get('intent'), 'ai_message': response_data.get('message')})
            db.session.add(audit_log)
            db.session.commit()
        except Exception: pass
        return jsonify(response_data)
    except Exception as e:
        return jsonify({'intent': 'EXPLAIN', 'message': f'Não entendi ou houve um erro: {str(e)}'})