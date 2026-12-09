import os
from flask import Blueprint

data_migration_bp = Blueprint(
    'data_migration_plugin', 
    __name__, 
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    url_prefix='/data_migration'
)

from . import routes

def init_plugin(app):
    app.register_blueprint(data_migration_bp)

    if 'PLUGIN_TABS' not in app.config:
        app.config['PLUGIN_TABS'] = []
        
    app.config['PLUGIN_TABS'].append({
        'id': 'dataMigration',
        'name': 'Migração de Dados (Heterogênea)',
        'icon': '<svg width="15" height="15" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19.428 15.428a2 2 0 00-1.022-.547l-2.384-.477a6 6 0 00-3.86.517l-.318.158a6 6 0 01-3.86.517L6.05 15.21a2 2 0 00-1.806.547M8 4h8l-1 1v5.172a2 2 0 00.586 1.414l5 5c1.26 1.26.367 3.414-1.415 3.414H4.828c-1.782 0-2.674-2.154-1.414-3.414l5-5A2 2 0 009 10.172V5L8 4z"></path></svg>',
        'template': 'data_migration_tab.html',
        'admin_only': True
    })

    app.logger.info("Plugin Migração de Dados (Heterogênea) carregado com sucesso!")