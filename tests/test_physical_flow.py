import os
import sys
import pytest
from unittest.mock import patch, MagicMock

# Ajusta o path do Python para encontrar a app
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app.models import db, Server, Backup, Restore
from app.services import run_backup_task
from app.tasks import perform_backup, perform_restore

@pytest.fixture(autouse=True)
def setup_server(session):
    # Limpa dados de execuções anteriores no banco de testes
    session.query(Backup).delete()
    session.query(Restore).delete()
    session.query(Server).delete()
    session.commit()

    # Cria um servidor de teste
    server = Server(
        id="test-physical-server-uuid",
        name="server_teste",
        db_type="postgres",
        host="localhost",
        port=5432,
        username="postgres",
        environment="DEV"
    )
    server.set_password("postgres-pass")
    session.add(server)
    session.commit()
    return server

@patch('app.tasks.backup.perform_backup.apply_async')
def test_trigger_physical_backup(mock_apply_async, app, setup_server):
    """Valida que o backup físico é inicializado no banco e agendado com os parâmetros corretos."""
    new_backup = run_backup_task(
        app=app,
        server_id=setup_server.id,
        db_name="ALL",  # Físico é do cluster
        backup_destination_path="manual_physical_run",
        mode="physical",
        parallelism=2
    )
    
    # Verifica se o registro foi criado no banco
    assert new_backup is not None
    assert new_backup.status == 'Pending'
    assert new_backup.mode == 'physical'
    assert new_backup.database_name == 'ALL'
    assert new_backup.backup_format == 'tar'
    
    # Verifica se a task do Celery foi disparada
    mock_apply_async.assert_called_once()
    args_passed = mock_apply_async.call_args[1]['args']
    assert args_passed[11] == 'physical'  # mode parameter
    assert args_passed[6] == 2            # parallelism parameter

@patch('app.postgres.subprocess.Popen')
def test_execute_backup_task_logic(mock_popen, app, session, setup_server):
    """Simula a execução real do Celery perform_backup em modo físico com pg_basebackup."""
    # Configura mock do subprocesso pg_basebackup com stdout/stderr mockados corretamentes
    mock_proc = MagicMock()
    mock_proc.returncode = 0
    mock_proc.communicate.return_value = (b"", b"")
    
    # Mocka stdout e stderr de forma a evitar que retornem MagicMock nas leituras de streams
    mock_proc.stdout = MagicMock()
    mock_proc.stdout.readline.return_value = b''
    mock_proc.stdout.__iter__.return_value = [b"Iniciando pg_basebackup...", b"Progresso: 100%"]
    
    mock_proc.stderr = MagicMock()
    mock_proc.stderr.readline.return_value = b''
    mock_proc.stderr.__iter__.return_value = []
    
    mock_popen.return_value = mock_proc

    backup_dir = os.path.join(app.instance_path, 'logs', 'temp_backups')
    os.makedirs(backup_dir, exist_ok=True)

    # Cria backup pendente preenchendo todos os atributos necessários
    backup_entry = Backup(
        task_id="task-backup-physical-123",
        server_id=setup_server.id,
        database_name="ALL",
        filename="server_teste_FULL_CLUSTER_20260710",
        backup_format="tar",
        mode="physical",
        status="Pending",
        log_file="server_teste_FULL_CLUSTER_20260710.log",
        destination_path=backup_dir
    )
    session.add(backup_entry)
    session.commit()

    # Executa a Celery task de forma síncrona usando argumentos posicionais corretos
    perform_backup.run(
        backup_entry.task_id,            # task_id
        setup_server.id,                 # server_id
        "ALL",                           # db_name
        backup_entry.destination_path,   # backup_destination_path
        None,                            # schedule_id
        app.root_path,                   # root_path
        1,                               # parallelism
        "15.0",                          # server_version_passed
        None,                            # cloud_storage_id
        app.instance_path,               # instance_path
        False,                           # encryption_enabled
        "physical",                      # mode
        False,                           # verify_backup
        "none",                          # compression
        False                            # deduplication_enabled
    )

    # Recupera o registro usando uma nova query para evitar problemas de sessão expirada
    updated_backup = session.query(Backup).filter_by(task_id="task-backup-physical-123").first()
    assert updated_backup.status == 'Success'
    assert mock_popen.called
    
    # Verifica se chamou o pg_basebackup no comando
    cmd_args = mock_popen.call_args[0][0]
    assert any('pg_basebackup' in arg for arg in cmd_args)

