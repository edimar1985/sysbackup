"""
Pacote de tarefas Celery (Backround Tasks).

Este __init__.py re-exporta todas as tarefas assíncronas registradas com @shared_task
para manter a retrocompatibilidade com a configuração global do Celery e importações
existentes no restante do sistema (ex: services/ e views/).
"""

# Re-exports das tarefas organizadas por sub-módulo
from .backup import collect_server_specs_via_ssh, perform_backup  # noqa: F401
from .restore import perform_restore                              # noqa: F401
from .migration import perform_migration, perform_data_migration  # noqa: F401
from .orchestration import perform_export, perform_sandbox_test  # noqa: F401
from .explorer import (                                           # noqa: F401
    mount_backup_explorer,
    perform_table_restore,
    perform_rows_restore,
)
