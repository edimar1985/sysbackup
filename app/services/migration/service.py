import os
import time
import urllib.parse
from uuid import uuid4
from app.models import db, Server, Migration
from .strategy import HeterogeneousMigrationStrategy


def _get_sqlalchemy_uri(server, db_name):
    """Gera URI de conexão SQLAlchemy baseada no tipo de servidor."""
    db_type = str(getattr(server, 'db_type', 'postgres') or 'postgres').lower().strip()
    user = urllib.parse.quote_plus(str(server.username or ''))
    pwd = urllib.parse.quote_plus(str(server.get_password() or ''))
    host = str(server.host or '').strip()
    
    if db_type in ['sqlserver', 'mssql', 'tsql']:
        port = server.port or 1433
        return f"mssql+pyodbc://{user}:{pwd}@{host}:{port}/{db_name}?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes&Encrypt=Optional"
    elif db_type in ['mysql', 'mariadb']:
        port = server.port or 3306
        return f"mysql+pymysql://{user}:{pwd}@{host}:{port}/{db_name}"
    else:
        port = int(server.port or 5432)
        return f"postgresql+psycopg://{user}:{pwd}@{host}:{port}/{db_name}"


def run_migration_task(app, source_server_id, source_db, dest_server_id, new_db_name, new_db_owner, share_path, source_version=None, dest_version=None, parallelism=1, masking_enabled=False, backup_filename=None, schemas=None, **kwargs):
    task_id = str(uuid4())
    
    migration = Migration(
        task_id=task_id,
        source_server_id=source_server_id,
        source_database_name=source_db,
        destination_server_id=dest_server_id,
        new_db_name=new_db_name,
        new_db_owner=new_db_owner,
        backup_share_path=share_path,
        schemas=schemas,
        backup_filename=backup_filename
    )
    db.session.add(migration)
    db.session.commit()

    if masking_enabled:
        dest_version = f"{dest_version or ''}|MASKING"

    # Dispara a tarefa do Celery para Clone (Move DB Clássico)
    from app.tasks import perform_migration
    perform_migration.apply_async(
        args=[task_id, app.instance_path, app.root_path, parallelism, source_version, dest_version],
        kwargs=dict(backup_filename=backup_filename),
        task_id=task_id,
        queue='queue_logical'
    )

    return migration


def run_data_migration_task(app, source_server_id, source_db, dest_server_id, new_db_name, source_schema=None, dest_schema=None, selected_tables=None, convert_empty_to_null=False, truncate_dest=False, column_mapping=None, ignore_duplicates=False, ai_type_mapping=None):
    """Inicia uma tarefa de migração de dados heterogênea."""
    task_id = str(uuid4())
    
    # Cria registro de migração
    migration = Migration(
        task_id=task_id,
        source_server_id=source_server_id,
        source_database_name=source_db,
        destination_server_id=dest_server_id,
        new_db_name=new_db_name,
        new_db_owner='postgres', # Default owner
        backup_share_path='data_migration',
        status='Pending',
        schemas=source_schema # Armazena o schema selecionado para referência
    )
    db.session.add(migration)
    db.session.commit()

    # Dispara a tarefa do Celery
    from app.tasks import perform_data_migration
    perform_data_migration.apply_async(
        args=[task_id, source_server_id, source_db, dest_server_id, new_db_name,
              app.instance_path, app.root_path, source_schema, dest_schema,
              selected_tables, convert_empty_to_null, truncate_dest,
              column_mapping, ignore_duplicates, ai_type_mapping],
        task_id=task_id,
        queue='queue_logical'
    )

    return migration


def analyze_migration_schema_service(source_server_id, source_db_name, source_schema=None):
    """Serviço wrapper para analisar o schema."""
    source_server = Server.query.get(source_server_id)
    if not source_server: raise Exception("Servidor não encontrado")
    
    src_uri = _get_sqlalchemy_uri(source_server, source_db_name)
    # Destino dummy (SQLite in-memory) apenas para inicializar a engine de destino requerida pelo __init__
    # A análise de tipos usa o dialeto postgresql explicitamente, não a engine de destino
    dest_uri = "sqlite:///:memory:" 
    
    strategy = HeterogeneousMigrationStrategy(src_uri, dest_uri)
    return strategy.analyze_structure(schema=source_schema)


def analyze_table_ai_service(source_server_id, source_db_name, table_name, schema_name=None):
    """Serviço wrapper para análise detalhada de tabela com IA."""
    source_server = Server.query.get(source_server_id)
    if not source_server: raise Exception("Servidor não encontrado")
    
    src_uri = _get_sqlalchemy_uri(source_server, source_db_name)
    dest_uri = "sqlite:///:memory:" # Dummy
    
    strategy = HeterogeneousMigrationStrategy(src_uri, dest_uri)
    return strategy.analyze_table_with_ai(table_name, schema=schema_name)


def validate_ai_mapping_service(source_server_id, source_db, dest_server_id, dest_db, ai_type_mapping):
    """Serviço wrapper para validar tipos sugeridos pela IA."""
    source_server = Server.query.get(source_server_id)
    dest_server = Server.query.get(dest_server_id)
    
    if not source_server or not dest_server:
        raise Exception("Servidores não encontrados.")
        
    src_uri = _get_sqlalchemy_uri(source_server, source_db)
    dest_uri = _get_sqlalchemy_uri(dest_server, dest_db)
    
    strategy = HeterogeneousMigrationStrategy(src_uri, dest_uri)
    return strategy.validate_ai_types(ai_type_mapping)