@patch('app.tasks.restore.tarfile.open')
@patch('app.tasks.restore.os.path.exists')
def test_execute_restore_task_logic(mock_exists, mock_tarfile, app, session, setup_server):
    """Simula a execução do Celery perform_restore em modo físico (PITR/pg_basebackup)."""
    # Garante que os arquivos base.tar e pg_wal.tar simulados 'existem' para o validador do restore físico
    mock_exists.side_effect = lambda path: True
    mock_tar = MagicMock()
    mock_tarfile.return_value.__enter__.return_value = mock_tar

    backup_dir = os.path.join(app.instance_path, 'logs', 'temp_backups')
    os.makedirs(backup_dir, exist_ok=True)

    # Cria o registro do backup e restore correspondentes
    backup_entry = Backup(
        id=999,
        task_id="task-backup-physical-123",
        server_id=setup_server.id,
        database_name="ALL",
        filename="server_teste_FULL_CLUSTER_20260710",
        backup_format="tar",
        mode="physical",
        status="Success",
        destination_path=backup_dir
    )
    session.add(backup_entry)
    
    restore_entry = Restore(
        task_id="task-restore-physical-456",
        backup_id=backup_entry.id,
        server_id=setup_server.id,
        new_db_name="restore_teste_db",
        status="Pending",
        destination_path=os.path.join(app.instance_path, 'logs', 'restores'),
        source_filename="server_teste_FULL_CLUSTER_20260710"
    )
    session.add(restore_entry)
    session.commit()

    # Executa o restore físico simulado de forma síncrona
    perform_restore.run(
        restore_entry.task_id,
        setup_server.id,
        "restore_teste_db",
        "postgres",
        os.path.join(backup_entry.destination_path, backup_entry.filename),
        app.instance_path,
        app.root_path,
        1,
        None,
        'promote',
        False,
        None,
        None,
        None,
        "clean"
    )

    # Recupera o registro atualizado usando uma nova query para evitar problemas de persistência de sessão
    updated_restore = session.query(Restore).filter_by(task_id="task-restore-physical-456").first()
    
    # O restore deve ser bem sucedido e ter o status correspondente
    assert updated_restore.status == 'Success'
    assert updated_restore.percentage == 100

def test_incremental_backup_chain_resolution(session, setup_server):
    """Valida que get_physical_backup_chain resolve a cadeia na ordem correta."""
    import datetime
    from app.tasks.restore import get_physical_backup_chain
    
    # 1. Cria backups no banco
    b_full = Backup(
        id=1001,
        server_id=setup_server.id,
        database_name="ALL",
        filename="backup_full",
        backup_format="tar",
        mode="physical",
        backup_type="full",
        status="Success",
        created_at=datetime.datetime(2026, 7, 10, 12, 0, 0)
    )
    b_diff = Backup(
        id=1002,
        server_id=setup_server.id,
        database_name="ALL",
        filename="backup_diff",
        backup_format="tar",
        mode="physical",
        backup_type="diff",
        status="Success",
        created_at=datetime.datetime(2026, 7, 11, 12, 0, 0)
    )
    b_incr1 = Backup(
        id=1003,
        server_id=setup_server.id,
        database_name="ALL",
        filename="backup_incr1",
        backup_format="tar",
        mode="physical",
        backup_type="incr",
        status="Success",
        created_at=datetime.datetime(2026, 7, 12, 12, 0, 0)
    )
    b_incr2 = Backup(
        id=1004,
        server_id=setup_server.id,
        database_name="ALL",
        filename="backup_incr2",
        backup_format="tar",
        mode="physical",
        backup_type="incr",
        status="Success",
        created_at=datetime.datetime(2026, 7, 13, 12, 0, 0)
    )
    
    session.add_all([b_full, b_diff, b_incr1, b_incr2])
    session.commit()
    
    # 2. Testa a resolução para b_incr2 (deve retornar [b_full, b_diff, b_incr1, b_incr2])
    chain = get_physical_backup_chain(b_incr2)
    assert len(chain) == 4
    assert chain[0].id == 1001
    assert chain[1].id == 1002
    assert chain[2].id == 1003
    assert chain[3].id == 1004
