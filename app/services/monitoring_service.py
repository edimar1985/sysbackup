import datetime
from datetime import timezone
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app.models import Backup, Migration, Restore, Schedule, Server, db
from app.services.backup_report_service import classify_backup_process, format_bytes_size
from app.utils import get_config, get_local_datetime

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from dateutil.tz import gettz as ZoneInfo


SUCCESS_STATUSES = ('Success', 'Completed')
FAILED_STATUSES = ('Failed', 'Error')
RUNNING_STATUSES = ('Running', 'Backing up', 'Restoring')
PENDING_STATUSES = ('Pending', 'Queued')


def _get_local_tz():
    tz_name = get_config('system_timezone', 'America/Sao_Paulo')
    try:
        return ZoneInfo(tz_name), tz_name
    except Exception:
        return ZoneInfo('America/Sao_Paulo'), 'America/Sao_Paulo'


def _parse_monitoring_date(date_param, now_local):
    """Resolve data no fuso horário local (today/d-0, yesterday/d-1 ou YYYY-MM-DD)."""
    if not date_param:
        return now_local.date()

    raw = str(date_param).strip().lower()
    if raw in ('today', 'hoje', 'd-0', 'd0'):
        return now_local.date()
    if raw in ('yesterday', 'ontem', 'd-1', 'd1'):
        return (now_local - datetime.timedelta(days=1)).date()

    try:
        return datetime.datetime.strptime(raw, '%Y-%m-%d').date()
    except ValueError:
        return now_local.date()


def _format_local_dt(dt_val):
    if not dt_val:
        return None
    local_dt = get_local_datetime(dt_val)
    return local_dt.strftime('%Y-%m-%d %H:%M:%S') if local_dt else dt_val.strftime('%Y-%m-%d %H:%M:%S')


def _classify_status_bucket(status_str):
    st = (status_str or '').strip().lower()
    if st in ('success', 'completed', 'ok'):
        return 'success'
    if st in ('failed', 'error', 'erro', 'falha'):
        return 'failed'
    if st in ('running', 'backing up', 'restoring'):
        return 'running'
    if st in ('pending', 'queued'):
        return 'pending'
    return 'other'


