import os
from flask import Blueprint
from flask_login import current_user
from app.models import SandboxTest

sandbox_bp = Blueprint(
    'sandbox_plugin', 
    __name__, 
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    url_prefix='/sandbox'
)

from . import routes

def init_plugin(app):
    app.register_blueprint(sandbox_bp)

    if 'PLUGIN_TABS' not in app.config:
        app.config['PLUGIN_TABS'] = []
        
    app.config['PLUGIN_TABS'].append({
        'id': 'sandbox',
        'name': 'Sandbox (QA)',
        'icon': '<svg width="15" height="15" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9.75 17L9 20l-1 1h8l-1-1-.75-3M3 13h18M5 17h14a2 2 0 002-2V5a2 2 0 00-2-2H5a2 2 0 00-2 2v10a2 2 0 002 2z"></path></svg>',
        'template': 'sandbox_plugin_tab.html',
        'admin_only': True
    })

    @app.context_processor
    def inject_sandbox_data():
        if current_user.is_authenticated and current_user.is_administrator:
            tests = SandboxTest.query.order_by(SandboxTest.created_at.desc()).limit(50).all()
            tests_dict = []
            for t in tests:
                t_data = t.to_dict()
                t_data['created_at'] = t.created_at.strftime('%d/%m/%Y %H:%M:%S') if t.created_at else ''
                tests_dict.append(t_data)
            return dict(sandbox_tests=tests_dict)
        return dict(sandbox_tests=[])

    app.logger.info("Plugin Sandbox (QA) carregado com sucesso!")