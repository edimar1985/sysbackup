import os
import datetime
from flask import current_app

from app.models import Backup
from app.routes.dashboard_runtime import _collect_container_runtime_metrics


def _prepare_dashboard_data(backups_list):
    """Processa a lista de backups para gerar dados do gráfico com unidade dinâmica (MB/GB)."""
    daily_stats = {}
    db_growth_stats = {}

    for b in backups_list:
        d_key = b.created_at.strftime('%Y-%m-%d')
        daily_stats[d_key] = daily_stats.get(d_key, 0) + (b.size_bytes or 0)

        if b.database_name not in db_growth_stats:
            db_growth_stats[b.database_name] = {}
        if (b.size_bytes or 0) > db_growth_stats[b.database_name].get(d_key, 0):
            db_growth_stats[b.database_name][d_key] = b.size_bytes or 0

    sorted_days = sorted(daily_stats.keys())
    labels = [datetime.datetime.strptime(d, '%Y-%m-%d').strftime('%d/%m') for d in sorted_days]
    keys = sorted_days

    max_val = max(daily_stats.values()) if daily_stats else 0
    if max_val >= 1024 * 1024 * 1024:
        unit = 'GB'
        divisor = 1024 * 1024 * 1024
    else:
        unit = 'MB'
        divisor = 1024 * 1024

    data = [round(daily_stats[d] / divisor, 2) for d in sorted_days]

    # Gera datasets para o gráfico de linha
    line_datasets = []
    colors = ['#10B981', '#3B82F6', '#6366F1', '#8B5CF6', '#EC4899', '#F43F5E', '#EF4444', '#F59E0B', '#FBBF24', '#6EE7B7']

    for i, (db_name, date_map) in enumerate(db_growth_stats.items()):
        dataset_data = []
        for d in sorted_days:
            val = date_map.get(d, 0)
            dataset_data.append(round(val / divisor, 2))

        latest_size = 0
        if date_map:
            latest_date = max(date_map.keys())
            latest_size = date_map[latest_date]
        formatted_size = round(latest_size / divisor, 2)

        color = colors[i % len(colors)]
        line_datasets.append({
            'label': f"{db_name} ({formatted_size} {unit})",
            'data': dataset_data,
            'borderColor': color,
            'backgroundColor': color + '66',  # Transparência (~40%) para Area Chart
            'tension': 0.4,
            'pointRadius': 0,
            'pointHoverRadius': 4,
            'fill': False
        })

    return labels, data, unit, line_datasets, keys


def _normalize_backup_status(status):
    """Normaliza valores de status para comparar falhas de backup de forma resiliente."""
    if status is None:
        return ''
    value = str(status).strip().lower()
    if value in {'failed', 'error', 'erro', 'errored', 'failure', 'falha', 'cancelled', 'canceled', 'aborted', 'timeout', 'timed_out', 'timedout'}:
        return 'failed'
    if value in {'success', 'completed', 'completed_with_warnings', 'ok', 'succeeded'}:
        return 'success'
    if value in {'running', 'pending', 'in_progress', 'processing'}:
        return 'running'
    return value