def build_zabbix_monitoring_payload(date_str=None, server_id=None, server_name=None, mode=None):
    """
    Constrói o payload completo de monitoramento para integração com Zabbix/Nagios:
    - Métricas do dia selecionado (padrão: hoje em America/Sao_Paulo)
    - Discriminação por processo (Físico, Lógico, WAL)
    - Backups em execução em tempo real (running_now)
    - Jobs afins do dia (Restores, Migrations e Schedules ativos)
    - Resumo por servidor (pronto para Zabbix LLD)
    - Status geral do dia (overall_status e overall_status_code: 0=OK, 1=WARNING, 2=CRITICAL)
    """
    local_tz, tz_name = _get_local_tz()
    now_utc_aware = datetime.datetime.now(timezone.utc)
    now_utc_naive = now_utc_aware.replace(tzinfo=None)
    now_local = now_utc_aware.astimezone(local_tz)

    target_date = _parse_monitoring_date(date_str, now_local)
    start_local = datetime.datetime.combine(target_date, datetime.time.min).replace(tzinfo=local_tz)
    end_local = datetime.datetime.combine(target_date, datetime.time.max).replace(tzinfo=local_tz)

    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)

    # Resolve filtro de servidor por ID ou Nome
    resolved_server_id = str(server_id).strip() if (server_id and str(server_id).strip().lower() != 'all') else None
    if not resolved_server_id and server_name and str(server_name).strip().lower() != 'all':
        srv_match = Server.query.filter(func.lower(Server.name) == str(server_name).strip().lower()).first()
        if srv_match:
            resolved_server_id = srv_match.id
        else:
            resolved_server_id = '__NON_EXISTENT_SERVER__'

    mode_filter = str(mode).strip().lower() if (mode and str(mode).strip().lower() != 'all') else None

    # 1. Consulta backups do dia selecionado
    daily_query = Backup.query.options(joinedload(Backup.server)).filter(
        Backup.created_at >= start_utc,
        Backup.created_at <= end_utc,
    )
    if resolved_server_id:
        daily_query = daily_query.filter(Backup.server_id == resolved_server_id)
    if mode_filter:
        daily_query = daily_query.filter(func.lower(Backup.mode) == mode_filter)

    daily_backups = daily_query.order_by(Backup.created_at.desc()).all()

    daily_counts = {'total': len(daily_backups), 'success': 0, 'failed': 0, 'running': 0, 'pending': 0}
    daily_bytes = 0
    by_process = {
        'physical': {'total': 0, 'success': 0, 'failed': 0, 'running': 0, 'pending': 0},
        'logical': {'total': 0, 'success': 0, 'failed': 0, 'running': 0, 'pending': 0},
        'wal': {'total': 0, 'success': 0, 'failed': 0, 'running': 0, 'pending': 0},
    }
    daily_failures = []
    per_server = {}

    for b in daily_backups:
        bucket = _classify_status_bucket(b.status)
        if bucket in daily_counts:
            daily_counts[bucket] += 1

        size_b = b.size_bytes or 0
        daily_bytes += size_b

        p_info = classify_backup_process(b)
        proc_key = 'physical' if p_info['method'] == 'FISICO' else ('wal' if p_info['method'] == 'WAL' else 'logical')
        by_process[proc_key]['total'] += 1
        if bucket in by_process[proc_key]:
            by_process[proc_key][bucket] += 1

        srv = b.server
        srv_id_key = b.server_id or 'unknown'
        if srv_id_key not in per_server:
            per_server[srv_id_key] = {
                'server_id': srv_id_key,
                'server_name': srv.name if srv else '[Servidor Excluído]',
                'host': srv.host if srv else 'N/A',
                'environment': srv._get_display_environment() if srv and hasattr(srv, '_get_display_environment') else 'PRD',
                'total': 0,
                'success': 0,
                'failed': 0,
                'running': 0,
                'pending': 0,
                'last_backup_at': None,
                '_last_dt': None,
            }

        srv_stats = per_server[srv_id_key]
        srv_stats['total'] += 1
        if bucket in srv_stats:
            srv_stats[bucket] += 1
        if b.created_at and (srv_stats['_last_dt'] is None or b.created_at > srv_stats['_last_dt']):
            srv_stats['_last_dt'] = b.created_at
            srv_stats['last_backup_at'] = _format_local_dt(b.created_at)

        if bucket == 'failed' and len(daily_failures) < 50:
            daily_failures.append({
                'id': b.id,
                'server_id': b.server_id,
                'server': srv.name if srv else 'N/A',
                'database': b.database_name,
                'process_name': p_info['process_name'],
                'mode': b.mode,
                'backup_type': b.backup_type,
                'status': b.status,
                'created_at': _format_local_dt(b.created_at),
                'error_details': b.error_details,
            })

    # 2. Backups atualmente em execução ou pendentes em tempo real (independe do dia em que iniciou)
    active_query = Backup.query.options(joinedload(Backup.server)).filter(
        Backup.status.in_(RUNNING_STATUSES + PENDING_STATUSES)
    )
    if resolved_server_id:
        active_query = active_query.filter(Backup.server_id == resolved_server_id)
    if mode_filter:
        active_query = active_query.filter(func.lower(Backup.mode) == mode_filter)

    active_backups = active_query.order_by(Backup.created_at.desc()).all()
    running_now_list = []
    pending_now_count = 0

    for b in active_backups:
        bucket = _classify_status_bucket(b.status)
        if bucket == 'pending':
            pending_now_count += 1
            continue

        p_info = classify_backup_process(b)
        ref_dt = b.started_at or b.created_at
        elapsed_sec = max(0, int((now_utc_naive - ref_dt).total_seconds())) if ref_dt else 0
        running_now_list.append({
            'id': b.id,
            'server_id': b.server_id,
            'server': b.server.name if b.server else 'N/A',
            'database': b.database_name,
            'process_name': p_info['process_name'],
            'mode': b.mode,
            'backup_type': b.backup_type,
            'status': b.status,
            'percentage': b.percentage or 0,
            'started_at': _format_local_dt(ref_dt),
            'elapsed_seconds': elapsed_sec,
        })

    # 3. Jobs afins no dia (Restores, Migrations e Schedules)
    restores_q = Restore.query.filter(Restore.created_at >= start_utc, Restore.created_at <= end_utc)
    if resolved_server_id:
        restores_q = restores_q.filter(Restore.server_id == resolved_server_id)
    daily_restores = restores_q.all()
    restores_summary = {'total': len(daily_restores), 'success': 0, 'failed': 0, 'running': 0, 'pending': 0}
    for r in daily_restores:
        bkt = _classify_status_bucket(r.status)
        if bkt in restores_summary:
            restores_summary[bkt] += 1

    migrations_q = Migration.query.filter(Migration.created_at >= start_utc, Migration.created_at <= end_utc)
    if resolved_server_id:
        migrations_q = migrations_q.filter(
            db.or_(
                Migration.source_server_id == resolved_server_id,
                Migration.destination_server_id == resolved_server_id,
            )
        )
    daily_migrations = migrations_q.all()
    migrations_summary = {'total': len(daily_migrations), 'success': 0, 'failed': 0, 'running': 0, 'pending': 0}
    for m in daily_migrations:
        bkt = _classify_status_bucket(m.status)
        if bkt in migrations_summary:
            migrations_summary[bkt] += 1

    schedules_q = Schedule.query
    if resolved_server_id:
        schedules_q = schedules_q.filter(Schedule.server_id == resolved_server_id)
    total_schedules = schedules_q.count()
    active_schedules = schedules_q.filter(Schedule.is_active.is_(True)).count()
    schedules_summary = {
        'total': total_schedules,
        'active': active_schedules,
        'inactive': max(0, total_schedules - active_schedules),
    }

    # 4. Consolida resumo por servidor (para Zabbix LLD)
    servers_list = []
    for srv_data in sorted(per_server.values(), key=lambda x: x['server_name'].lower()):
        if srv_data['failed'] > 0:
            srv_status, srv_code = 'CRITICAL', 2
        elif srv_data['total'] == 0 and srv_data['running'] == 0:
            srv_status, srv_code = 'WARNING', 1
        else:
            srv_status, srv_code = 'OK', 0

        srv_data['overall_status'] = srv_status
        srv_data['status_code'] = srv_code
        del srv_data['_last_dt']
        servers_list.append(srv_data)

    # 5. Calcula Status Geral do Dia (0=OK, 1=WARNING, 2=CRITICAL)
    if daily_counts['failed'] > 0:
        overall_status = 'CRITICAL'
        overall_status_code = 2
    elif (
        restores_summary['failed'] > 0
        or migrations_summary['failed'] > 0
        or (daily_counts['total'] == 0 and len(running_now_list) == 0)
    ):
        overall_status = 'WARNING'
        overall_status_code = 1
    else:
        overall_status = 'OK'
        overall_status_code = 0

    finished_count = daily_counts['success'] + daily_counts['failed']
    daily_success_rate = round((daily_counts['success'] / finished_count) * 100, 1) if finished_count > 0 else (
        100.0 if len(running_now_list) > 0 else 0.0
    )

    # 6. Consolidado histórico (retrocompatibilidade com 'summary' e 'failed_backups')
    all_time_q = Backup.query
    if resolved_server_id:
        all_time_q = all_time_q.filter(Backup.server_id == resolved_server_id)
    if mode_filter:
        all_time_q = all_time_q.filter(func.lower(Backup.mode) == mode_filter)

    total_all = all_time_q.count()
    success_all = all_time_q.filter(Backup.status.in_(SUCCESS_STATUSES)).count()
    failed_all = all_time_q.filter(Backup.status.in_(FAILED_STATUSES)).count()
    running_all = len(running_now_list)

    return {
        'status': 'ok',
        'generated_at': now_local.strftime('%Y-%m-%d %H:%M:%S'),
        'timezone': tz_name,
        'date': target_date.strftime('%Y-%m-%d'),
        'overall_status': overall_status,
        'overall_status_code': overall_status_code,
        'daily': {
            'date': target_date.strftime('%Y-%m-%d'),
            'total': daily_counts['total'],
            'success': daily_counts['success'],
            'failed': daily_counts['failed'],
            'running': daily_counts['running'],
            'pending': daily_counts['pending'],
            'success_rate': daily_success_rate,
            'total_size_bytes': daily_bytes,
            'total_size_formatted': format_bytes_size(daily_bytes),
            'by_process': by_process,
        },
        'running_now': {
            'count': len(running_now_list),
            'pending_count': pending_now_count,
            'backups': running_now_list,
        },
        'related_jobs': {
            'restores': restores_summary,
            'migrations': migrations_summary,
            'schedules': schedules_summary,
        },
        'servers': servers_list,
        'daily_failures': daily_failures,
        # Retrocompatibilidade com integrações existentes
        'summary': {
            'total': total_all,
            'success': success_all,
            'failed': failed_all,
            'running': running_all,
            'pending': pending_now_count,
        },
        'failed_backups': daily_failures[:10],
    }


