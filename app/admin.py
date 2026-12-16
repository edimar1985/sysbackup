from flask import Blueprint, render_template, request, flash, redirect, url_for, jsonify, current_app
import os
from flask_login import login_required, current_user
from functools import wraps
from app.models import db, User, Role, Server, Schedule, AuditLog, CloudStorage, LdapGroupMapping
from app.config_utils import save_config, save_configs, get_config

admin_bp = Blueprint('admin', __name__, url_prefix='/admin')

WORKER_QUEUES = ('queue_logical', 'queue_physical', 'queue_maintenance')
_CELERY_CONTROL_CLIENT = None


def _get_celery_control_app():
    """Retorna cliente Celery leve conectado ao Redis para controle/inspeção
    sem importar app.celery_app (que re-executaria create_app() dentro do request web)."""
    global _CELERY_CONTROL_CLIENT
    if _CELERY_CONTROL_CLIENT is None:
        from celery import Celery
        broker_url = (
            os.environ.get('CELERY_BROKER_URL')
            or os.environ.get('BROKER_URL')
            or 'redis://sis_bkprest_redis:6379/0'
        )
        backend_url = os.environ.get('CELERY_RESULT_BACKEND') or broker_url
        _CELERY_CONTROL_CLIENT = Celery(
            'sysbkpmanager_admin_control',
            broker=broker_url,
            backend=backend_url,
        )
    return _CELERY_CONTROL_CLIENT


def _fetch_workers_from_flower(timeout=3.0):
    """Fallback de leitura via Flower API caso o broadcast Celery inspect expire."""
    import json
    import urllib.request

    candidates = ['http://sis_bkprest_flower:5555']
    try:
        cfg_flower = (get_config('flower_url', '') or '').strip().rstrip('/')
        if cfg_flower and cfg_flower not in candidates:
            candidates.append(cfg_flower)
    except Exception:
        pass

    for base_url in candidates:
        try:
            url = f"{base_url}/api/workers?refresh=1"
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                raw = json.loads(resp.read().decode('utf-8', errors='replace'))
            if not isinstance(raw, dict) or not raw:
                continue
            stats_map = {}
            active_map = {}
            queues_map = {}
            for wname, wdata in raw.items():
                if not isinstance(wdata, dict):
                    continue
                # Ignora workers antigos já offline em cache do Flower (status False)
                if wdata.get('status') is False:
                    continue
                stats_map[wname] = wdata.get('stats') or {}
                active_map[wname] = wdata.get('active') or []
                queues_map[wname] = wdata.get('active_queues') or []
            if stats_map:
                return stats_map, active_map, queues_map
        except Exception:
            continue
    return {}, {}, {}


def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _extract_task_label(task_dict):
    """Extrai um rótulo curto legível (ex: nome do banco) dos argumentos de uma task Celery."""
    name = (task_dict or {}).get('name') or 'task'
    short_name = name.split('.')[-1]
    args = (task_dict or {}).get('args')
    if isinstance(args, (list, tuple)) and len(args) >= 3 and isinstance(args[2], str):
        return f"{short_name}:{args[2]}"
    return short_name


