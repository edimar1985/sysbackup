import os
from flask import Blueprint
from flask_login import current_user
from app.models import MaskingPolicy

masking_bp = Blueprint(
    'masking_plugin', 
    __name__, 
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static'),
    url_prefix='/masking'
)

def init_plugin(app):
    app.register_blueprint(masking_bp)

    if 'PLUGIN_TABS' not in app.config:
        app.config['PLUGIN_TABS'] = []
        
    app.config['PLUGIN_TABS'].append({
        'id': 'masking',
        'name': 'Mascaramento (LGPD)',
        'icon': '<svg width="15" height="15" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z"></path></svg>',
        'template': 'masking_plugin_tab.html',
        'admin_only': True
    })

    @app.context_processor
    def inject_masking_data():
        if current_user.is_authenticated and current_user.is_administrator:
            policies = MaskingPolicy.query.order_by(MaskingPolicy.name).all()
            return dict(masking_policies=[p.to_dict() for p in policies])
        return dict(masking_policies=[])

    app.logger.info("Plugin Mascaramento (LGPD) carregado com sucesso!")