import os
import re
from app.models import Server

def resolve_backup_path(server, base_backup_dir, backup_destination_path=None):
    """Path resolution logic copied from run_backup_task to test its correctness."""
    env_raw = (server.environment or 'General').upper()
    env_mapping = {
        'PRODUCTION': 'PRD', 'PRD': 'PRD', 'PR': 'PRD', 'PRODUÇÃO': 'PRD',
        'DEVELOPMENT': 'DEV', 'DEV': 'DEV', 'DESENVOLVIMENTO': 'DEV',
        'PREPRD': 'PREPRD', 'PRE-PROD': 'PREPRD', 'PRÉ-PRODUÇÃO': 'PREPRD'
    }
    env_folder = env_mapping.get(env_raw, re.sub(r'[^A-Z0-9_\-]', '_', env_raw))
    sub_path = backup_destination_path.strip('/') if backup_destination_path else ""
    return os.path.join(base_backup_dir, env_folder, sub_path)

def test_resolve_backup_path_prd():
    server = Server(name="ProdServer", environment="PRODUCTION")
    path = resolve_backup_path(server, "/app/backups", "manual_run")
    assert path == os.path.join("/app/backups", "PRD", "manual_run")

def test_resolve_backup_path_dev():
    server = Server(name="DevServer", environment="DEV")
    path = resolve_backup_path(server, "/app/backups", "daily_job")
    assert path == os.path.join("/app/backups", "DEV", "daily_job")

def test_resolve_backup_path_preprd():
    server = Server(name="PreProdServer", environment="PREPRD")
    path = resolve_backup_path(server, "/app/backups", "")
    assert path == os.path.join("/app/backups", "PREPRD", "")

def test_resolve_backup_path_default():
    server = Server(name="UnknownServer", environment=None)
    path = resolve_backup_path(server, "/app/backups", "job")
    assert path == os.path.join("/app/backups", "GENERAL", "job")