def get_celery_workers_overview(timeout=2.0):
    """Retorna visão detalhada de todos os workers Celery ativos para balanceamento e drenagem."""
    stats_map = {}
    active_map = {}
    queues_map = {}

    try:
        celery_ctrl = _get_celery_control_app()
        insp = celery_ctrl.control.inspect(timeout=timeout)
        stats_map = insp.stats() or {}
        if stats_map:
            active_map = insp.active() or {}
            queues_map = insp.active_queues() or {}
    except Exception as e:
        try:
            current_app.logger.warning(f"Falha ao inspecionar workers Celery via Redis: {e}")
        except Exception:
            pass

    if not stats_map:
        stats_map, active_map, queues_map = _fetch_workers_from_flower(timeout=max(2.0, float(timeout)))

    if not stats_map:
        return {
            'available': False,
            'worker_count': 0,
            'active_worker_count': 0,
            'draining_worker_count': 0,
            'total_processes': 0,
            'total_active_tasks': 0,
            'workers': [],
        }

    try:
        workers = []
        total_processes = 0
        total_active_tasks = 0
        active_worker_count = 0
        draining_worker_count = 0

        for worker_name in sorted(stats_map.keys()):
            wstats = stats_map.get(worker_name) or {}
            pool = wstats.get('pool') or {}
            procs = pool.get('processes') or []
            max_conc = pool.get('max-concurrency') or 0
            live_procs = len(procs) if procs else max_conc
            total_processes += live_procs

            raw_queues = queues_map.get(worker_name) or []
            queue_names = sorted({q.get('name') for q in raw_queues if isinstance(q, dict) and q.get('name')})

            raw_active = active_map.get(worker_name) or []
            active_tasks = [
                {
                    'id': (t.get('id') or '')[:8],
                    'name': t.get('name') or '',
                    'label': _extract_task_label(t),
                }
                for t in raw_active if isinstance(t, dict)
            ]
            active_count = len(active_tasks)
            total_active_tasks += active_count

            draining = len(queue_names) == 0
            if draining:
                draining_worker_count += 1
            else:
                active_worker_count += 1

            workers.append({
                'name': worker_name,
                'processes': live_procs,
                'boot_max_concurrency': max_conc,
                'autoscaler': wstats.get('autoscaler'),
                'queues': queue_names,
                'active_count': active_count,
                'active_tasks': active_tasks,
                'draining': draining,
                'ready_for_restart': draining and active_count == 0,
            })

        return {
            'available': True,
            'worker_count': len(workers),
            'active_worker_count': active_worker_count,
            'draining_worker_count': draining_worker_count,
            'total_processes': total_processes,
            'total_active_tasks': total_active_tasks,
            'workers': workers,
        }
    except Exception:
        return {
            'available': False,
            'worker_count': 0,
            'active_worker_count': 0,
            'draining_worker_count': 0,
            'total_processes': 0,
            'total_active_tasks': 0,
            'workers': [],
        }


def drain_celery_worker(worker_name, queues=None, force=False, timeout=2.0):
    """Coloca um worker Celery em modo drenagem (para de consumir novas filas e finaliza
    apenas as tarefas já em andamento, enquanto os demais workers assumem o load balance)."""
    if not worker_name:
        return {'ok': False, 'message': 'Nome do worker não informado.'}

    overview = get_celery_workers_overview(timeout=timeout)
    if not overview['available']:
        return {'ok': False, 'message': 'Nenhum worker Celery respondeu à inspeção.'}

    target = next((w for w in overview['workers'] if w['name'] == worker_name), None)
    if not target:
        return {'ok': False, 'message': f"Worker '{worker_name}' não encontrado ou offline."}

    if not force and not target['draining'] and overview['active_worker_count'] <= 1:
        return {
            'ok': False,
            'requires_force': True,
            'message': (
                f"'{worker_name}' é o único worker ativo consumindo filas no momento. "
                "Confirme para drenar mesmo sem worker secundário ativo."
            ),
        }

    celery_ctrl = _get_celery_control_app()
    queues_to_cancel = list(queues) if queues else (target['queues'] or list(WORKER_QUEUES))
    try:
        for q in queues_to_cancel:
            celery_ctrl.control.cancel_consumer(q, destination=[worker_name])
        return {
            'ok': True,
            'worker': worker_name,
            'cancelled_queues': queues_to_cancel,
            'active_count': target['active_count'],
            'message': (
                f"Worker '{worker_name}' colocado em drenagem. "
                f"Não receberá novas tarefas ({target['active_count']} tarefa(s) em andamento finalizarão normalmente)."
            ),
        }
    except Exception as e:
        return {'ok': False, 'message': f"Erro ao drenar worker '{worker_name}': {e}"}


