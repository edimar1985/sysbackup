import os
from celery import Celery
from app import create_app

# Filas consumidas pelos workers do pool balanceado (usadas também no drain/resume do painel Admin)
WORKER_QUEUES = ('queue_logical', 'queue_physical', 'queue_maintenance')

def make_celery(app):
    celery = Celery(
        app.import_name,
        backend=os.environ.get('CELERY_RESULT_BACKEND', 'redis://localhost:6379/0'),
        broker=os.environ.get('CELERY_BROKER_URL', 'redis://localhost:6379/0'),
        include=['app.tasks']
    )
    celery.conf.update(app.config)
    
    # Previne que tarefas muito longas (como dumps) sejam re-agendadas pelo Redis 
    # se ultrapassarem o timeout padrão (1 hora), além de melhorar a distribuição de carga
    celery.conf.update(
        broker_transport_options={'visibility_timeout': 172800}, # 48 horas
        timezone='America/Sao_Paulo',
        enable_utc=True,
        task_acks_late=True, # Confirma tarefa só no final
        worker_prefetch_multiplier=1, # Worker puxa apenas 1 tarefa por vez (justo)
        task_reject_on_worker_lost=True,
        task_time_limit=86400,        # 24 horas (hard limit)
        task_soft_time_limit=82800,   # 23 horas (soft limit)
        task_routes={
            # ATENÇÃO: os nomes aqui devem ser idênticos ao param `name=` de cada @shared_task
            # Backup lógico (pg_dump)
            'app.tasks.perform_backup':          {'queue': 'queue_logical'},
            # Restore físico e lógico
            'app.tasks.perform_restore':         {'queue': 'queue_physical'},
            # Explorer / restores de tabelas/linhas
            'app.tasks.mount_backup_explorer':   {'queue': 'queue_physical'},
            'app.tasks.perform_table_restore':   {'queue': 'queue_physical'},
            'app.tasks.perform_rows_restore':    {'queue': 'queue_physical'},
            # Migrações
            'app.tasks.perform_migration':       {'queue': 'queue_logical'},
            'app.tasks.perform_data_migration':  {'queue': 'queue_logical'},
            # Orquestração / manutenção
            'app.tasks.perform_export':          {'queue': 'queue_maintenance'},
            'app.tasks.perform_sandbox_test':    {'queue': 'queue_maintenance'},
        },
        task_default_queue='queue_maintenance',
        worker_concurrency=int(os.environ.get('CELERY_WORKER_CONCURRENCY', 16))
    )

    class ContextTask(celery.Task):
        def __call__(self, *args, **kwargs):
            with app.app_context():
                return self.run(*args, **kwargs)

    celery.Task = ContextTask
    return celery

app = create_app()

# Standard entry point for Celery CLI and Flower
celery = make_celery(app)

# Optional: Alias for tools that look for 'celery_app'
celery_app = celery

if __name__ == '__main__':
    celery.start()