def extract_zabbix_metric(payload, metric_name):
    """Extrai um valor escalar pronto para itens simples / UserParameter do Zabbix."""
    key = (metric_name or '').strip().lower()
    daily = payload['daily']
    by_proc = daily['by_process']
    running_now = payload['running_now']
    related = payload['related_jobs']

    mapping = {
        'overall_status': payload['overall_status'],
        'status_code': payload['overall_status_code'],
        'overall_status_code': payload['overall_status_code'],
        'daily_total': daily['total'],
        'total': daily['total'],
        'daily_success': daily['success'],
        'success': daily['success'],
        'daily_failed': daily['failed'],
        'failed': daily['failed'],
        'errors': daily['failed'],
        'daily_running': running_now['count'],
        'running': running_now['count'],
        'daily_pending': running_now['pending_count'],
        'pending': running_now['pending_count'],
        'success_rate': daily['success_rate'],
        'daily_success_rate': daily['success_rate'],
        'daily_size_bytes': daily['total_size_bytes'],
        'physical_total': by_proc['physical']['total'],
        'physical_success': by_proc['physical']['success'],
        'physical_failed': by_proc['physical']['failed'],
        'logical_total': by_proc['logical']['total'],
        'logical_success': by_proc['logical']['success'],
        'logical_failed': by_proc['logical']['failed'],
        'wal_total': by_proc['wal']['total'],
        'wal_success': by_proc['wal']['success'],
        'wal_failed': by_proc['wal']['failed'],
        'restores_total': related['restores']['total'],
        'restores_success': related['restores']['success'],
        'restores_failed': related['restores']['failed'],
        'restores_running': related['restores']['running'],
        'migrations_total': related['migrations']['total'],
        'migrations_success': related['migrations']['success'],
        'migrations_failed': related['migrations']['failed'],
        'migrations_running': related['migrations']['running'],
        'active_schedules': related['schedules']['active'],
    }
    if key in mapping:
        return True, mapping[key]
    return False, sorted(mapping.keys())