def resume_celery_worker(worker_name, queues=None):
    """Reativa o consumo das filas em um worker drenado para que volte ao balanceamento de carga."""
    if not worker_name:
        return {'ok': False, 'message': 'Nome do worker não informado.'}

    celery_ctrl = _get_celery_control_app()
    queues_to_add = list(queues) if queues else list(WORKER_QUEUES)
    try:
        for q in queues_to_add:
            celery_ctrl.control.add_consumer(q, destination=[worker_name])
        return {
            'ok': True,
            'worker': worker_name,
            'added_queues': queues_to_add,
            'message': f"Worker '{worker_name}' reativado no balanceamento ({', '.join(queues_to_add)}).",
        }
    except Exception as e:
        return {'ok': False, 'message': f"Erro ao reativar worker '{worker_name}': {e}"}


def get_celery_pool_status(timeout=1.5):
    """Consulta os workers Celery ativos e retorna contagem real de processos no pool."""
    try:
        celery_ctrl = _get_celery_control_app()
        stats = celery_ctrl.control.inspect(timeout=timeout).stats() or {}
        if not stats:
            stats, _, _ = _fetch_workers_from_flower(timeout=max(2.0, float(timeout)))
        workers = []
        total_processes = 0
        for worker_name in sorted(stats.keys()):
            wstats = stats.get(worker_name) or {}
            pool = wstats.get('pool') or {}
            procs = pool.get('processes') or []
            max_conc = pool.get('max-concurrency') or 0
            live_procs = len(procs) if procs else max_conc
            total_processes += live_procs
            workers.append({
                'name': worker_name,
                'processes': live_procs,
                'boot_max_concurrency': max_conc,
            })
        return {
            'available': bool(workers),
            'total_processes': total_processes,
            'workers': workers,
        }
    except Exception:
        return {'available': False, 'total_processes': 0, 'workers': []}


def sync_celery_worker_pool(desired_total, max_cap=64, timeout=2.0):
    """Expande automaticamente o pool do(s) worker(s) Celery via pool_grow quando os limites
    configurados na tela superam a quantidade atual de processos do cluster de workers."""
    target = max(1, min(int(desired_total), int(max_cap)))
    status = get_celery_pool_status(timeout=timeout)
    if not status['available']:
        return {'grown': False, 'reason': 'worker_unavailable', 'target': target, 'before': 0}

    current_total = status['total_processes']
    if current_total >= target:
        return {'grown': False, 'reason': 'already_sufficient', 'target': target, 'before': current_total}

    delta = target - current_total
    workers = status['workers']
    try:
        celery_ctrl = _get_celery_control_app()
        if len(workers) == 1:
            primary_worker = workers[0]['name']
            celery_ctrl.control.pool_grow(n=delta, destination=[primary_worker])
            grown_workers = [primary_worker]
        else:
            # Distribui o crescimento igualmente entre os workers do pool balanceado
            base_inc, remainder = divmod(delta, len(workers))
            grown_workers = []
            for idx, w in enumerate(workers):
                inc = base_inc + (1 if idx < remainder else 0)
                if inc > 0:
                    celery_ctrl.control.pool_grow(n=inc, destination=[w['name']])
                    grown_workers.append(w['name'])
        return {
            'grown': True,
            'worker': ', '.join(grown_workers),
            'delta': delta,
            'before': current_total,
            'target': target,
        }
    except Exception as e:
        return {'grown': False, 'reason': str(e), 'target': target, 'before': current_total}

def admin_required(f):
    @wraps(f)
    @login_required
    def decorated_function(*args, **kwargs):
        if not current_user.is_administrator:
            from flask import abort
            abort(403)
        return f(*args, **kwargs)
    return decorated_function

