import os
from flask import Blueprint

# Cria o Blueprint isolado para este plugin
ai_chatbot_bp = Blueprint(
    'ai_chatbot', 
    __name__, 
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    url_prefix='/ai'
)

# Importa as rotas para registrá-las no Blueprint
from . import routes

def init_plugin(app):
    """Função obrigatória chamada pelo orquestrador no plugin_manager.py."""
    # 1. Registra as rotas e pasta estática
    app.register_blueprint(ai_chatbot_bp)
    
    # 2. Injeta as interfaces no HTML da base
    if 'PLUGIN_WIDGETS' not in app.config:
        app.config['PLUGIN_WIDGETS'] = []
    if 'SIDEBAR_MENUS' not in app.config:
        app.config['SIDEBAR_MENUS'] = []
        
    app.config['PLUGIN_WIDGETS'].append('ai_widget.html')
    
    app.config['SIDEBAR_MENUS'].append({
        'name': 'Assistente IA',
        'icon': '<svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 10V3L4 14h7v7l9-11h-7z"></path></svg>',
        'url': '#',
        'onclick': 'window.toggleChatBubble()'
    })
    
    app.logger.info("Plugin AI Chatbot carregado com sucesso!")