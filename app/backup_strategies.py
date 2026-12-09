
class BackupStrategyFactory:
    @staticmethod
    def get_strategy(db_type):
        if db_type == 'sqlserver':
            from .sqlserver import SQLServerBackupStrategy
            return SQLServerBackupStrategy()
        elif db_type in ['mysql', 'mariadb']:
            from .mysql import MySQLBackupStrategy
            return MySQLBackupStrategy()
        elif db_type == 'mongodb':
            from .mongodb import MongoBackupStrategy
            return MongoBackupStrategy()
        from .postgres import PostgresBackupStrategy
        return PostgresBackupStrategy()