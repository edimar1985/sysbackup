import os
import subprocess
import shutil
from flask import current_app

try:
    import pymongo
except ImportError:
    pymongo = None

from app.models import db, BackupDetail
from app.services import update_log, ResticService
from .base import BackupStrategy

class MongoBackupStrategy(BackupStrategy):
    def perform_backup(self, server, db_name, backup_filepath, log_callback, **kwargs):
        new_backup = kwargs.get('new_backup')
        deduplication_enabled = kwargs.get('deduplication_enabled', False)
        
        log_callback(f"Iniciando backup MongoDB (NoSQL) para a base '{db_name}'...")
        
        mongodump_bin = shutil.which('mongodump')
        if not mongodump_bin:
            raise Exception("Executável 'mongodump' não foi encontrado no ambiente. Instale o pacote mongodb-database-tools.")

        # --- ESTATÍSTICAS PRÉ-BACKUP (COLEÇÕES E DOCUMENTOS) ---
        if new_backup:
            try:
                if not pymongo:
                    log_callback("Aviso: Biblioteca 'pymongo' não instalada. Estatísticas detalhadas de coleções indisponíveis.")
                else:
                    log_callback("\n--- ESTATÍSTICAS PRÉ-BACKUP (MONGODB) ---")
                    client = pymongo.MongoClient(
                        host=server.host,
                        port=int(server.port or 27017),
                        username=server.username,
                        password=server.get_password(),
                        authSource='admin',
                        serverSelectionTimeoutMS=5000
                    )
                    try:
                        mongo_db = client[db_name]
                        collections = mongo_db.list_collection_names()
                        total_docs = 0
                        total_size = 0
                        
                        for coll_name in collections:
                            try:
                                coll_stats = mongo_db.command("collStats", coll_name)
                                doc_count = coll_stats.get('count', 0)
                                size_bytes = coll_stats.get('size', 0)
                            except Exception:
                                doc_count = mongo_db[coll_name].count_documents({})
                                size_bytes = 0
                            
                            total_docs += doc_count
                            total_size += size_bytes
                            
                            detail = BackupDetail(
                                backup_id=new_backup.id,
                                table_name=coll_name, # Coleção mapeada como tabela para consistência na UI
                                row_count=doc_count,
                                table_size_bytes=size_bytes
                            )
                            db.session.add(detail)
                            
                            size_mb = size_bytes / (1024 * 1024)
                            log_callback(f"Coleção: {coll_name} | Documentos: {doc_count} | Tamanho: {size_mb:.2f} MB")
                        
                        db.session.commit()
                        log_callback(f"Total de Coleções: {len(collections)}")
                        log_callback(f"Total de Documentos: {total_docs}")
                        log_callback(f"Tamanho Total Estimado: {total_size / (1024 * 1024):.2f} MB\n")
                    finally:
                        client.close()
            except Exception as stats_err:
                log_callback(f"Aviso ao obter estatísticas do MongoDB: {stats_err}\n")

        # Garante extensão correta
        real_output_path = backup_filepath
        if os.path.isdir(backup_filepath):
            real_output_path = os.path.join(backup_filepath, f"{db_name}.archive.gz")
        elif not real_output_path.endswith(('.gz', '.archive')):
            real_output_path += '.archive.gz'

        cmd = [
            mongodump_bin,
            f'--host={server.host}',
            f'--port={server.port or 27017}',
            f'--db={db_name}',
            f'--archive={real_output_path}',
            '--gzip'
        ]

        if server.username:
            cmd.append(f'--username={server.username}')
            cmd.append(f'--password={server.get_password()}')
            cmd.append('--authenticationDatabase=admin')

        log_callback(f"Executando comando: {' '.join(cmd)}")
        
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise Exception(f"mongodump falhou (Código {proc.returncode}): {proc.stderr}")

        log_callback(f"Backup do MongoDB concluído com sucesso. Gerado: {os.path.basename(real_output_path)}")
        return real_output_path


class MongoRestoreStrategy:
    def perform_restore(self, server, backup_filepath, target_db_name, log_callback, **kwargs):
        log_callback(f"Iniciando restore do MongoDB para a base '{target_db_name}'...")
        
        mongorestore_bin = shutil.which('mongorestore')
        if not mongorestore_bin:
            raise Exception("Executável 'mongorestore' não encontrado no ambiente.")

        if not os.path.exists(backup_filepath):
            raise Exception(f"Arquivo de backup do MongoDB '{backup_filepath}' não encontrado.")

        cmd = [
            mongorestore_bin,
            f'--host={server.host}',
            f'--port={server.port or 27017}',
            f'--nsInclude={target_db_name}.*',
            f'--archive={backup_filepath}',
            '--gzip',
            '--drop'
        ]

        if server.username:
            cmd.append(f'--username={server.username}')
            cmd.append(f'--password={server.get_password()}')
            cmd.append('--authenticationDatabase=admin')

        log_callback(f"Executando comando de restore: {' '.join(cmd)}")
        
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise Exception(f"mongorestore falhou (Código {proc.returncode}): {proc.stderr}")

        log_callback(f"Restore do MongoDB na base '{target_db_name}' concluído com sucesso!")
        return True
