import os
import datetime
from flask import Blueprint, jsonify, request, render_template, redirect, url_for, flash, current_app
from flask_login import login_required, current_user
try:
    from croniter import croniter
except ImportError:
    croniter = None

from .models import db, Schedule, Server, CloudStorage, AuditLog, Permission

schedules_bp = Blueprint('schedules', __name__)

def _py_days_to_cron_days(day_of_week_str):
    """
    Converte lista de dias da semana do padrão Python (0=Segunda ... 6=Domingo)
    para o padrão Cron (1=Segunda ... 5=Sexta, 6=Sábado, 0=Domingo).
    """
    if not day_of_week_str:
        return "*"
    mapping = {
        '0': '1', # Seg -> 1
        '1': '2', # Ter -> 2
        '2': '3', # Qua -> 3
        '3': '4', # Qui -> 4
        '4': '5', # Sex -> 5
        '5': '6', # Sáb -> 6
        '6': '0', # Dom -> 0
    }
    cron_days = [mapping.get(d.strip(), d.strip()) for d in str(day_of_week_str).split(',') if d.strip()]
    return ",".join(cron_days) if cron_days else "*"

@schedules_bp.route('/add_schedule', methods=['POST'])
@login_required
def add_schedule():
    if not current_user.can(Permission.MANAGE_SCHEDULES):
        return jsonify({'status': 'error', 'message': 'Acesso negado. Privilégios insuficientes.'}), 403

    data = request.form
    name = data.get('name')
    server_id = data.get('server_id')
    mode = data.get('mode', 'logical')
    
    # Resolve múltiplos bancos selecionados
    db_names_list = request.form.getlist('database_names')
    db_names = ",".join(db_names_list) if db_names_list else ''
    
    if mode in ['physical', 'wal']:
        db_names = 'FULL_CLUSTER'

    # Frequência, Horário e Cron
    frequency = data.get('frequency', 'daily')
    execute_time_str = data.get('execute_time')
    execute_time = None
    if execute_time_str:
        try:
            h, m = map(int, execute_time_str.split(':'))
            import datetime as dt_mod
            execute_time = dt_mod.time(h, m)
        except Exception:
            pass

    day_of_week_list = request.form.getlist('day_of_week')
    day_of_week = ",".join(day_of_week_list) if day_of_week_list else None
    
    day_of_month_str = data.get('day_of_month')
    day_of_month = int(day_of_month_str) if day_of_month_str and day_of_month_str.isdigit() else None

    # Cron Expression
    cron_expr = data.get('cron_expression')
    if frequency == 'interval':
        interval_val = data.get('interval_value', 15, type=int)
        interval_unit = data.get('interval_unit', 'minutes')
        if interval_unit == 'minutes':
            cron_expr = f"*/{interval_val} * * * *"
        else:
            cron_expr = f"0 */{interval_val} * * *"
    elif not cron_expr and execute_time_str and ':' in execute_time_str:
        h, m = execute_time_str.split(':')
        if frequency == 'weekly' and day_of_week:
            cron_days = _py_days_to_cron_days(day_of_week)
            cron_expr = f"{m} {h} * * {cron_days}"
        elif frequency == 'monthly' and day_of_month_str:
            cron_expr = f"{m} {h} {day_of_month_str} * *"
        else:
            cron_expr = f"{m} {h} * * *"

    mode = data.get('mode', 'logical')
    backup_type = data.get('backup_type', 'full')
    compression = data.get('compression', 'gzip')
    
    retention_days_str = data.get('retention_days')
    retention_days = int(retention_days_str) if retention_days_str and retention_days_str.isdigit() else None
    
    cloud_storage_id = data.get('cloud_storage_id')
    immutable_days = data.get('immutable_days', 0, type=int)
    
    # Configurações GFS / Smart
    keep_daily = data.get('keep_daily', 7, type=int)
    keep_weekly = data.get('keep_weekly', 4, type=int)
    keep_monthly = data.get('keep_monthly', 12, type=int)
    keep_yearly = data.get('keep_yearly', 0, type=int)
    full_backup_day = data.get('full_backup_day', 6, type=int)
    log_backup_interval_minutes = data.get('log_backup_interval_minutes', 0, type=int)
    
    parallelism = data.get('parallelism', 1, type=int)
    pg_cpu_limit_percent_str = data.get('pg_cpu_limit_percent')
    pg_cpu_limit_percent = int(pg_cpu_limit_percent_str) if pg_cpu_limit_percent_str and pg_cpu_limit_percent_str.isdigit() else None
    
    server_version = data.get('server_version')
    if not server_version or not server_version.strip():
        server_version = None

    encryption_enabled = 'encryption_enabled' in data or 'encryption_enabled' in request.form
    deduplication_enabled = 'deduplication_enabled' in data or 'deduplication_enabled' in request.form

    if not name or not server_id or not db_names:
        return jsonify({'status': 'error', 'message': 'Preencha todos os campos obrigatórios (Nome, Servidor, Bancos de Dados).'}), 400
        
    if mode != 'wal' and not cron_expr:
        return jsonify({'status': 'error', 'message': 'Preencha o campo Horário para agendamentos não-WAL.'}), 400

    try:
        if croniter and cron_expr and not croniter.is_valid(cron_expr):
            return jsonify({'status': 'error', 'message': 'Expressão CRON inválida.'}), 400

        new_schedule = Schedule(
            name=name,
            server_id=server_id,
            database_names=db_names,
            cron_expression=cron_expr,
            frequency=frequency,
            execute_time=execute_time,
            day_of_week=day_of_week,
            day_of_month=day_of_month,
            mode=mode,
            backup_type=backup_type,
            compression=compression,
            retention_days=retention_days,
            destination_path='schedules',
            cloud_storage_id=int(cloud_storage_id) if cloud_storage_id else None,
            immutable_days=immutable_days,
            keep_daily=keep_daily,
            keep_weekly=keep_weekly,
            keep_monthly=keep_monthly,
            keep_yearly=keep_yearly,
            full_backup_day=full_backup_day,
            log_backup_interval_minutes=log_backup_interval_minutes,
            parallelism=parallelism,
            pg_cpu_limit_percent=pg_cpu_limit_percent,
            server_version=server_version,
            encryption_enabled=encryption_enabled,
            deduplication_enabled=deduplication_enabled,
            is_active=True
        )
        
        if croniter and cron_expr:
            iter_cron = croniter(cron_expr, datetime.datetime.now())
            new_schedule.next_run = iter_cron.get_next(datetime.datetime)
        
        db.session.add(new_schedule)
        db.session.commit()

        return jsonify({'status': 'success', 'message': 'Agendamento criado com sucesso!'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500

@schedules_bp.route('/edit_schedule/<int:schedule_id>', methods=['GET', 'POST'])
@login_required
def edit_schedule(schedule_id):
    if not current_user.can(Permission.MANAGE_SCHEDULES):
        from flask import abort
        abort(403)
        
    schedule = Schedule.query.get_or_404(schedule_id)
    
    if request.method == 'POST':
        try:
            data = request.form
            mode = data.get('mode', 'logical')
            
            # Resolve múltiplos bancos selecionados
            db_names_list = request.form.getlist('database_names')
            db_names = ",".join(db_names_list) if db_names_list else ''
            
            if mode in ['physical', 'wal']:
                db_names = 'FULL_CLUSTER'

            # Frequência, Horário e Cron
            frequency = data.get('frequency', 'daily')
            execute_time_str = data.get('execute_time')
            execute_time = None
            if execute_time_str:
                try:
                    h, m = map(int, execute_time_str.split(':'))
                    import datetime as dt_mod
                    execute_time = dt_mod.time(h, m)
                except Exception:
                    pass

            day_of_week_list = request.form.getlist('day_of_week')
            day_of_week = ",".join(day_of_week_list) if day_of_week_list else None
            
            day_of_month_str = data.get('day_of_month')
            day_of_month = int(day_of_month_str) if day_of_month_str and day_of_month_str.isdigit() else None

            # Cron Expression
            cron_expr = data.get('cron_expression')
            if frequency == 'interval':
                interval_val = data.get('interval_value', 15, type=int)
                interval_unit = data.get('interval_unit', 'minutes')
                if interval_unit == 'minutes':
                    cron_expr = f"*/{interval_val} * * * *"
                else:
                    cron_expr = f"0 */{interval_val} * * *"
            elif not cron_expr and execute_time_str and ':' in execute_time_str:
                h, m = execute_time_str.split(':')
                if frequency == 'weekly' and day_of_week:
                    cron_days = _py_days_to_cron_days(day_of_week)
                    cron_expr = f"{m} {h} * * {cron_days}"
                elif frequency == 'monthly' and day_of_month_str:
                    cron_expr = f"{m} {h} {day_of_month_str} * *"
                else:
                    cron_expr = f"{m} {h} * * *"

            if croniter and cron_expr and not croniter.is_valid(cron_expr):
                flash('Expressão CRON inválida.', 'error')
                return redirect(url_for('schedules.edit_schedule', schedule_id=schedule.id))

            schedule.name = data.get('name')
            schedule.server_id = data.get('server_id')
            schedule.database_names = db_names
            schedule.cron_expression = cron_expr
            schedule.frequency = frequency
            schedule.execute_time = execute_time
            schedule.day_of_week = day_of_week
            schedule.day_of_month = day_of_month
            
            schedule.mode = data.get('mode', 'logical')
            schedule.backup_type = data.get('backup_type', 'full')
            schedule.compression = data.get('compression', 'gzip')
            
            retention_days_str = data.get('retention_days')
            schedule.retention_days = int(retention_days_str) if retention_days_str and retention_days_str.isdigit() else None
            
            cloud_id = data.get('cloud_storage_id')
            schedule.cloud_storage_id = int(cloud_id) if cloud_id else None
            schedule.immutable_days = data.get('immutable_days', 0, type=int)
            schedule.keep_daily = data.get('keep_daily', 7, type=int)
            schedule.keep_weekly = data.get('keep_weekly', 4, type=int)
            schedule.keep_monthly = data.get('keep_monthly', 12, type=int)
            schedule.keep_yearly = data.get('keep_yearly', 0, type=int)
            schedule.full_backup_day = data.get('full_backup_day', 6, type=int)
            schedule.log_backup_interval_minutes = data.get('log_backup_interval_minutes', 0, type=int)
            
            schedule.parallelism = data.get('parallelism', 1, type=int)
            pg_cpu_limit_percent_str = data.get('pg_cpu_limit_percent')
            schedule.pg_cpu_limit_percent = int(pg_cpu_limit_percent_str) if pg_cpu_limit_percent_str and pg_cpu_limit_percent_str.isdigit() else None
            
            server_version = data.get('server_version')
            schedule.server_version = server_version if server_version and server_version.strip() else None

            schedule.encryption_enabled = 'encryption_enabled' in data or 'encryption_enabled' in request.form
            schedule.deduplication_enabled = 'deduplication_enabled' in data or 'deduplication_enabled' in request.form
            
            if croniter and cron_expr:
                iter_cron = croniter(cron_expr, datetime.datetime.now())
                schedule.next_run = iter_cron.get_next(datetime.datetime)

            db.session.commit()
            flash('Agendamento atualizado com sucesso!', 'success')
            return redirect(url_for('main.index'))
        except Exception as e:
            db.session.rollback()
            flash(f'Erro ao atualizar agendamento: {str(e)}', 'error')
            return redirect(url_for('schedules.edit_schedule', schedule_id=schedule.id))

    servers = Server.query.all()
    cloud_storages = CloudStorage.query.all()
    return render_template('edit_schedule.html', schedule=schedule, servers=servers, cloud_storages=cloud_storages)

@schedules_bp.route('/delete_schedule/<int:schedule_id>', methods=['POST', 'DELETE'])
@login_required
def delete_schedule(schedule_id):
    if not current_user.can(Permission.MANAGE_SCHEDULES):
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    schedule = Schedule.query.get_or_404(schedule_id)
    try:
        db.session.delete(schedule)
        db.session.commit()
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
            return jsonify({'status': 'success', 'message': 'Agendamento excluído com sucesso!'})
        flash('Agendamento excluído com sucesso!', 'success')
        return redirect(url_for('main.index'))
    except Exception as e:
        db.session.rollback()
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json:
            return jsonify({'status': 'error', 'message': str(e)}), 500
        flash(f'Erro ao excluir agendamento: {str(e)}', 'error')
        return redirect(url_for('main.index'))

@schedules_bp.route('/toggle_schedule/<int:schedule_id>', methods=['POST'])
@login_required
def toggle_schedule(schedule_id):
    if not current_user.can(Permission.MANAGE_SCHEDULES):
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    schedule = Schedule.query.get_or_404(schedule_id)
    schedule.is_active = not schedule.is_active
    
    if schedule.is_active and schedule.cron_expression and croniter:
        iter_cron = croniter(schedule.cron_expression, datetime.datetime.now())
        schedule.next_run = iter_cron.get_next(datetime.datetime)
    else:
        schedule.next_run = None
        
    db.session.commit()
    
    action = 'ativado' if schedule.is_active else 'desativado'
    return jsonify({'status': 'success', 'message': f'Agendamento {action} com sucesso!', 'is_active': schedule.is_active})

@schedules_bp.route('/run_schedule/<int:schedule_id>', methods=['POST'])
@login_required
def run_schedule(schedule_id):
    if not current_user.can(Permission.MANAGE_SCHEDULES):
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    schedule = Schedule.query.get_or_404(schedule_id)
    
    try:
        import psycopg
        import datetime as dt_mod
        
        # Resolve database list
        dbs_to_backup = []
        if schedule.mode in ['physical', 'wal']:
            dbs_to_backup = ['ALL']
        elif not schedule.database_names or schedule.database_names.strip() == '':
            # database_names vazio: tenta buscar dinamicamente via conexão direta
            from .services import get_databases_for_server
            dbs_to_backup = get_databases_for_server(schedule.server)
            if not dbs_to_backup:
                return jsonify({'status': 'error', 'message': (
                    'Nenhum banco configurado no agendamento e não foi possível conectar ao servidor '
                    f'"{schedule.server.name}" para listar os bancos automaticamente. '
                    'Edite o agendamento e selecione os bancos manualmente.'
                )}), 400
        elif '__ALL__' in schedule.database_names or '__AUTO__' in schedule.database_names:
            from .services import get_databases_for_server
            dbs_to_backup = get_databases_for_server(schedule.server)
            if not dbs_to_backup:
                return jsonify({'status': 'error', 'message': (
                    f'Não foi possível listar bancos do servidor "{schedule.server.name}". Verifique a conectividade.'
                )}), 400
        else:
            dbs_to_backup = [db.strip() for db in schedule.database_names.split(',') if db.strip()]

        # Filtra schemas virtuais/diagnóstico do MySQL/MariaDB (evita erro 3167 e falha em sys.host_summary)
        if getattr(schedule.server, 'db_type', None) in ('mysql', 'mariadb') and dbs_to_backup:
            virtual_mysql_schemas = {'information_schema', 'performance_schema', 'sys'}
            dbs_to_backup = [d for d in dbs_to_backup if d.lower() not in virtual_mysql_schemas]

        if not dbs_to_backup:
            return jsonify({'status': 'error', 'message': 'Nenhum banco de dados encontrado para o agendamento.'}), 400


        # Nova Estrutura de destino de diretórios: YYYYMMDD/NomeAgendamento/
        now_local = dt_mod.datetime.now()
        date_str = now_local.strftime('%Y%m%d')
        schedule_folder_name = schedule.name.replace(' ', '_')
        job_folder_path = os.path.join(date_str, schedule_folder_name)

        # Captura valores primitivos antes do loop para evitar DetachedInstanceError entre commits
        sched_id = schedule.id
        sched_server_id = schedule.server_id
        sched_parallelism = schedule.parallelism
        sched_cloud_storage_id = schedule.cloud_storage_id
        sched_encryption = schedule.encryption_enabled
        sched_mode = schedule.mode
        sched_compression = schedule.compression
        sched_dedup = schedule.deduplication_enabled
        sched_backup_type = schedule.backup_type

        from .services import run_backup_task
        dispatched_count = 0
        dispatch_errors = []
        for db_name in dbs_to_backup:
            try:
                run_backup_task(
                    app=current_app._get_current_object(),
                    server_id=sched_server_id,
                    db_name=db_name,
                    backup_destination_path=job_folder_path,
                    parallelism=sched_parallelism,
                    schedule_id=sched_id,
                    cloud_storage_id=sched_cloud_storage_id,
                    encryption_enabled=sched_encryption,
                    mode=sched_mode,
                    compression=sched_compression,
                    deduplication_enabled=sched_dedup,
                    backup_type=sched_backup_type
                )
                dispatched_count += 1
            except Exception as db_err:
                current_app.logger.error(f"Erro ao enfileirar banco '{db_name}' na agenda #{sched_id}: {db_err}")
                dispatch_errors.append(f"{db_name}: {db_err}")

        if dispatched_count == 0 and dispatch_errors:
            return jsonify({'status': 'error', 'message': f'Falha ao iniciar bancos: {"; ".join(dispatch_errors[:3])}'}), 500

        msg = f'Execução de {dispatched_count}/{len(dbs_to_backup)} banco(s) iniciada em segundo plano.'
        if dispatch_errors:
            msg += f' ({len(dispatch_errors)} erro(s) ao enfileirar).'
        return jsonify({'status': 'success', 'message': msg})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao iniciar: {str(e)}'}), 500

@schedules_bp.route('/cancel_schedule_execution/<int:schedule_id>', methods=['POST'])
@login_required
def cancel_schedule_execution(schedule_id):
    if not current_user.can(Permission.MANAGE_SCHEDULES):
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    from .models import Backup
    schedule = Schedule.query.get_or_404(schedule_id)
    running_backups = Backup.query.filter(
        Backup.schedule_id == schedule.id,
        Backup.status.in_(['Running', 'Pending', 'Paused', 'Backing up', 'Queued'])
    ).all()
    
    if running_backups:
        for b in running_backups:
            b.status = 'Failed'
            b.error_details = 'Cancelado manualmente pelo usuário via painel de Agendamentos.'
        db.session.commit()
        return jsonify({'status': 'success', 'message': f'{len(running_backups)} execução(ões) cancelada(s).'})
        
    return jsonify({'status': 'error', 'message': 'Nenhuma execução em andamento encontrada.'}), 404

@schedules_bp.route('/migrate_cloud_storage_schedules', methods=['POST'])
@login_required
def migrate_cloud_storage_schedules():
    if not current_user.is_administrator:
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403
    data = request.form
    source_id, target_id = data.get('source_storage_id'), data.get('target_storage_id')
    if not source_id or not target_id:
        return jsonify({'status': 'error', 'message': 'Preencha origem e destino.'}), 400
    try:
        schedules = Schedule.query.filter_by(cloud_storage_id=source_id).all()
        for s in schedules: s.cloud_storage_id = target_id
        db.session.commit()
        return jsonify({'status': 'success', 'message': f'{len(schedules)} agendamentos migrados.'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500

@schedules_bp.route('/run_retention/<int:schedule_id>', methods=['POST'])
@login_required
def run_retention_schedule(schedule_id):
    if not current_user.can(Permission.MANAGE_SCHEDULES):
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    from .services import cleanup_old_backups
    schedule = Schedule.query.get_or_404(schedule_id)
    try:
        deleted = cleanup_old_backups(schedule.id)
        return jsonify({
            'status': 'success',
            'message': f'Rotina de retenção executada para "{schedule.name}". {deleted} backup(s) antigo(s) e pastas expiradas processados.',
            'deleted_count': deleted
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao executar retenção: {str(e)}'}), 500

@schedules_bp.route('/run_retention_all', methods=['POST'])
@login_required
def run_retention_all():
    if not current_user.can(Permission.MANAGE_SCHEDULES):
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    from .services import cleanup_all_old_backups
    try:
        deleted = cleanup_all_old_backups()
        return jsonify({
            'status': 'success',
            'message': f'Rotina global de retenção executada com sucesso! {deleted} backup(s) antigo(s) e pastas de datas expiradas processados.',
            'deleted_count': deleted
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao executar retenção global: {str(e)}'}), 500