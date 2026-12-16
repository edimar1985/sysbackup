import os
import sys
from contextlib import suppress

try:
    import fcntl
except ImportError:  # Windows / non-Unix environments
    fcntl = None

from flask import Flask, abort, request, jsonify, redirect, url_for
from .config import Config
from .models import db, User, Role, Permission, Schedule
from flask_migrate import Migrate
from flask_login import LoginManager, current_user
import click
from functools import wraps
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.executors.pool import ProcessPoolExecutor
from .scheduler import check_and_run_schedules

from .plugin_manager import load_plugins

# Configura os executores. 'default' para tarefas leves do scheduler, 'processpool' para tarefas pesadas.
executors = {
    'default': {'type': 'threadpool', 'max_workers': 2},
    # Controla quantos backups rodam simultaneamente (Padrão: 3). Permite ajuste via variável de ambiente.
    'processpool': ProcessPoolExecutor(max_workers=int(os.environ.get('MAX_CONCURRENT_JOBS', 3)))
}
# Inicializa o scheduler fora da factory para garantir uma única instância.
scheduler = BackgroundScheduler(executors=executors, daemon=True)

login_manager = LoginManager()
login_manager.login_view = 'main.login'

@login_manager.unauthorized_handler
def unauthorized():
    if request.path.startswith('/api/') or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'status': 'error', 'message': 'Sessão expirada. Por favor, recarregue a página e faça login novamente.'}), 401
    return redirect(url_for('main.login'))

