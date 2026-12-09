from abc import ABC, abstractmethod

class BackupStrategy(ABC):
    @abstractmethod
    def perform_backup(self, server, db_name, backup_filepath, log_callback, **kwargs):
        """Executa o backup e escreve no log_callback."""
        pass

    def post_backup_success(self, server, db_name, backup_filepath, log_callback, **kwargs):
        """Executado após o backup (incluindo compressão/upload) ser finalizado com sucesso."""
        pass