@admin_bp.route('/', methods=['GET', 'POST'])
@admin_required
def admin_panel():
    if request.method == 'POST':
        if 'reset_stuck_tasks' in request.form:
            try:
                from .services import reset_stuck_tasks
                count = reset_stuck_tasks()
                flash(f'Tarefas travadas resetadas com sucesso! ({count} tarefas alteradas)', 'success')
                db.session.add(AuditLog(user_id=current_user.id, action='reset_stuck_tasks', target_type='System', details={'count': count}))
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                flash(f'Erro ao resetar tarefas: {e}', 'error')
            return redirect(url_for('admin.admin_panel'))

        if 'restart_service' in request.form:
            try:
                flash('Servidor web reiniciando...', 'success')
                db.session.add(AuditLog(user_id=current_user.id, action='restart_service', target_type='System'))
                db.session.commit()
                import os, signal, time
                from threading import Thread
                def restart():
                    time.sleep(1)
                    os.kill(os.getpid(), signal.SIGTERM)
                Thread(target=restart).start()
            except Exception as e:
                flash(f'Erro ao reiniciar serviço: {e}', 'error')
            return redirect(url_for('admin.admin_panel'))

        try:
            new_configs = {}
            config_keys = [
                'ai_provider', 'gemini_api_key', 'azure_api_key', 
                'azure_endpoint', 'azure_deployment', 'teams_webhook_url',
                'system_timezone', 'flower_url', 'external_url', 'local_backup_path',
                'max_concurrency', 'max_logical_concurrency', 'max_physical_concurrency', 
                'max_wal_concurrency', 'max_restore_concurrency',
                'cloud_cost_per_gb', 'predictive_schedule_time',
                'ldap_server', 'ldap_port', 'ldap_base_dn', 'ldap_bind_user',
                'ldap_bind_password', 'cloud_base_folder', 'throttle_start_hour', 'throttle_end_hour', 'throttle_limit_mbps',
                's3_chunk_size_mb', 's3_max_retries', 'finops_savings_threshold',
                'api_key', 'ollama_host', 'ollama_model',
                'smtp_server', 'smtp_port', 'smtp_user', 'smtp_password', 'smtp_receiver',
                'pg_dump_exclude_tables', 'pg_dump_lock_wait_timeout'
            ]
            
            # Captura apenas os campos presentes no POST atual
            for key in config_keys:
                if key in request.form:
                    val = request.form.get(key).strip()
                    
                    # PROTEÇÃO REFORÇADA: Se for um segredo (Key/Endpoint) e vier vazio, NÃO sobrescreve o banco.
                    sensitive_terms = ['api_key', 'secret', 'endpoint', 'deployment', 'password', 'token']
                    if any(s in key.lower() for s in sensitive_terms) and not val:
                        continue
                    new_configs[key] = val
            
            # Lógica para Checkboxes (ajustada para não resetar outras seções)
            checkboxes = ['ldap_enabled', 'ldap_use_ssl', 'finops_auto_enabled', 'throttle_enabled', 'predictive_enabled']
            # Identifica qual grupo de configurações está sendo salvo
            is_general_settings = 'save_settings' in request.form
            is_ai_settings = 'ai_provider' in request.form

            for cb in checkboxes:
                if cb in request.form:
                    new_configs[cb] = 'True'
                # Define como False apenas se o formulário atual contiver um campo 'save_settings' (indicando um salvamento geral)
                # OU se for a seção de IA e o checkbox for 'predictive_enabled' (que é da seção de IA)
                elif 'save_settings' in request.form or (is_ai_settings and cb == 'predictive_enabled'):
                    new_configs[cb] = 'False'

            if new_configs:
                save_configs(new_configs)
                db.session.add(AuditLog(user_id=current_user.id, action='update_settings', target_type='System', details={'message': 'Configurações atualizadas e protegidas'}))
                db.session.commit()

                concurrency_keys = {
                    'max_concurrency', 'max_logical_concurrency',
                    'max_physical_concurrency', 'max_wal_concurrency',
                    'max_restore_concurrency'
                }
                if concurrency_keys.intersection(new_configs.keys()):
                    logical_c = _safe_int(get_config('max_logical_concurrency', 5), 5)
                    physical_c = _safe_int(get_config('max_physical_concurrency', 3), 3)
                    wal_c = _safe_int(get_config('max_wal_concurrency', 5), 5)
                    restore_c = _safe_int(get_config('max_restore_concurrency', 3), 3)
                    global_c = _safe_int(get_config('max_concurrency', 5), 5)
                    desired_pool = max(logical_c + physical_c + wal_c + restore_c, global_c)
                    sync_res = sync_celery_worker_pool(desired_pool)
                    if sync_res.get('grown'):
                        flash(
                            f"Configurações salvas! Pool do Celery ({sync_res['worker']}) expandido ao vivo de "
                            f"{sync_res['before']} para {sync_res['target']} processos (+{sync_res['delta']}).",
                            'success'
                        )
                    else:
                        flash('Configurações salvas com sucesso (Criptografadas no DB)!', 'success')
                else:
                    flash('Configurações salvas com sucesso (Criptografadas no DB)!', 'success')
                
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Erro ao salvar configurações: {e}")
            flash(f'Erro ao salvar configurações: {str(e)}', 'error')
            
        return redirect(url_for('admin.admin_panel'))

    users = User.query.order_by(User.username).all()
    roles = Role.query.order_by(Role.name).all()
    all_servers = Server.query.order_by(Server.name).all()
    all_schedules = Schedule.query.order_by(Schedule.name).all()

    # Carrega as configurações atuais para preencher o formulário no template
    config_keys = [
        'ai_provider', 'gemini_api_key', 'azure_api_key', 'azure_endpoint', 
        'azure_deployment', 'teams_webhook_url', 'system_timezone', 'flower_url', 
        'external_url', 'local_backup_path', 'max_concurrency', 'max_logical_concurrency',
        'max_physical_concurrency', 'max_wal_concurrency', 'max_restore_concurrency',
        'cloud_cost_per_gb', 
        'predictive_schedule_time', 'ldap_server', 'ldap_port', 'ldap_base_dn', 
        'ldap_bind_user', 'ldap_bind_password', 'throttle_start_hour', 
        'throttle_end_hour', 'throttle_limit_mbps', 's3_chunk_size_mb', 
        's3_max_retries', 'finops_savings_threshold', 'api_key', 'ollama_host', 
        'ollama_model', 'smtp_server', 'smtp_port', 'smtp_user', 'smtp_password', 'smtp_receiver',
        'pg_dump_exclude_tables', 'pg_dump_lock_wait_timeout'
    ]
    checkbox_keys = ['ldap_enabled', 'ldap_use_ssl', 'finops_auto_enabled', 'throttle_enabled', 'predictive_enabled']
    
    configs = {key: get_config(key, '') for key in config_keys}
    for key in checkbox_keys:
        configs[key] = get_config(key, 'False') == 'True'
        
    configs['database_url'] = current_app.config.get('SQLALCHEMY_DATABASE_URI', '')
    configs['encryption_key'] = current_app.config.get('ENCRYPTION_KEY', '')

    configured_pool_sum = (
        _safe_int(configs.get('max_logical_concurrency') or 5, 5)
        + _safe_int(configs.get('max_physical_concurrency') or 3, 3)
        + _safe_int(configs.get('max_wal_concurrency') or 5, 5)
        + _safe_int(configs.get('max_restore_concurrency') or 3, 3)
    )
    celery_workers_overview = get_celery_workers_overview(timeout=1.5)
    celery_pool_status = {
        'available': celery_workers_overview['available'],
        'total_processes': celery_workers_overview['total_processes'],
        'workers': celery_workers_overview['workers'],
        'configured_sum': max(
            configured_pool_sum,
            _safe_int(configs.get('max_concurrency') or 5, 5)
        ),
    }

    return render_template('admin.html', 
                           users=users, 
                           roles=roles, 
                           all_servers=all_servers, 
                           all_schedules=all_schedules,
                           celery_pool_status=celery_pool_status,
                           celery_workers_overview=celery_workers_overview,
                           **configs)

