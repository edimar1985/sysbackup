import os
import shutil
from app.config_utils import get_config


def wrap_command_with_cpu_limits(cmd, cpu_limit=None):
    """Wrap a command with niceness and optional cpulimit if configured.

    Uses configuration keys:
    - `backup_nice` (int, default 10) to apply `nice -n`.
    - `pg_cpu_limit_percent` (int) or env `PG_CPU_LIMIT_PERCENT` to apply `cpulimit -l` if tool is available.

    Note: `cpulimit` must be installed on the host for percent limiting to work. If absent,
    the function will still apply `nice` which reduces scheduling priority but does not cap CPU.
    """
    try:
        nice_val = int(get_config('backup_nice', 19))
    except Exception:
        nice_val = 19

    # Allow explicit override via parameter, then environment, then config
    if cpu_limit is None:
        env_limit = os.environ.get('PG_CPU_LIMIT_PERCENT')
        try:
            cfg_limit = get_config('pg_cpu_limit_percent', None)
        except Exception:
            cfg_limit = None

        if env_limit:
            try:
                cpu_limit = int(env_limit)
            except:
                cpu_limit = None
        elif cfg_limit:
            try:
                cpu_limit = int(cfg_limit)
            except:
                cpu_limit = None

    # Apply nice if available
    nice_available = shutil.which('nice') is not None
    cpulimit_available = shutil.which('cpulimit') is not None

    # CORREÇÃO: Adicionada a flag '-i' para que o cpulimit inclua os processos filhos (workers do pg_dump -j)
    if cpu_limit and cpulimit_available and nice_available:
        return ['nice', '-n', str(nice_val), 'cpulimit', '-l', str(cpu_limit), '-i', '--'] + cmd

    # If only cpulimit available, prefix it (best-effort com -i)
    if cpu_limit and cpulimit_available:
        return ['cpulimit', '-l', str(cpu_limit), '-i', '--'] + cmd

    # If only nice available, use it
    if nice_available:
        return ['nice', '-n', str(nice_val)] + cmd

    return cmd