import logging
from datetime import datetime, timedelta
import os
import psycopg
try:
    import pyodbc
except ImportError:
    pyodbc = None
try:
    from croniter import croniter
except ImportError:
    croniter = None
from app.models import db, Schedule, Server
from app.models import Backup

def check_and_run_schedules(app):
    """Checks all active schedules and runs any that are due."""
    with app.app_context():
        from app import services # Lazy import to prevent circular dependency
        from app.config_utils import get_config
        import pytz
        
        now = datetime.now()
        now_utc = datetime.utcnow()
        active_schedules = Schedule.query.filter_by(is_active=True).all()
        app.logger.info(f"SCHEDULER: Checking {len(active_schedules)} active schedules...")

        for schedule in active_schedules:
            # --- DEBOUNCE GLOBAL: Evita execução duplicada no mesmo minuto ---
            last_run = Backup.query.filter_by(schedule_id=schedule.id).order_by(Backup.created_at.desc()).first()
            if last_run and last_run.created_at > now_utc - timedelta(minutes=1):
                continue

            run_job = False
            run_mode = None # 'full', 'diff', 'log', 'logical', 'physical', 'wal'
            
            # 1. LÓGICA DE CRON EXPRESSION
            if schedule.cron_expression:
                if not schedule.next_run:
                    if croniter:
                        try:
                            iter_cron = croniter(schedule.cron_expression, now)
                            schedule.next_run = iter_cron.get_next(datetime)
                            db.session.commit()
                        except Exception as cron_err:
                            app.logger.error(f"SCHEDULER: Error initializing next_run for '{schedule.name}': {cron_err}")
                
                if schedule.next_run and now >= schedule.next_run:
                    # --- VALIDAÇÃO DE SEGURANÇA PARA FREQUÊNCIA SEMANAL ---
                    if schedule.frequency == 'weekly' and schedule.day_of_week:
                        try:
                            scheduled_days = [int(d.strip()) for d in schedule.day_of_week.split(',') if d.strip().isdigit()]
                            if scheduled_days and now.weekday() not in scheduled_days:
                                app.logger.warning(
                                    f"SCHEDULER: Agendamento '{schedule.name}' ignorado hoje (dia da semana {now.weekday()}) "
                                    f"pois não consta nos dias configurados {scheduled_days}."
                                )
                                # Atualiza o next_run para a próxima data válida
                                if croniter:
                                    try:
                                        iter_cron = croniter(schedule.cron_expression, now)
                                        next_val = iter_cron.get_next(datetime)
                                        while next_val <= now or (next_val.weekday() not in scheduled_days):
                                            next_val = iter_cron.get_next(datetime)
                                        schedule.next_run = next_val
                                        db.session.commit()
                                    except Exception:
                                        pass
                                continue
                        except Exception as sched_day_err:
                            app.logger.error(f"SCHEDULER: Erro ao validar dias da semana para '{schedule.name}': {sched_day_err}")

                    run_job = True
                    run_mode = schedule.mode
                    
                    # Atualiza o próximo agendamento (next_run) para a próxima ocorrência
                    if croniter:
                        try:
                            base_time = schedule.next_run or now
                            iter_cron = croniter(schedule.cron_expression, base_time)
                            next_val = iter_cron.get_next(datetime)
                            # Se for semanal, garante que next_val caia em um dos dias configurados
                            if schedule.frequency == 'weekly' and schedule.day_of_week:
                                valid_days = [int(d.strip()) for d in schedule.day_of_week.split(',') if d.strip().isdigit()]
                                while next_val <= now or (valid_days and next_val.weekday() not in valid_days):
                                    next_val = iter_cron.get_next(datetime)
                            else:
                                while next_val <= now:
                                    next_val = iter_cron.get_next(datetime)
                            schedule.next_run = next_val
                            db.session.commit()
                        except Exception as cron_err:
                            app.logger.error(f"SCHEDULER: Error updating next_run for '{schedule.name}': {cron_err}")

            # 1.5. LÓGICA DE INTERVALO (Minutos)
            elif schedule.frequency == 'interval' and schedule.interval_minutes:
                last_run = Backup.query.filter_by(schedule_id=schedule.id).order_by(Backup.created_at.desc()).first()
                if not last_run:
                    run_job = True
                    run_mode = schedule.mode
                else:
                    minutes_passed = (now_utc - last_run.created_at).total_seconds() / 60
                    if minutes_passed >= schedule.interval_minutes:
                        run_job = True
                        run_mode = schedule.mode

            # 2. LÓGICA DE AGENDAMENTO DIÁRIO / FREQUÊNCIA ESTÁTICA
            elif schedule.execute_time:
                # Verifica se é o horário exato da execução diária
                is_time_match = (schedule.execute_time.hour == now.hour and schedule.execute_time.minute == now.minute)

                # --- DEBOUNCE: Evita execução duplicada no mesmo minuto ---
                last_run = Backup.query.filter_by(schedule_id=schedule.id).order_by(Backup.created_at.desc()).first()
                if last_run and last_run.created_at > now_utc - timedelta(minutes=1):
                    # Já rodou neste minuto (ou muito recentemente), pula
                    pass
                else:
                    if is_time_match:
                        # Weekly check
                        if schedule.frequency == 'weekly':
                            scheduled_days = [int(d) for d in schedule.day_of_week.split(',')]
                            if now.weekday() in scheduled_days:
                                run_job = True
                                run_mode = schedule.mode
                        # Monthly check
                        elif schedule.frequency == 'monthly':
                            if schedule.day_of_month is not None and schedule.day_of_month == now.day:
                                run_job = True
                                run_mode = schedule.mode
                        # Daily check
                        elif schedule.frequency == 'daily':
                            run_job = True
                            run_mode = schedule.mode

            # --- LÓGICA SMART SQL SERVER / GFS (Avaliação Complementar) ---
            if schedule.backup_type == 'smart_sql_server':
                # 1. Avalia se deve disparar um backup de Log agora (mesmo que não seja o momento do backup principal)
                # Logs rodam ao longo do dia, independente de cron ou execute_time principal
                if schedule.log_backup_interval_minutes and schedule.log_backup_interval_minutes > 0:
                    minutes_since_midnight = now.hour * 60 + now.minute
                    if minutes_since_midnight % schedule.log_backup_interval_minutes == 0:
                        # Verifica debounce para logs para evitar múltiplos disparos no mesmo minuto
                        last_run_log = Backup.query.filter_by(schedule_id=schedule.id, backup_type='log').order_by(Backup.created_at.desc()).first()
                        if not last_run_log or last_run_log.created_at <= now_utc - timedelta(minutes=1):
                            # Se run_job já for True (é hora do backup principal), damos prioridade ao principal (Full/Diff)
                            if not run_job:
                                run_job = True
                                run_mode = 'log'
                                app.logger.info(f"SCHEDULER: Smart SQL - Executing LOG backup (Interval: {schedule.log_backup_interval_minutes}m)")

                # 2. Se for disparar o backup principal (run_job=True e run_mode != 'log'), decide entre Full e Diff
                if run_job and run_mode != 'log':
                    if schedule.full_backup_day is not None and now.weekday() == schedule.full_backup_day:
                        run_mode = 'full'
                        app.logger.info(f"SCHEDULER: Smart SQL - Executing FULL backup (Day {now.weekday()})")
                    else:
                        run_mode = 'diff'
                        app.logger.info(f"SCHEDULER: Smart SQL - Executing DIFF backup")

            # Ajustes Finais para outros modos
            elif run_job:
                if schedule.server and getattr(schedule.server, 'db_type', 'postgres') == 'sqlserver':
                    if schedule.backup_type == 'full':
                        run_mode = 'full'
                    elif schedule.backup_type == 'diff':
                        run_mode = 'diff'
                    elif schedule.backup_type == 'incr':
                        run_mode = 'log'
                    elif schedule.backup_type == 'auto_full_sunday':
                        run_mode = 'full' if now.weekday() == 6 else 'diff'
                    else:
                        run_mode = 'full' if not run_mode else run_mode
                else:
                    if not run_mode:
                        run_mode = schedule.mode

            if run_job:
                run_backup_type = None

                # --- TRADUÇÃO PARA POSTGRESQL SMART GFS ---
                # Se for Postgres e a estratégia for Smart, traduzimos run_mode ('full', 'diff', 'log') 
                # para os modos reais do Postgres ('physical', 'wal') e passamos o backup_type explicitamente.
                if getattr(schedule.server, 'db_type', 'postgres') == 'postgres' and schedule.backup_type == 'smart_sql_server':
                    run_backup_type = run_mode
                    if run_mode == 'log':
                        run_mode = 'wal'
                    else:
                        run_mode = 'physical'

                # --- PRÉ-CHECK INTELIGENTE ---
                # Sincroniza bancos (remove inexistentes, adiciona novos se __AUTO__)
                services.sync_schedule_databases(schedule)
                
                app.logger.info(f"SCHEDULER: Triggering job '{schedule.name}' (ID: {schedule.id})")
                try:
                    dbs_to_backup = []
                    if run_mode in ['physical', 'wal']:
                        dbs_to_backup = ['ALL']
                    elif not schedule.database_names or schedule.database_names.strip() == '':
                        # database_names vazio: tenta buscar dinamicamente
                        server = Server.query.get(schedule.server_id)
                        dbs_to_backup = services.get_databases_for_server(server)
                        if not dbs_to_backup:
                            app.logger.warning(
                                f"SCHEDULER: Agendamento '{schedule.name}' sem bancos configurados "
                                f"e servidor '{server.name}' inacessível. Nenhum backup disparado. "
                                f"Edite o agendamento e selecione os bancos manualmente."
                            )
                    elif '__ALL__' in schedule.database_names or '__AUTO__' in schedule.database_names:
                        server = Server.query.get(schedule.server_id)
                        dbs_to_backup = services.get_databases_for_server(server)
                        if not dbs_to_backup:
                            app.logger.warning(
                                f"SCHEDULER: Não foi possível listar bancos do servidor "
                                f"'{server.name}' para o agendamento '{schedule.name}'."
                            )
                    else:
                        # Bancos configurados manualmente — usa diretamente sem tentar conexão
                        dbs_to_backup = [db.strip() for db in schedule.database_names.split(',') if db.strip()]
                        app.logger.info(
                            f"SCHEDULER: Usando bancos configurados manualmente para '{schedule.name}': {dbs_to_backup}"
                        )

                    # Filtra schemas virtuais/diagnóstico do MySQL/MariaDB (evita erro 3167 e falha em sys.host_summary)
                    if getattr(schedule.server, 'db_type', None) in ('mysql', 'mariadb') and dbs_to_backup:
                        virtual_mysql_schemas = {'information_schema', 'performance_schema', 'sys'}
                        dbs_to_backup = [d for d in dbs_to_backup if d.lower() not in virtual_mysql_schemas]

                    
                    # Nova Estrutura: YYYYMMDD/NomeAgendamento/
                    date_str = now.strftime('%Y%m%d')
                    schedule_folder_name = schedule.name.replace(' ', '_')
                    job_folder_path = os.path.join(date_str, schedule_folder_name)

                    # Captura atributos primitivos antes do loop para evitar DetachedInstanceError
                    sched_id = schedule.id
                    sched_name = schedule.name
                    sched_server_id = schedule.server_id
                    sched_parallelism = schedule.parallelism
                    sched_cloud_storage_id = schedule.cloud_storage_id
                    sched_encryption = schedule.encryption_enabled

                    app.logger.info(f"SCHEDULER: Found {len(dbs_to_backup)} DBs for schedule '{sched_name}'.")
                    for db_name in dbs_to_backup:
                        try:
                            # run_backup_task cria automaticamente a subpasta do banco (ex: server_db_timestamp) dentro do path
                            services.run_backup_task(app, sched_server_id, db_name, backup_destination_path=job_folder_path, parallelism=sched_parallelism, schedule_id=sched_id, cloud_storage_id=sched_cloud_storage_id, encryption_enabled=sched_encryption, mode=run_mode, backup_type=run_backup_type)
                            app.logger.info(f"SCHEDULER: - Triggered backup for '{db_name}'.")
                        except Exception as db_err:
                            app.logger.error(f"SCHEDULER: Erro ao disparar banco '{db_name}' na agenda '{sched_name}' (ID: {sched_id}): {db_err}")

                except Exception as e:
                    app.logger.error(f"SCHEDULER: ERROR running job '{schedule.name}': {e}")
        
        # --- WATCHDOG AUTOMÁTICO DE AUTO-RECUPERAÇÃO DE TAREFAS (PENDING / STUCK) ---
        auto_recover_pending_and_stuck_tasks(app, now_utc)

        # --- ROTINA DE SANDBOX SEMANAL (Domingo às 04:00) ---
        # Verifica se é Domingo (6) e 04:00 da manhã
        if now.weekday() == 6 and now.hour == 4 and now.minute == 0:
            app.logger.info("SCHEDULER: Iniciando rotina semanal de Sandbox de Restore...")
            try:
                services.run_sandbox_test_task(app)
            except Exception as e:
                app.logger.error(f"SCHEDULER: Erro ao iniciar Sandbox Test: {e}")
        
        # --- ROTINA DE LIMPEZA DIÁRIA DE RETENÇÃO E TEMPORÁRIOS (03:00) ---
        if now.hour == 3 and now.minute == 0:
            app.logger.info("SCHEDULER: Iniciando rotina diária de retenção de backups...")
            try:
                deleted_backups = services.cleanup_all_old_backups()
                if deleted_backups > 0:
                    app.logger.info(f"SCHEDULER: Retenção concluída. {deleted_backups} backup(s) antigo(s) removido(s).")
            except Exception as e:
                app.logger.error(f"SCHEDULER: Erro na retenção de backups: {e}")

            app.logger.info("SCHEDULER: Iniciando limpeza de arquivos temporários de migração e sistema...")
            try:
                count = services.cleanup_temp_migration_files()
                if count > 0:
                    app.logger.info(f"SCHEDULER: Limpeza de temporários concluída. {count} arquivos removidos.")
                
                # Limpeza de logs e dados antigos de migração com base na retenção
                deleted_migrations = services.cleanup_old_migrations(app)
                if deleted_migrations > 0:
                    app.logger.info(f"SCHEDULER: Limpeza de histórico concluída. {deleted_migrations} migrações antigas removidas.")

                temp_sys_count = services.cleanup_system_temp_files(app)
                if temp_sys_count > 0:
                    app.logger.info(f"SCHEDULER: Limpeza de temporários do sistema: {temp_sys_count} itens removidos.")
            except Exception as e:
                app.logger.error(f"SCHEDULER: Erro na limpeza de temporários/migração: {e}")

        # --- ROTINA FINOPS MENSAL (Dia 1 às 05:00) ---
        # Verifica se é dia 1 do mês e 05:00 da manhã
        if now.day == 1 and now.hour == 5 and now.minute == 0:
            app.logger.info("SCHEDULER: Iniciando otimização FinOps mensal...")
            try:
                from app.cloud_service import run_auto_finops_optimization
                run_auto_finops_optimization(app)
            except Exception as e:
                app.logger.error(f"SCHEDULER: Erro no FinOps Auto: {e}")

