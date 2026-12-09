"""
Pacote de rotas da aplicação (Blueprint 'main').

Este __init__.py:
  1. Define o Blueprint principal `bp` (nome 'main') e os helpers compartilhados.
  2. Importa cada sub-módulo de rotas para que os decoradores @bp.route registrem
     as rotas no blueprint — sem quebrar url_for('main.<endpoint>') no frontend.

Estrutura:
  routes/
    __init__.py       ← este arquivo
    auth.py           ← /setup, /login, /logout
    dashboard.py      ← /, /api/dashboard_stats
    servers.py        ← /add_server, /server/*, /test_*_connection, /api/databases, etc.
    backups.py        ← /api/data/backups, /download_log, /progress, /api/restic/*, etc.
    migrations.py     ← /api/data/migrations, /migration_details, /api/export_table, etc.
    maintenance.py    ← /fix_*_schema, /api/delete_file, /api/browse_backups, /api/container_scale, etc.
"""

import os
from functools import wraps

from flask import Blueprint, redirect, url_for, request, abort
from flask_login import login_required, current_user

from app.config_utils import get_config, save_config

# ---------------------------------------------------------------------------
# Blueprint principal – mantém o nome 'main' para compatibilidade com
# todos os url_for('main.*') espalhados nos templates HTML.
# ---------------------------------------------------------------------------
bp = Blueprint('main', __name__)

# ---------------------------------------------------------------------------
# Constantes e helpers compartilhados pelos sub-módulos
# ---------------------------------------------------------------------------
CONFIG_LOCK_FILE = 'config_srv.lock'
CONFIG_FILE = 'config.ini'


def is_configured():
    """Retorna True se a aplicação já foi configurada (lock file presente ou DATABASE_URL via env)."""
    return os.path.exists(CONFIG_LOCK_FILE) or bool(os.environ.get('DATABASE_URL'))


def get_flower_url():
    return get_config('flower_url', 'http://localhost:5555')


def save_flower_url(url):
    save_config('flower_url', url)


def get_external_url(endpoint, **values):
    """Gera URL externa, respeitando configuração de override se existir."""
    base_url = get_config('external_url', None)
    if base_url:
        base_url = base_url.rstrip('/')
        path = url_for(endpoint, **values)
        if path.startswith('http'):
            from urllib.parse import urlparse
            path = urlparse(path).path
        return f"{base_url}{path}"
    return url_for(endpoint, _external=True, **values)


def admin_required(f):
    """Decorador que exige que o usuário corrente seja administrador."""
    @wraps(f)
    @login_required
    def decorated_function(*args, **kwargs):
        if not current_user.is_administrator:
            abort(403)
        return f(*args, **kwargs)
    return decorated_function


# ---------------------------------------------------------------------------
# Hooks do Blueprint (before_request / context_processor)
# ---------------------------------------------------------------------------

@bp.before_request
def check_config():
    allowed_endpoints = ['main.setup_config', 'main.login', 'static', 'main.logout']
    if not is_configured() and request.endpoint not in allowed_endpoints:
        return redirect(url_for('main.setup_config'))


@bp.context_processor
def inject_config():
    from app.models import Permission
    return dict(flower_url=get_flower_url(), Permission=Permission)


# ---------------------------------------------------------------------------
# Importação dos sub-módulos – DEVE vir APÓS a definição de `bp`.
# A ordem importa apenas para dependências entre módulos; os módulos que
# dependem de símbolos definidos aqui (bp, admin_required, etc.) devem ser
# importados depois deste bloco.
# ---------------------------------------------------------------------------
from app.routes import auth          # /setup, /login, /login/sso, /logout  # noqa: E402,F401
from app.routes import dashboard     # /, /api/dashboard_stats               # noqa: E402,F401
from app.routes.servers import (     # noqa: E402,F401
    db_introspection,
    crud as servers_crud,
    postgresql_config,
    agent,
)
from app.routes.backups import (     # noqa: E402,F401
    crud as backups_crud,
    logs_progress,
    advanced as backups_advanced,
    reports as backups_reports,
)
from app.routes import migrations    # /api/data/migrations, /migration_*, . # noqa: E402,F401
from app.routes import maintenance   # /fix_*_schema, /api/browse_backups, . # noqa: E402,F401
from app.routes import cloud_storage # /cloud_storage/*, /add_cloud_storage, . # noqa: E402,F401