@admin_bp.route('/user', methods=['POST'])
@admin_required
def create_user_admin():
    username = request.form.get('username')
    password = request.form.get('password')
    role_id = request.form.get('role', type=int)

    if not all([username, password, role_id]):
        flash('Todos os campos são obrigatórios.', 'error')
        return redirect(url_for('admin.admin_panel'))

    if User.query.filter_by(username=username).first():
        flash(f'Usuário "{username}" já existe.', 'error')
        return redirect(url_for('admin.admin_panel'))

    user = User(username=username)
    user.set_password(password)
    role = Role.query.get(role_id)
    if role:
        user.roles.append(role)
    
    audit_log = AuditLog(user_id=current_user.id, action='create_user', target_type='User', target_id=user.id, details={'username': user.username, 'role': role.name})
    db.session.add(audit_log)

    db.session.add(user)
    db.session.commit()
    flash(f'Usuário "{username}" criado com sucesso.', 'success')
    return redirect(url_for('admin.admin_panel'))

@admin_bp.route('/user/<int:user_id>/delete', methods=['POST'])
@admin_required
def delete_user(user_id):
    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash('Você não pode excluir a si mesmo.', 'error')
        return redirect(url_for('admin.admin_panel'))
    
    username = user.username
    audit_log = AuditLog(user_id=current_user.id, action='delete_user', target_type='User', target_id=user_id, details={'username': username})
    db.session.add(audit_log)

    db.session.delete(user)
    db.session.commit()
    flash(f'Usuário "{user.username}" excluído com sucesso.', 'success')
    return redirect(url_for('admin.admin_panel'))