def auto_recover_pending_and_stuck_tasks(app, now_utc):
    """
    Watchdog automático que verifica se tarefas estão pendentes há mais de 10 minutos
    ou presas há mais de 2 horas. Re-dispara tarefas pendentes no Celery ou encerra expiradas.
    """
    from app.models import db, Backup, Migration, Restore
    from app.services import update_log
    
    try:
        pending_cutoff = now_utc - timedelta(minutes=10)
        failed_cutoff = now_utc - timedelta(hours=6)

        # 1. Backups Pendentes
        pending_backups = Backup.query.filter(Backup.status == 'Pending', Backup.created_at < pending_cutoff).all()
        for b in pending_backups:
            if b.created_at < failed_cutoff:
                b.status = 'Failed'
                b.error_details = 'Tarefa pendente expirou sem execução pelo worker após 6h na fila (Watchdog).'
                b.finished_at = now_utc
                try:
                    update_log(b.task_id, "[ERROR] Watchdog: Tarefa cancelada automaticamente após 6h em Pending sem execução pelo worker.", level='ERROR')
                except Exception:
                    pass
                app.logger.warning(f"WATCHDOG: Backup {b.id} ({b.task_id}) cancelado por expiração em Pending (>6h).")

        # 2. Migrações Pendentes
        pending_migrations = Migration.query.filter(Migration.status == 'Pending', Migration.created_at < pending_cutoff).all()
        for m in pending_migrations:
            if m.created_at < failed_cutoff:
                m.status = 'Failed'
                m.error_details = 'Migração pendente expirou sem execução pelo worker após 6h na fila (Watchdog).'
                m.finished_at = now_utc
                app.logger.warning(f"WATCHDOG: Migração {m.id} ({m.task_id}) cancelada por expiração em Pending (>6h).")

        # 3. Inspeção ativa do Celery para detectar processos que morreram no Linux (OOM / Kill / Reinício de container)
        active_celery_task_ids = set()
        celery_reachable = False
        try:
            from celery import current_app as celery_app
            insp = celery_app.control.inspect(timeout=5)
            active_tasks = insp.active() or {}
            reserved_tasks = insp.reserved() or {}
            scheduled_tasks = insp.scheduled() or {}
            
            for worker_tasks in active_tasks.values():
                for t in worker_tasks:
                    if 'id' in t: active_celery_task_ids.add(t['id'])
            for worker_tasks in reserved_tasks.values():
                for t in worker_tasks:
                    if 'id' in t: active_celery_task_ids.add(t['id'])
            for worker_tasks in scheduled_tasks.values():
                for t in worker_tasks:
                    if 'id' in t: active_celery_task_ids.add(t['id'])
            
            if active_tasks or reserved_tasks or scheduled_tasks:
                celery_reachable = True
        except Exception as e:
            app.logger.debug(f"WATCHDOG: Celery inspect indisponível no momento: {e}")

        # 4. Tarefas presas em Running / Backing up / Restoring
        # Grace period seguro para evitar falso-positivo em tarefas pesadas/stream.
        # Backups/restores multi-TB (ex: 2.6 TB MySQL ou 2 TB PG físico) podem ultrapassar 12h facilmente;
        # NUNCA encerramos uma tarefa que esteja confirmada como ativa no Celery ou gravando em disco.
        zombie_grace_period = now_utc - timedelta(minutes=45)
        stuck_cutoff = now_utc - timedelta(hours=48)

        def _has_recent_disk_activity(dest_path, log_filename=None, max_idle_minutes=30):
            """Verifica se o arquivo de log ou o diretório de saída recebeu escrita recente."""
            try:
                now_ts = datetime.now().timestamp()
                threshold = max_idle_minutes * 60
                if dest_path and log_filename:
                    lp = os.path.join(dest_path, log_filename)
                    if os.path.exists(lp) and (now_ts - os.path.getmtime(lp)) < threshold:
                        return True
                if dest_path and os.path.exists(dest_path):
                    if (now_ts - os.path.getmtime(dest_path)) < threshold:
                        return True
                    if os.path.isdir(dest_path):
                        for entry in os.scandir(dest_path):
                            try:
                                if (now_ts - entry.stat().st_mtime) < threshold:
                                    return True
                            except OSError:
                                pass
            except Exception:
                pass
            return False

        # Backups
        running_backups = Backup.query.filter(Backup.status.in_(['Running', 'Backing up'])).all()
        for b in running_backups:
            check_time = b.started_at if b.started_at else b.created_at
            # Proteção absoluta: se o Celery confirmou que a task está ativa, NUNCA marca como falha
            if celery_reachable and b.task_id and b.task_id in active_celery_task_ids:
                continue
            # Caso 1: Celery está respondendo e a task_id não existe mais na fila/execução (Worker ou processo morreu)
            if celery_reachable and b.task_id and b.task_id not in active_celery_task_ids and check_time and check_time < zombie_grace_period:
                if _has_recent_disk_activity(b.destination_path, b.log_file):
                    continue
                b.status = 'Failed'
                b.error_details = 'Processo finalizado inesperadamente no Linux (Processo abortado, OOM Killer ou reinício do worker).'
                b.finished_at = now_utc
                try:
                    update_log(b.task_id, "[ERROR] Watchdog: Processo foi finalizado pelo sistema operacional (OOM/Worker crash) e não está mais ativo.", level='ERROR')
                except Exception: pass
                app.logger.warning(f"WATCHDOG: Backup zombie detectado e finalizado: ID={b.id}, TaskID={b.task_id}")
            elif not celery_reachable and check_time and check_time < stuck_cutoff:
                if _has_recent_disk_activity(b.destination_path, b.log_file):
                    continue
                b.status = 'Failed'
                b.error_details = 'Execução encerrada por inatividade prolongada do worker (>48h sem atividade - Watchdog).'
                b.finished_at = now_utc

        # Migrações
        running_migrations = Migration.query.filter(Migration.status.in_(['Running', 'Backing up', 'Restoring'])).all()
        for m in running_migrations:
            check_time = m.started_at if m.started_at else m.created_at
            if celery_reachable and m.task_id and m.task_id in active_celery_task_ids:
                continue
            if celery_reachable and m.task_id and m.task_id not in active_celery_task_ids and check_time and check_time < zombie_grace_period:
                if _has_recent_disk_activity(getattr(m, 'log_path', None), m.log_file):
                    continue
                m.status = 'Failed'
                m.error_details = 'Processo finalizado inesperadamente no Linux (Processo abortado, OOM Killer ou reinício do worker).'
                m.finished_at = now_utc
                app.logger.warning(f"WATCHDOG: Migração zombie detectada e finalizada: ID={m.id}, TaskID={m.task_id}")
            elif not celery_reachable and check_time and check_time < stuck_cutoff:
                if _has_recent_disk_activity(getattr(m, 'log_path', None), m.log_file):
                    continue
                m.status = 'Failed'
                m.error_details = 'Execução encerrada por inatividade prolongada do worker (>48h sem atividade - Watchdog).'
                m.finished_at = now_utc

        # Restores
        running_restores = Restore.query.filter(Restore.status.in_(['Running', 'Restoring'])).all()
        for r in running_restores:
            check_time = r.started_at if r.started_at else r.created_at
            if celery_reachable and r.task_id and r.task_id in active_celery_task_ids:
                continue
            if celery_reachable and r.task_id and r.task_id not in active_celery_task_ids and check_time and check_time < zombie_grace_period:
                if _has_recent_disk_activity(r.destination_path, r.log_file):
                    continue
                r.status = 'Failed'
                r.error_details = 'Processo finalizado inesperadamente no Linux (Processo abortado, OOM Killer ou reinício do worker).'
                r.finished_at = now_utc
                app.logger.warning(f"WATCHDOG: Restore zombie detectado e finalizado: ID={r.id}, TaskID={r.task_id}")
            elif not celery_reachable and check_time and check_time < stuck_cutoff:
                if _has_recent_disk_activity(r.destination_path, r.log_file):
                    continue
                r.status = 'Failed'
                r.error_details = 'Execução encerrada por inatividade prolongada do worker (>48h sem atividade - Watchdog).'
                r.finished_at = now_utc

        db.session.commit()
    except Exception as e:
        app.logger.error(f"WATCHDOG: Erro na rotina de auto-recuperação: {e}")
        db.session.rollback()