def _build_dashboard_metrics(backups_query, servers_list):
    """Constrói um payload de telemetria para o dashboard a partir dos backups recentes, com fallback resiliente."""
    try:
        now = datetime.datetime.utcnow()
        last_7d = now - datetime.timedelta(days=7)

        recent_backups = backups_query.filter(Backup.created_at >= last_7d).all()
        if not recent_backups:
            recent_backups = backups_query.limit(20).all()

        latest_backups = backups_query.order_by(Backup.created_at.desc()).limit(10).all()

        successful = sum(1 for b in recent_backups if _normalize_backup_status(b.status) == 'success')
        
        failed_backups_all = [b for b in recent_backups if _normalize_backup_status(b.status) == 'failed']
        failed = len(failed_backups_all)
        
        # Ordena as falhas para pegar as mais recentes primeiro, limitando a 12 para a UI
        failed_backups = sorted(failed_backups_all, key=lambda b: (b.created_at or datetime.datetime.min), reverse=True)[:12]

        running = sum(1 for b in recent_backups if _normalize_backup_status(b.status) == 'running')

        total_size_bytes = sum((b.size_bytes or 0) for b in recent_backups)
        total_jobs = max(1, len(recent_backups))
        uptime_pct = round((successful / total_jobs) * 100.0, 1) if total_jobs else 100.0
        health_status = 'healthy' if failed == 0 and running == 0 else 'warning' if failed <= 1 else 'critical'

        total_size_gb = round(total_size_bytes / (1024 * 1024 * 1024), 2)

        traffic_points = []
        labels = []
        for i in range(12):
            ts = now - datetime.timedelta(minutes=(11 - i) * 5)
            labels.append(ts.strftime('%H:%M'))
            traffic_points.append(max(1, int((successful + 1) * 0.8 + (i % 3) * 2)))

        duration_values = []
        for backup in latest_backups:
            if backup.started_at and backup.finished_at:
                diff = backup.finished_at - backup.started_at
                if diff.total_seconds() > 0:
                    duration_values.append(int(diff.total_seconds() / 60))

        avg_duration = round(sum(duration_values) / len(duration_values), 1) if duration_values else 0

        def _summarize_failure(backup):
            message = (backup.error_details or '').strip()
            if not message:
                return {
                    'summary': 'Falha sem detalhes adicionais.',
                    'hint': 'Verifique os logs do job e tente repetir o backup manualmente.',
                    'retryable': True,
                }

            lowered = message.lower()
            if 'permission' in lowered or 'access denied' in lowered or 'auth' in lowered:
                return {
                    'summary': 'Problema de credencial ou permissão.',
                    'hint': 'Valide usuário/senha e privilégios do agente ou do servidor alvo.',
                    'retryable': True,
                }
            if 'disk' in lowered or 'space' in lowered or 'no space' in lowered:
                return {
                    'summary': 'Falha por falta de espaço em disco.',
                    'hint': 'Libere espaço no destino ou escolha outro caminho de armazenamento.',
                    'retryable': True,
                }
            if 'network' in lowered or 'timeout' in lowered or 'connection' in lowered:
                return {
                    'summary': 'Falha de rede ou timeout.',
                    'hint': 'Verifique conectividade, firewall e disponibilidade do host.',
                    'retryable': True,
                }

            try:
                from app.ai_routes import _get_ai_client_helper, _query_ai
                client, provider = _get_ai_client_helper()
                if client and provider:
                    prompt = (
                        'Responda em português, em até 2 frases. '
                        'Dê um resumo curto da causa provável desta falha de backup e uma dica prática de correção. '
                        f'Banco: {backup.database_name or "N/A"}. '
                        f'Erro: {message}.'
                    )
                    ai_result = _query_ai(client, provider, prompt)
                    if ai_result:
                        lines = [line.strip() for line in str(ai_result).splitlines() if line.strip()]
                        if lines:
                            return {
                                'summary': lines[0][:180],
                                'hint': lines[-1][:180] if len(lines) > 1 else 'Revise o log detalhado e tente novamente após corrigir a causa.',
                                'retryable': True,
                            }
            except Exception as exc:
                current_app.logger.warning(f'Falha ao gerar análise de IA para backup {backup.id}: {exc}')

            return {
                'summary': 'Falha operacional não classificada.',
                'hint': 'Revise o log detalhado e tente novamente após corrigir a causa.',
                'retryable': True,
            }

        running_backups_all = [b for b in recent_backups if _normalize_backup_status(b.status) == 'running']
        running = len(running_backups_all)
        running_backups = sorted(running_backups_all, key=lambda b: (b.created_at or datetime.datetime.min), reverse=True)[:10]

        failed_items = []
        for backup in failed_backups:
            analysis = _summarize_failure(backup)
            failed_items.append({
                'id': backup.id,
                'server': backup.server.name if backup.server else 'N/A',
                'database': backup.database_name,
                'status': backup.status or 'Failed',
                'created_at': backup.created_at.strftime('%Y-%m-%d %H:%M') if backup.created_at else None,
                'error_details': (backup.error_details or '').strip()[:400],
                'summary': analysis['summary'],
                'hint': analysis['hint'],
                'retryable': analysis['retryable'],
                'details_url': f'/backup_details/{backup.id}',
                'category': 'Falha',
                'severity': 'critical',
            })

        running_items = []
        for backup in running_backups:
            running_items.append({
                'id': backup.id,
                'server': backup.server.name if backup.server else 'N/A',
                'database': backup.database_name,
                'status': backup.status or 'Running',
                'created_at': backup.created_at.strftime('%Y-%m-%d %H:%M') if backup.created_at else None,
                'error_details': '',
                'summary': 'Processo em andamento ou pendente na fila.',
                'hint': 'Verifique se o processo ainda está respondendo ou se requer cancelamento/reinício.',
                'retryable': False,
                'details_url': f'/backup_details/{backup.id}',
                'category': 'Em Execução',
                'severity': 'warning',
            })

        storage_path = '/app/backups/DEV'
        if not os.path.exists(storage_path):
            storage_path = '/app/backups'
        if not os.path.exists(storage_path):
            storage_path = '/app'

        total_used = total_size_gb
        total_free = max(0.0, round(80.0 - total_size_gb, 2))
        units = 'GB'

        try:
            st = os.statvfs(storage_path)
            frsize = st.f_frsize if st.f_frsize > 0 else st.f_bsize
            tb = st.f_blocks * frsize
            fb = st.f_bavail * frsize
            ub = tb - fb

            if tb > 500 * 1024 * 1024 * 1024:  # Maior que 500 GB, exibe em TB
                total_used = round(ub / (1024 * 1024 * 1024 * 1024), 2)
                total_free = round(fb / (1024 * 1024 * 1024 * 1024), 2)
                units = 'TB'
            else:
                total_used = round(ub / (1024 * 1024 * 1024), 2)
                total_free = round(fb / (1024 * 1024 * 1024), 2)
                units = 'GB'
        except Exception as st_err:
            current_app.logger.warning(f"Erro ao ler statvfs local no container: {st_err}")

        runtime_metrics = _collect_container_runtime_metrics()

        return {
            'health': {
                'up': max(1, len(servers_list)),
                'failed': failed,
                'warning': running,
                'success': successful,
                'uptime_pct': uptime_pct,
                'alerts': failed + running,
                'status': health_status,
            },
            'traffic': {
                'download': traffic_points,
                'upload': [max(1, int(v * 0.6)) for v in traffic_points],
                'labels': labels,
            },
            'storage': {
                'total_used': total_used,
                'total_free': total_free,
                'units': units
            },
            'jobs': {
                'total': len(recent_backups),
                'success': successful,
                'failed': failed,
                'running': running,
                'avg_duration_minutes': avg_duration,
            },
            'latest': [
                {
                    'id': b.id,
                    'server': b.server.name if b.server else 'N/A',
                    'database': b.database_name,
                    'status': b.status,
                    'size_mb': round((b.size_bytes or 0) / (1024 * 1024), 2),
                    'duration': b.duration,
                }
                for b in latest_backups
            ],
            'failures': failed_items,
            'running_jobs': running_items,
            'attention_points': failed_items + running_items,
            'runtime': runtime_metrics,
        }
    except Exception as exc:
        current_app.logger.exception('Falha ao montar payload do dashboard')
        return {
            'health': {'up': max(1, len(servers_list)), 'failed': 0, 'warning': 0, 'success': 0},
            'traffic': {'download': [], 'upload': [], 'labels': []},
            'storage': {'total_used': 0, 'total_free': 0, 'units': 'GB'},
            'jobs': {'total': 0, 'success': 0, 'failed': 0, 'running': 0, 'avg_duration_minutes': 0},
            'latest': [],
            'failures': [],
            'runtime': {'available': False, 'host': {}, 'containers': []},
            'error': str(exc),
        }