def create_app(config_class=Config):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(config_class)

    # Configura Celery globalmente: usa Redis assíncrono em produção/Docker;
    # modo eager (síncrono) SOMENTE quando explicitamente solicitado ou em Windows local sem broker.
    try:
        from celery import current_app as celery_default_app
        celery_broker = os.environ.get('CELERY_BROKER_URL') or os.environ.get('BROKER_URL')
        celery_backend = os.environ.get('CELERY_RESULT_BACKEND') or celery_broker or 'redis://localhost:6379/0'
        force_eager_env = os.environ.get('CELERY_TASK_ALWAYS_EAGER', '').strip().lower() in ('1', 'true', 'yes')
        use_eager = force_eager_env or (os.name == 'nt' and not celery_broker)
        celery_default_app.conf.update(
            broker_url=celery_broker or 'redis://localhost:6379/0',
            result_backend=celery_backend,
            task_always_eager=use_eager,
            task_eager_propagates=use_eager
        )
    except Exception as e_celery:
        pass

    # Anexa o scheduler à instância da aplicação para ser acessível em outros módulos.
    app.scheduler = scheduler

    # --- CONFIGURAÇÃO DE BANCO ---
    # Sempre usa o config.ini (via Config.SQLALCHEMY_DATABASE_URI) como fonte de verdade.
    # A variável de ambiente DATABASE_URL é IGNORADA para evitar conflitos de credenciais.
    # Para alterar a conexão, edite o arquivo config.ini.
    pass  # database_url from env is intentionally ignored — use config.ini

    # Ensure the instance folder exists
    try:
        os.makedirs(app.instance_path)
    except OSError:
        pass

    is_celery = any('celery' in arg for arg in sys.argv)
    if not is_celery and not scheduler.running and (not app.debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true'):
        scheduler.start()
        
        # Tenta adquirir um lock para garantir que apenas UM worker registre o job de verificação (CRON).
        # Isso evita que múltiplos workers do Gunicorn disparem o mesmo agendamento.
        try:
            lock_file = open(os.path.join(app.instance_path, 'scheduler.lock'), 'w')
            if fcntl is not None:
                # Tenta bloquear o arquivo. Se falhar (já bloqueado por outro worker), lança IOError.
                fcntl.lockf(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            
            # Se chegou aqui, este é o worker "mestre". Registra o job de verificação.
            scheduler.add_job(check_and_run_schedules, 'interval', minutes=1, args=[app], id='check_schedules_job', replace_existing=True)
            app.logger.info("Scheduler: Job de verificação de agendamentos registrado neste worker (Mestre).")
        except IOError:
            app.logger.info("Scheduler: Outro worker já está gerenciando os agendamentos.")
        except Exception as exc:
            app.logger.warning(f"Scheduler: Não foi possível registrar o job de agendamentos: {exc}")
            scheduler.add_job(check_and_run_schedules, 'interval', minutes=1, args=[app], id='check_schedules_job', replace_existing=True)

    db.init_app(app)
    login_manager.init_app(app)
    migrate = Migrate(app, db)

    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))

    def insert_roles():
        roles = {
            'User': [Permission.VIEW, Permission.EXECUTE_BACKUP, Permission.EXECUTE_RESTORE],
            'Operator': [Permission.VIEW, Permission.EXECUTE_BACKUP, Permission.EXECUTE_RESTORE, 
                         Permission.EXECUTE_MIGRATION, Permission.MANAGE_SCHEDULES],
            'Administrator': [Permission.VIEW, Permission.EXECUTE_BACKUP, Permission.EXECUTE_RESTORE,
                              Permission.EXECUTE_MIGRATION, Permission.MANAGE_SCHEDULES,
                              Permission.MANAGE_SERVERS, Permission.ADMIN]
        }
        default_role = 'User'
        for r_name, perms_list in roles.items():
            role = Role.query.filter_by(name=r_name).first()
            if role is None:
                permissions = sum(perms_list)
                role = Role(name=r_name, permissions=permissions)
            role.default = (role.name == default_role)
            db.session.add(role)
        db.session.commit()

    def permission_required(permission):
        def decorator(f):
            @wraps(f)
            def decorated_function(*args, **kwargs):
                if not current_user.can(permission):
                    abort(403) # Forbidden
                return f(*args, **kwargs)
            return decorated_function
        return decorator

    app.jinja_env.globals['permission_required'] = permission_required
    app.jinja_env.globals['Permission'] = Permission

    with app.app_context():
        # Patch automático de esquema no banco de dados para a coluna parent_backup_id
        try:
            from sqlalchemy import inspect, text
            inspector = inspect(db.engine)
            if 'backups' in inspector.get_table_names():
                columns = [c['name'] for c in inspector.get_columns('backups')]
                if 'parent_backup_id' not in columns:
                    with db.engine.connect() as conn:
                        conn.execute(text("ALTER TABLE backups ADD COLUMN parent_backup_id INTEGER REFERENCES backups(id) ON DELETE SET NULL;"))
                        conn.commit()
                if 'manifest_json' not in columns:
                    with db.engine.connect() as conn:
                        conn.execute(text("ALTER TABLE backups ADD COLUMN manifest_json JSON;"))
                        conn.commit()
            from app.models import ensure_table_exports_table
            ensure_table_exports_table()
            from app.services.audit_trigger import ensure_backups_audit_trigger
            ensure_backups_audit_trigger(db.engine)
        except Exception:
            pass

        from . import routes
        app.register_blueprint(routes.bp)
        
        from .backups import backups_bp
        app.register_blueprint(backups_bp, url_prefix='/backups')
        app.register_blueprint(backups_bp, name='backups_root')
        
        from .restores import restores_bp
        app.register_blueprint(restores_bp, url_prefix='/restores')
        
        from .schedules import schedules_bp
        app.register_blueprint(schedules_bp, url_prefix='/schedules')
        
        from .servers import servers_bp
        app.register_blueprint(servers_bp, url_prefix='/servers')
        
        from .admin import admin_bp
        app.register_blueprint(admin_bp, url_prefix='/admin')
        
        from .ai_routes import bp as ai_bp
        app.register_blueprint(ai_bp, url_prefix='/ai')

        # Inicializa a lista de menus de plugins antes de carregar
        app.config['SIDEBAR_MENUS'] = []

        # Registra Blueprints, rotas, models e hooks dos plugins
        # Fazemos isso no app_context para que os plugins tenham acesso às extensões (db, celery)
        load_plugins(app)

    @app.cli.command("create-user")
    @click.argument("username")
    @click.argument("password")
    @click.option('--role', default=None, help='O papel a ser atribuído ao usuário (ex: Administrator, Operator).')
    def create_user(username, password, role):
        """Cria um novo usuário para login, com um papel opcional."""
        with app.app_context():
            if User.query.filter_by(username=username).first():
                click.echo(f"Erro: Usuário '{username}' já existe.")
                return
            new_user = User(username=username)
            new_user.set_password(password)

            if role:
                role_obj = Role.query.filter_by(name=role).first()
            else:
                role_obj = Role.query.filter_by(default=True).first()
            
            if role_obj:
                new_user.roles.append(role_obj)
            
            db.session.add(new_user)
            db.session.commit()
            click.echo(f"Usuário '{username}' criado com sucesso com o papel '{role_obj.name if role_obj else 'Nenhum'}'.")

    @app.cli.command("init-db")
    def init_db_command():
        insert_roles()
        click.echo("Papéis de usuário inicializados.")

    @app.cli.command("dump-dashboard")
    @click.option('--full', is_flag=True, default=False, help='Inclui o payload completo do dashboard.')
    def dump_dashboard(full):
        """Imprime o payload do dashboard direto do banco para diagnóstico."""
        import json as _json
        with app.app_context():
            from .routes.dashboard import _build_dashboard_metrics
            from .models import Server, Backup
            from sqlalchemy.orm import joinedload

            servers_list = Server.query.order_by(Server.name).all()
            backups_query = Backup.query.options(joinedload(Backup.server)).order_by(Backup.created_at.desc())

            total_backups = backups_query.count()
            failed_backups = backups_query.filter(Backup.status == 'Failed').count()
            click.echo(f"Servidores cadastrados: {len(servers_list)}")
            click.echo(f"Backups totais: {total_backups}")
            click.echo(f"Backups com status Failed: {failed_backups}")

            payload = _build_dashboard_metrics(backups_query, servers_list)
            click.echo(f"Falhas no payload: {len(payload.get('failures') or [])}")
            click.echo(f"Últimos jobs no payload: {len(payload.get('latest') or [])}")
            click.echo(f"Containers detectados: {len((payload.get('runtime') or {}).get('containers') or [])}")
            click.echo(f"Host runtime: {(payload.get('runtime') or {}).get('host')}")

            if full:
                click.echo('--- PAYLOAD ---')
                click.echo(_json.dumps(payload, indent=2, ensure_ascii=False, default=str))

    return app
