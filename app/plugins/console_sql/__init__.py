import os
from flask import Blueprint

console_sql_bp = Blueprint(
    'console_sql_plugin', 
    __name__, 
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    url_prefix='/console_sql'
)

from . import routes

def init_plugin(app):
    app.register_blueprint(console_sql_bp)

    if 'PLUGIN_TABS' not in app.config:
        app.config['PLUGIN_TABS'] = []
        
    app.config['PLUGIN_TABS'].append({
        'id': 'sqlConsole',
        'name': 'Console SQL',
        'icon': '<svg width="15" height="15" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10 20l4-16m4 4l4 4-4 4M6 16l-4-4 4-4" /></svg>',
        'template': 'sql_console_tab.html',
        'admin_only': True
    })

    app.logger.info("Plugin Console SQL carregado com sucesso!")