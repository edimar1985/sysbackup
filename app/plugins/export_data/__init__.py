import os
from flask import Blueprint

export_data_bp = Blueprint(
    'export_data_plugin', 
    __name__, 
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    url_prefix='/export_data'
)

from . import routes

def init_plugin(app):
    app.register_blueprint(export_data_bp)

    if 'PLUGIN_TABS' not in app.config:
        app.config['PLUGIN_TABS'] = []
        
    app.config['PLUGIN_TABS'].append({
        'id': 'exportData',
        'name': 'Exportar Dados',
        'icon': '<svg width="15" height="15" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" /></svg>',
        'template': 'export_data_tab.html',
        'admin_only': False
    })

    app.logger.info("Plugin Export Data carregado com sucesso!")