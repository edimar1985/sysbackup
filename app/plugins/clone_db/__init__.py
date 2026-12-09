import os
from flask import Blueprint

clone_db_bp = Blueprint(
    'clone_db_plugin', 
    __name__, 
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    url_prefix='/clone_db'
)

from . import routes

def init_plugin(app):
    app.register_blueprint(clone_db_bp)

    if 'PLUGIN_TABS' not in app.config:
        app.config['PLUGIN_TABS'] = []
        
    app.config['PLUGIN_TABS'].append({
        'id': 'cloneDb',
        'name': 'Move DB (Clonagem)',
        'icon': '<svg width="15" height="15" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 7h12m0 0l-4-4m4 4l-4 4m0 6H4m0 0l4 4m-4-4l4-4" /></svg>',
        'template': 'clone_db_tab.html',
        'admin_only': False,
        'group': 'Operações',
        'divisor': 'Operações'
    })

    app.logger.info("Plugin Clone DB carregado com sucesso!")