import os
from flask import Blueprint

explorer_bp = Blueprint(
    'explorer_plugin', 
    __name__, 
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    url_prefix='/explorer'
)

from . import routes

def init_plugin(app):
    app.register_blueprint(explorer_bp)

    if 'PLUGIN_TABS' not in app.config:
        app.config['PLUGIN_TABS'] = []
        
    app.config['PLUGIN_TABS'].append({
        'id': 'explorer',
        'name': 'Explorer (Mounts)',
        'icon': '<svg width="15" height="15" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 7v10a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2h-6l-2-2H5a2 2 0 00-2 2z" /></svg>',
        'template': 'explorer_tab.html',
        'admin_only': True
    })

    app.logger.info("Plugin Explorer carregado com sucesso!")