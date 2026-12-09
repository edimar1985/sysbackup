"""
Facade do pacote app.services.

Este __init__.py expõe a API pública do pacote de serviços re-exportando
os símbolos de cada sub-módulo. Nenhuma lógica de negócio deve residir aqui.

Sub-módulos:
  ai.py          — integração com Gemini / Azure OpenAI
  backup.py      — execução e agendamento de backups
  cleanup.py     — limpeza de arquivos antigos e temporários
  ephemeral.py   — containers efêmeros (SQL Server / PostgreSQL)
  explorer.py    — sessões de backup explorer
  migration.py   — migração homogênea e heterogênea
  orchestration.py — orquestração de tarefas (progresso, sandbox, export)
  restic.py      — integração com Restic (snapshots imutáveis)
  restore.py     — execução de restores
"""

# ---------------------------------------------------------------------------
# Utilitários compartilhados (re-export para compatibilidade)
# ---------------------------------------------------------------------------
from ..utils import (                                           # noqa: F401
    get_local_datetime,
    _get_pg_command,
    _calculate_parallelism,
    _get_directory_size,
    set_linux_immutability,
    encrypt_file,
    decrypt_file,
    calculate_file_hash,
    compress_directory_with_logging,
    run_ssh_checked,
    validate_restored_database,
    get_ionice_cmd,
    get_fernet_instance,
    SUPPORTED_PG_VERSIONS,
    is_safe_url,          # movida de services/__init__ → utils em refatoração anterior
)
from ..config_utils import get_config as get_config_service    # noqa: F401
from ..notifications import (                                  # noqa: F401
    send_notification,
    send_generic_notification,
)

# ---------------------------------------------------------------------------
# Estratégias (patterns) re-exportadas para uso externo
# ---------------------------------------------------------------------------
from ..query_strategies import QueryGeneratorFactory           # noqa: F401
from ..restore_strategies import (                             # noqa: F401
    RestoreStrategy,
    PostgresRestoreStrategy,
)
from ..migration_strategies import HeterogeneousMigrationStrategy  # noqa: F401

# ---------------------------------------------------------------------------
# Sub-módulo: AI
# ---------------------------------------------------------------------------
from .ai import (                                              # noqa: F401
    get_ai_client_service,
    analyze_error_with_ai,
    analyze_sandbox_result,
)

# ---------------------------------------------------------------------------
# Sub-módulo: Backup
# ---------------------------------------------------------------------------
from .backup import (                                          # noqa: F401
    check_pause_state,
    get_schedule_job_folder_name,
    get_databases_for_server,
    sync_schedule_databases,
    run_backup_task,
    run_backup_cycle_test,
    get_backup_tree,
)

# ---------------------------------------------------------------------------
# Sub-módulo: Restore
# ---------------------------------------------------------------------------
from .restore import (                                         # noqa: F401
    run_restore_task,
    get_restore_chain_preview,
    verify_sqlserver_chain_integrity,
    get_available_restore_windows,
    run_restore_safety_test,
)

# ---------------------------------------------------------------------------
# Sub-módulo: Migration
# ---------------------------------------------------------------------------
from .migration import (                                       # noqa: F401
    run_migration_task,
    run_data_migration_task,
    _get_sqlalchemy_uri,
    analyze_migration_schema_service,
    analyze_table_ai_service,
    validate_ai_mapping_service,
    HeterogeneousMigrationStrategy,  # re-export da implementação concreta
)

# ---------------------------------------------------------------------------
# Sub-módulo: Orchestration
# ---------------------------------------------------------------------------
from .orchestration import (                                   # noqa: F401
    get_progress,
    cancel_task,
    update_log,
    run_sandbox_test_task,
    run_export_table_task,
    reset_stuck_tasks,
    apply_masking,
    check_predictive_analysis,
)

# ---------------------------------------------------------------------------
# Sub-módulo: Cleanup
# ---------------------------------------------------------------------------
from .cleanup import (                                         # noqa: F401
    cleanup_old_backups,
    cleanup_all_old_backups,
    cleanup_expired_date_folders,
    cleanup_system_temp_files,
    cleanup_temp_migration_files,
    cleanup_old_migrations,
)

# ---------------------------------------------------------------------------
# Sub-módulo: Explorer
# ---------------------------------------------------------------------------
from .explorer import (                                        # noqa: F401
    run_explorer_mount_task,
    stop_explorer_session,
    run_explorer_restore_table_task,
    run_explorer_restore_rows_task,
)

# ---------------------------------------------------------------------------
# Sub-módulo: Ephemeral containers
# ---------------------------------------------------------------------------
from .ephemeral import (                                       # noqa: F401
    start_ephemeral_sql_server,
    start_ephemeral_postgres_server,
    start_ephemeral_postgres_for_physical_restore,
    stop_ephemeral_container,
)

# ---------------------------------------------------------------------------
# Sub-módulo: Restic
# ---------------------------------------------------------------------------
from .restic import ResticService                              # noqa: F401

# ---------------------------------------------------------------------------
# Sub-módulo: Locks Distribuídos (Redis)
# ---------------------------------------------------------------------------
from .lock_service import (                                    # noqa: F401
    acquire_task_lock,
    release_task_lock,
    release_task_lock_by_key,
    clear_all_task_locks,
)