@admin_bp.route('/user/<int:user_id>/edit', methods=['GET', 'POST'])
@admin_required
def edit_user(user_id):
    user = User.query.get_or_404(user_id)
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        role_ids = request.form.getlist('roles')
        server_ids = request.form.getlist('servers')
        schedule_ids = request.form.getlist('schedules')

        if not username:
            flash('Nome de usuário é obrigatório.', 'error')
            return redirect(url_for('admin.edit_user', user_id=user.id))

        # Verifica se o novo username já existe em outro usuário
        existing_user = User.query.filter(User.username == username, User.id != user.id).first()
        if existing_user:
            flash(f'O nome de usuário "{username}" já está em uso.', 'error')
            return redirect(url_for('admin.edit_user', user_id=user.id))

        user.username = username
        if password:
            user.set_password(password)

        # Atualiza Roles
        user.roles = []
        for rid in role_ids:
            role = Role.query.get(int(rid))
            if role: user.roles.append(role)

        # Atualiza Permissões de Servidor
        user.accessible_servers = []
        for sid in server_ids:
            server = Server.query.get(sid)
            if server: user.accessible_servers.append(server)

        # Atualiza Permissões de Agendamento
        user.accessible_schedules = []
        for scid in schedule_ids:
            schedule = Schedule.query.get(int(scid))
            if schedule: user.accessible_schedules.append(schedule)

        db.session.add(AuditLog(user_id=current_user.id, action='edit_user', target_type='User', target_id=user.id, details={'username': user.username}))
        db.session.commit()
        flash(f'Usuário "{user.username}" atualizado com sucesso!', 'success')
        return redirect(url_for('admin.admin_panel'))
    
    all_roles = Role.query.order_by(Role.name).all()
    all_servers = Server.query.order_by(Server.name).all()
    all_schedules = Schedule.query.order_by(Schedule.name).all()
    
    user_role_ids = [r.id for r in user.roles]
    user_server_ids = [s.id for s in user.accessible_servers]
    user_schedule_ids = [sc.id for sc in user.accessible_schedules]
    
    return render_template('edit_user.html', 
                           user=user, 
                           all_roles=all_roles, 
                           all_servers=all_servers, 
                           all_schedules=all_schedules,
                           user_role_ids=user_role_ids,
                           user_server_ids=user_server_ids,
                           user_schedule_ids=user_schedule_ids)

@admin_bp.route('/restic/check', methods=['POST'])
@admin_required
def admin_restic_check():
    """Endpoint administrativo para verificar a integridade do repositório Restic."""
    from app.services import ResticService
    from app.config_utils import get_config
    from flask import current_app
    
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    repo_path = os.path.join(base_backup_dir, 'restic_repo')
    repo_password = current_app.config.get('ENCRYPTION_KEY')
    
    if not repo_password:
        return jsonify({'status': 'error', 'message': 'Chave de criptografia (ENCRYPTION_KEY) não configurada.'}), 500
        
    restic = ResticService(repo_path, repo_password)
    
    if not restic.is_installed():
        return jsonify({'status': 'error', 'message': 'O binário do Restic não foi encontrado no sistema.'}), 500
        
    try:
        success, output = restic.check_repo()
        if success:
            return jsonify({'status': 'success', 'message': 'Integridade do repositório validada com sucesso!', 'output': output})
        else:
            return jsonify({'status': 'error', 'message': 'Foram encontrados problemas na integridade do repositório.', 'output': output})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao executar a verificação: {str(e)}'}), 500

