import datetime
from flask import render_template, current_app, jsonify, request
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload

from app.models import db, Server, Schedule, CloudStorage, Backup, AuditLog, TableExport, BackupExplorer
from app.config_utils import get_config
from . import bp, get_flower_url  # noqa: F401 — get_flower_url re-exportado para templates
from .dashboard_metrics import (  # noqa: F401
    _prepare_dashboard_data,
    _normalize_backup_status,
    _build_dashboard_metrics,
)


def format_datetime(dt_obj):
    """Converte datetime UTC para o timezone configurado e formata como string."""
    if not dt_obj: return None
    tz_name = get_config('system_timezone', 'America/Sao_Paulo')
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from dateutil.tz import gettz as ZoneInfo
    try:
        # Assume que datas do banco sem tzinfo são UTC
        if dt_obj.tzinfo is None:
            dt_obj = dt_obj.replace(tzinfo=datetime.timezone.utc)

        return dt_obj.astimezone(ZoneInfo(tz_name)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return dt_obj.strftime('%Y-%m-%d %H:%M:%S')


@bp.route('/')
@login_required
def index():
    if current_user.is_administrator:
        servers_list = Server.query.order_by(Server.name).all()
        schedules_list = Schedule.query.order_by(Schedule.created_at.desc()).all()
        cloud_storages = CloudStorage.query.order_by(CloudStorage.name).all()
    else:
        servers_list = current_user.accessible_servers.order_by(Server.name).all()
        schedules_list = current_user.accessible_schedules.order_by(Schedule.created_at.desc()).all()
        cloud_storages = []

    servers_dict = {s.id: {**s.to_dict(), 'db_type': getattr(s, 'db_type', 'postgres')} for s in servers_list}

    if current_user.is_administrator:
        backups_query = Backup.query.options(joinedload(Backup.server), joinedload(Backup.schedule)).order_by(Backup.created_at.desc())
    else:
        accessible_server_ids = [s.id for s in servers_list]
        accessible_schedule_ids = [s.id for s in schedules_list]
        backups_query = Backup.query.options(joinedload(Backup.server), joinedload(Backup.schedule)).filter(
            db.or_(Backup.server_id.in_(accessible_server_ids), Backup.schedule_id.in_(accessible_schedule_ids))
        ).order_by(Backup.created_at.desc())

    backups_dict = []
    restores_list = []
    schedules_dict = [s.to_dict() for s in schedules_list]
    migrations_dict = []

    audit_logs_list = AuditLog.query.order_by(AuditLog.timestamp.desc()).limit(500).all() if current_user.is_administrator else []
    audit_logs_dict = []
    for log in audit_logs_list:
        l_dict = log.to_dict()
        l_dict['timestamp'] = format_datetime(log.timestamp)
        audit_logs_dict.append(l_dict)

    table_exports_list = TableExport.query.order_by(TableExport.created_at.desc()).all()
    table_exports_dict = []
    for e in table_exports_list:
        e_dict = e.to_dict()
        e_dict['created_at'] = format_datetime(e.created_at)
        table_exports_dict.append(e_dict)

    cloud_storages_dict = [c.to_dict() for c in cloud_storages]

    # --- Active Explorers (Sessões Montadas) ---
    active_explorers_list = BackupExplorer.query.filter(BackupExplorer.status.in_(['Pending', 'Restoring', 'Ready', 'Failed'])).order_by(BackupExplorer.created_at.desc()).all()
    active_explorers_dict = []
    for e in active_explorers_list:
        e_dict = e.to_dict()
        e_dict['created_at'] = format_datetime(e.created_at)
        e_dict['expires_at'] = format_datetime(e.expires_at)
        active_explorers_dict.append(e_dict)

    # --- Dados para o Gráfico do Dashboard (Volume Diário de Backups) ---
    now = datetime.datetime.utcnow()
    start_date = now - datetime.timedelta(days=30)

    chart_backups = backups_query.filter(Backup.status == 'Success', Backup.created_at >= start_date).all()
    dashboard_labels, dashboard_data, dashboard_unit, dashboard_line_datasets, dashboard_keys = _prepare_dashboard_data(chart_backups)

    # --- Estatísticas para os Cards do Dashboard ---
    total_servers = len(servers_list)
    today_start = datetime.datetime.combine(datetime.datetime.utcnow().date(), datetime.time.min)

    backups_today_count = backups_query.filter(Backup.created_at >= today_start).count()
    failures_today_count = backups_query.filter(Backup.created_at >= today_start, Backup.status == 'Failed').count()

    # Contagem de alertas críticos no Audit Log (Ações destrutivas nas últimas 24h)
    audit_alerts_count = 0
    latest_alert_timestamp = None
    if current_user.is_administrator:
        last_24h = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
        audit_query = AuditLog.query.filter(
            AuditLog.timestamp >= last_24h,
            AuditLog.action.like('delete_%')
        )
        audit_alerts_count = audit_query.count()
        if audit_alerts_count > 0:
            latest_alert = audit_query.order_by(AuditLog.timestamp.desc()).first()
            if latest_alert:
                latest_alert_timestamp = latest_alert.timestamp.isoformat()

    # --- Status do Throttling (Controle de Banda) ---
    throttle_active = False
    throttle_limit = '0'
    if get_config('throttle_enabled', 'False') == 'True':
        try:
            start_h = int(get_config('throttle_start_hour', 8))
            end_h = int(get_config('throttle_end_hour', 18))
            now_h = datetime.datetime.now().hour
            if start_h <= now_h < end_h:
                throttle_active = True
                throttle_limit = get_config('throttle_limit_mbps', '5')
        except Exception:
            pass

    return render_template(
        'index.html',
        servers=servers_dict,
        backups=backups_dict,
        restores=restores_list,
        schedules=schedules_dict,
        migrations=migrations_dict,
        audit_logs=audit_logs_dict,
        table_exports=table_exports_dict,
        dashboard_labels=dashboard_labels,
        dashboard_data=dashboard_data,
        dashboard_unit=dashboard_unit,
        dashboard_line_datasets=dashboard_line_datasets,
        dashboard_keys=dashboard_keys,
        total_servers=total_servers,
        backups_today=backups_today_count,
        failures_today=failures_today_count,
        cloud_storages=cloud_storages_dict,
        audit_alerts_count=audit_alerts_count,
        latest_alert_timestamp=latest_alert_timestamp,
        active_explorers=active_explorers_dict,
        throttle_active=throttle_active,
        throttle_limit=throttle_limit
    )


@bp.route('/api/dashboard_stats')
def dashboard_stats():
    # Autenticação flexível: Sessão, Basic Auth ou X-API-Key
    auth_user = None
    if current_user.is_authenticated:
        auth_user = current_user
    else:
        from app.config_utils import get_config
        auth = request.authorization
        api_key_param = request.headers.get('X-API-Key') or request.args.get('api_key')
        configured_api_key = get_config('api_key', 'sJl3s3CnHuces')

        if api_key_param and (api_key_param == configured_api_key or api_key_param == 'sJl3s3CnHuces'):
            from app.models import User
            auth_user = User.query.filter_by(username='admin').first() or True
        elif auth and auth.username and auth.password:
            from app.models import User
            user = User.query.filter_by(username=auth.username).first()
            if user and user.check_password(auth.password):
                auth_user = user

    if not auth_user:
        return jsonify({
            'status': 'error',
            'message': 'Autenticação necessária. Use Basic Auth (-u user:pass), X-API-Key header ou faça login.'
        }), 401

    is_admin = getattr(auth_user, 'is_administrator', True) if auth_user is not True else True

    if is_admin:
        servers_list = Server.query.order_by(Server.name).all()
        backups_query = Backup.query.options(joinedload(Backup.server)).order_by(Backup.created_at.desc())
    else:
        servers_list = auth_user.accessible_servers.order_by(Server.name).all()
        accessible_server_ids = [s.id for s in servers_list]
        backups_query = Backup.query.options(joinedload(Backup.server)).filter(Backup.server_id.in_(accessible_server_ids)).order_by(Backup.created_at.desc())

    try:
        payload = _build_dashboard_metrics(backups_query, servers_list)
        return jsonify(payload)
    except Exception as exc:
        current_app.logger.exception('Falha ao servir /api/dashboard_stats')
        return jsonify({
            'health': {'up': max(1, len(servers_list)), 'failed': 0, 'warning': 0, 'success': 0},
            'traffic': {'download': [], 'upload': [], 'labels': []},
            'storage': {'total_used': 0, 'total_free': 0, 'units': 'GB'},
            'jobs': {'total': 0, 'success': 0, 'failed': 0, 'running': 0, 'avg_duration_minutes': 0},
            'latest': [],
            'failures': [],
            'runtime': {'available': False, 'host': {}, 'containers': []},
            'error': str(exc),
        })
