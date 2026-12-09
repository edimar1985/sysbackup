import os
import sys
import datetime
from uuid import uuid4

# Ajusta o path do Python para encontrar a app
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from app.models import db, Server, Backup, Restore, Log

def simulate():
    app = create_app()
    with app.app_context():
        # Busca o servidor 'teste' cadastrado
        server = Server.query.filter_by(name='teste').first()
        if not server:
            print("Servidor 'teste' não encontrado no banco. Criando um servidor local fictício...")
            server = Server(
                id=str(uuid4()),
                name="teste",
                db_type="postgres",
                host="127.0.0.1",
                port=5432,
                username="postgres",
                environment="DEV"
            )
            server.set_password("postgres")
            db.session.add(server)
            db.session.commit()
            print(f"Servidor 'teste' criado com ID: {server.id}")

        print(f"Iniciando simulação de Backup Físico para o servidor: {server.name}")

        # 1. Cria a entrada do Backup Físico
        backup_task_id = str(uuid4())
        backup_filename = f"{server.name}_FULL_CLUSTER_{datetime.datetime.utcnow().strftime('%Y%m%d-%H%M%S')}"
        backup_log_filename = f"{backup_filename}.log"
        
        backup_entry = Backup(
            task_id=backup_task_id,
            server_id=server.id,
            database_name="ALL",
            filename=backup_filename,
            backup_format="tar",
            mode="physical",
            compression="gzip",
            backup_type="full",
            status="Success",
            size_bytes=1024 * 1024 * 145, # 145 MB
            log_file=backup_log_filename,
            destination_path="/app/backups/DEV/manual_physical_run",
            created_at=datetime.datetime.utcnow() - datetime.timedelta(minutes=15),
            started_at=datetime.datetime.utcnow() - datetime.timedelta(minutes=15),
            finished_at=datetime.datetime.utcnow() - datetime.timedelta(minutes=14)
        )
        db.session.add(backup_entry)
        db.session.commit()

        # Adiciona logs para o Backup
        backup_logs = [
            "--- INICIANDO BACKUP FÍSICO (POSTGRESQL) ---",
            f"Servidor de origem: {server.host}:{server.port}",
            "Conectando ao banco de dados e verificando permissões de replication...",
            "Iniciando pg_basebackup (modo: stream)...",
            "pg_basebackup: base backup completed",
            "Compactando arquivos base.tar e pg_wal.tar em gzip...",
            "Backup físico gerado com sucesso.",
            f"Arquivo de destino: {backup_entry.destination_path}/{backup_entry.filename}"
        ]
        
        for i, msg in enumerate(backup_logs):
            log_item = Log(
                task_id=backup_task_id,
                timestamp=datetime.datetime.utcnow() - datetime.timedelta(minutes=15) + datetime.timedelta(seconds=i*5),
                level="INFO",
                message=msg
            )
            db.session.add(log_item)
        db.session.commit()

        print(f"Backup físico simulado com sucesso. ID: {backup_entry.id}")

        # 2. Cria a entrada do Restore Físico
        restore_task_id = str(uuid4())
        restore_log_filename = f"restore_restore_teste_db_{datetime.datetime.utcnow().strftime('%Y%m%d-%H%M%S')}.log"
        
        restore_entry = Restore(
            task_id=restore_task_id,
            backup_id=backup_entry.id,
            server_id=server.id,
            new_db_name="restore_teste_db",
            db_owner="postgres",
            status="Success",
            percentage=100,
            log_file=restore_log_filename,
            destination_path=os.path.join(app.instance_path, 'logs', 'restores'),
            created_at=datetime.datetime.utcnow() - datetime.timedelta(minutes=5),
            started_at=datetime.datetime.utcnow() - datetime.timedelta(minutes=5),
            finished_at=datetime.datetime.utcnow() - datetime.timedelta(minutes=4)
        )
        db.session.add(restore_entry)
        db.session.commit()

        # Adiciona logs para o Restore Físico
        restore_logs = [
            "--- INICIANDO RESTORE FÍSICO (PITR) ---",
            f"Backup de origem utilizado: {backup_entry.filename}",
            f"Servidor destino: {server.host}:{server.port}",
            "Criando diretório temporário para extração...",
            "Extraindo base.tar.gz...",
            "Extraindo pg_wal.tar.gz...",
            "Preparando arquivo de configuração postgresql.auto.conf para recovery...",
            "Restore físico e preparação de recovery concluídos com sucesso.",
            "PostgreSQL pronto para iniciar em modo de recuperação (PITR)."
        ]

        for i, msg in enumerate(restore_logs):
            log_item = Log(
                task_id=restore_task_id,
                timestamp=datetime.datetime.utcnow() - datetime.timedelta(minutes=5) + datetime.timedelta(seconds=i*5),
                level="INFO",
                message=msg
            )
            db.session.add(log_item)
        db.session.commit()

        print(f"Restore físico simulado com sucesso. ID: {restore_entry.id}")
        print("A simulação foi gravada no banco de dados e os registros estão disponíveis na UI.")

if __name__ == '__main__':
    simulate()