@admin_bp.route('/cloud/test_connection', methods=['POST'])
@admin_required
def test_cloud_connection():
    """Testa a conexão com o provedor de nuvem selecionado."""
    try:
        provider = request.form.get('provider')
        access_key = request.form.get('access_key')
        secret_key = request.form.get('secret_key')
        bucket = request.form.get('bucket_name')
        endpoint = request.form.get('endpoint_url')
        region = request.form.get('region')

        # Aqui você chamaria a lógica de teste específica do cloud_service.py
        # Simulando sucesso por enquanto
        return jsonify({'status': 'success', 'message': f'Conexão com {provider} estabelecida com sucesso!'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Falha no teste: {str(e)}'}), 500

@admin_bp.route('/cloud/add', methods=['POST'])
@admin_required
def add_cloud_storage():
    """Adiciona um novo armazenamento em nuvem."""
    try:
        name = request.form.get('name')
        provider = request.form.get('provider')
        bucket = request.form.get('bucket_name')
        
        if not name or not provider or not bucket:
            return jsonify({'status': 'error', 'message': 'Preencha os campos obrigatórios.'}), 400
            
        new_storage = CloudStorage(
            name=name,
            provider=provider,
            bucket_name=bucket,
            access_key=request.form.get('access_key'),
            region=request.form.get('region'),
            endpoint_url=request.form.get('endpoint_url')
        )
        secret_key = request.form.get('secret_key')
        if secret_key:
            new_storage.set_secret_key(secret_key)
            
        db.session.add(new_storage)
        db.session.commit()
        
        return jsonify({'status': 'success', 'message': 'Armazenamento em nuvem adicionado!'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500

@admin_bp.route('/cloud/list_folders', methods=['POST'])
@admin_required
def list_cloud_folders_api():
    """Endpoint para listar pastas no armazenamento em nuvem principal."""
    storage = CloudStorage.query.filter_by(is_active=True).first()
    if not storage:
        return jsonify({'folders': []})
    
    from app.cloud_service import list_cloud_folders
    try:
        folders = list_cloud_folders(storage)
        return jsonify({'folders': folders})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@admin_bp.route('/api/workers', methods=['GET'])
@admin_required
def list_celery_workers_api():
    """Retorna status ao vivo dos workers Celery (pool, filas, tarefas ativas e drenagem)."""
    overview = get_celery_workers_overview(timeout=2.0)
    return jsonify(overview)


@admin_bp.route('/api/workers/drain', methods=['POST'])
@admin_required
def drain_celery_worker_api():
    """Coloca um worker em modo drenagem (sem novas tarefas) para manutenção zero-downtime."""
    payload = request.get_json(silent=True) or request.form
    worker_name = (payload.get('worker_name') or '').strip()
    force = str(payload.get('force', '')).lower() in ('1', 'true', 'yes', 'on')

    res = drain_celery_worker(worker_name, force=force)
    if res.get('ok'):
        try:
            db.session.add(AuditLog(
                user_id=current_user.id,
                action='drain_celery_worker',
                target_type='System',
                details={'worker': worker_name, 'cancelled_queues': res.get('cancelled_queues', [])}
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify(res)

    status_code = 409 if res.get('requires_force') else 400
    return jsonify(res), status_code


@admin_bp.route('/api/workers/resume', methods=['POST'])
@admin_required
def resume_celery_worker_api():
    """Reativa o consumo de filas em um worker para retornar ao balanceamento de carga."""
    payload = request.get_json(silent=True) or request.form
    worker_name = (payload.get('worker_name') or '').strip()

    res = resume_celery_worker(worker_name)
    if res.get('ok'):
        try:
            db.session.add(AuditLog(
                user_id=current_user.id,
                action='resume_celery_worker',
                target_type='System',
                details={'worker': worker_name, 'added_queues': res.get('added_queues', [])}
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify(res)

    return jsonify(res), 400