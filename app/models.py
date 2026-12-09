from flask import current_app
from flask_sqlalchemy import SQLAlchemy
from uuid import uuid4
from cryptography.fernet import Fernet
import datetime
from werkzeug.security import generate_password_hash, check_password_hash
from flask_login import UserMixin
import json

db = SQLAlchemy()

class Permission:
    VIEW = 1
    EXECUTE_BACKUP = 2
    EXECUTE_RESTORE = 4
    EXECUTE_MIGRATION = 8
    MANAGE_SCHEDULES = 16
    MANAGE_SERVERS = 32
    ADMIN = 128

roles_users = db.Table('roles_users',
    db.Column('user_id', db.Integer, db.ForeignKey('users.id')),
    db.Column('role_id', db.Integer, db.ForeignKey('roles.id'))
)

user_servers = db.Table('user_servers',
    db.Column('user_id', db.Integer, db.ForeignKey('users.id'), primary_key=True),
    db.Column('server_id', db.String(36), db.ForeignKey('servers.id'), primary_key=True)
)

user_schedules = db.Table('user_schedules',
    db.Column('user_id', db.Integer, db.ForeignKey('users.id'), primary_key=True),
    db.Column('schedule_id', db.Integer, db.ForeignKey('schedules.id'), primary_key=True)
)

class Role(db.Model):
    __tablename__ = 'roles'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), unique=True)
    default = db.Column(db.Boolean, default=False, index=True)
    permissions = db.Column(db.Integer)
    users = db.relationship('User', secondary=roles_users, back_populates='roles')

    def __init__(self, **kwargs):
        super(Role, self).__init__(**kwargs)
        if self.permissions is None:
            self.permissions = 0

class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), index=True, unique=True)
    password_hash = db.Column(db.String(256))
    ldap_dn = db.Column(db.String(256), nullable=True, index=True)
    roles = db.relationship('Role', secondary=roles_users, back_populates='users', lazy='dynamic')
    accessible_servers = db.relationship('Server', secondary=user_servers, back_populates='authorized_users', lazy='dynamic')
    accessible_schedules = db.relationship('Schedule', secondary=user_schedules, back_populates='authorized_users', lazy='dynamic')

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)

    def can(self, perm):
        # Soma as permissões de todos os papéis do usuário
        user_permissions = sum(role.permissions for role in self.roles)
        return (user_permissions & perm) == perm

    @property
    def is_administrator(self):
        return self.can(Permission.ADMIN)

class Server(db.Model):
    __tablename__ = 'servers'
    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid4()))
    name = db.Column(db.String(100), nullable=False)
    host = db.Column(db.String(100), nullable=False)
    port = db.Column(db.Integer, nullable=False, default=5432)
    version = db.Column(db.String(255), nullable=True) # Ex: "14.5", "16.1"
    username = db.Column(db.String(100), nullable=False)
    password_encrypted = db.Column(db.String(256), nullable=False)
    ssh_user = db.Column(db.String(100), nullable=True)
    ssh_port = db.Column(db.Integer, default=22)
    ssh_password_encrypted = db.Column(db.String(256), nullable=True)
    ssh_key_encrypted = db.Column(db.Text, nullable=True) # Chave Privada SSH
    remote_path = db.Column(db.String(256), nullable=True) # Caminho do PGDATA no servidor remoto
    wal_restore_command = db.Column(db.String(512), nullable=True) # Comando para recuperar WALs arquivados
    wal_archive_path = db.Column(db.String(256), nullable=True) # Caminho local no servidor onde WALs são arquivados
    environment = db.Column(db.String(50), nullable=False, default='Production') # Production, Development
    db_type = db.Column(db.String(20), nullable=False, default='postgres') # postgres, sqlserver
    masking_policy_id = db.Column(db.Integer, db.ForeignKey('masking_policies.id'), nullable=True)
    use_agent = db.Column(db.Boolean, default=False)
    agent_url = db.Column(db.String(256), nullable=True) # Ex: http://192.168.1.50:5001
    agent_token_encrypted = db.Column(db.String(256), nullable=True)
    hardware_specs = db.Column(db.Text, nullable=True)
    backups = db.relationship('Backup', backref='server', lazy=True, cascade="all, delete-orphan")
    authorized_users = db.relationship('User', secondary=user_servers, back_populates='accessible_servers', lazy='dynamic')
    schedules = db.relationship('Schedule', backref='server', lazy=True, cascade="all, delete-orphan")

    def set_password(self, password):
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        self.password_encrypted = fernet.encrypt(password.encode()).decode()

    def get_password(self):
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        return fernet.decrypt(self.password_encrypted.encode()).decode()

    def set_ssh_password(self, password):
        if not password: return
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        self.ssh_password_encrypted = fernet.encrypt(password.encode()).decode()

    def get_ssh_password(self):
        if not self.ssh_password_encrypted: return None
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        return fernet.decrypt(self.ssh_password_encrypted.encode()).decode()

    def set_ssh_key(self, key_content):
        if not key_content: return
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        self.ssh_key_encrypted = fernet.encrypt(key_content.encode()).decode()

    def get_ssh_key(self):
        if not self.ssh_key_encrypted: return None
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        return fernet.decrypt(self.ssh_key_encrypted.encode()).decode()

    def set_agent_token(self, token):
        if not token: return
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        self.agent_token_encrypted = fernet.encrypt(token.encode()).decode()

    def get_agent_token(self):
        if not self.agent_token_encrypted: return None
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        return fernet.decrypt(self.agent_token_encrypted.encode()).decode()

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'host': self.host,
            'port': self.port,
            'user': self.username,
            'version': self.version,
            'ssh_user': self.ssh_user,
            'has_ssh_key': bool(self.ssh_key_encrypted),
            'remote_path': self.remote_path,
            'wal_restore_command': self.wal_restore_command,
            'wal_archive_path': self.wal_archive_path,
            'environment': self.environment,
            'masking_policy_id': self.masking_policy_id,
            'use_agent': self.use_agent,
            'agent_url': self.agent_url,
            'db_type': self.db_type,
            'environment': self._get_display_environment(),
            'display_environment': self._get_display_environment()
        }

    def _get_display_environment(self):
        """Normaliza o nome do ambiente para exibição no frontend."""
        env_lower = (self.environment or '').strip().lower()
        if env_lower in ['production', 'prd', 'pr', 'produção', 'prod']:
            return 'PRD'
        elif env_lower in ['development', 'dev', 'desenvolvimento', 'desen']:
            return 'DEV'
        elif env_lower in ['preprd', 'pre-prod', 'pré-produção', 'preproduction', 'pre-produção']:
            return 'PREPRD'
        return self.environment # Retorna o original se não houver mapeamento


class CloudStorage(db.Model):
    __tablename__ = 'cloud_storages'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    provider = db.Column(db.String(50), nullable=False) # AWS, AZURE, GOOGLE, MINIO, HUAWEI
    bucket_name = db.Column(db.String(256), nullable=False)
    region = db.Column(db.String(100), nullable=True)
    endpoint_url = db.Column(db.String(256), nullable=True)
    staging_path = db.Column(db.String(1024), nullable=True) # Diretório local/rede para staging
    access_key = db.Column(db.String(256), nullable=True)
    secret_key_encrypted = db.Column(db.String(512), nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    backups = db.relationship('Backup', backref='cloud_storage', lazy=True)
    schedules = db.relationship('Schedule', backref='cloud_storage', lazy=True)

    def set_secret_key(self, secret_key):
        if not secret_key: return
        key = current_app.config['ENCRYPTION_KEY']
        fernet = Fernet(key)
        self.secret_key_encrypted = fernet.encrypt(secret_key.encode()).decode()

    def get_secret_key(self):
        if not self.secret_key_encrypted: return None
        from app.utils import get_fernet_instance
        fernet = get_fernet_instance()
        return fernet.decrypt(self.secret_key_encrypted.encode()).decode()

    def to_dict(self):
        return {
            'id': self.id,
            'name': str(self.name) if self.name else None,
            'provider': str(self.provider) if self.provider else None,
            'bucket_name': str(self.bucket_name) if self.bucket_name else None,
            'region': str(self.region) if self.region else None,
            'endpoint_url': str(self.endpoint_url) if self.endpoint_url else None,
            'staging_path': str(self.staging_path) if self.staging_path else None,
            'access_key': str(self.access_key) if self.access_key else None,
            'is_active': bool(self.is_active)
        }

    def __repr__(self):
        return f'<CloudStorage {self.name}>'

class Backup(db.Model):
    __tablename__ = 'backups'
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(36), unique=True, nullable=True)
    server_id = db.Column(db.String(36), db.ForeignKey('servers.id'), nullable=False)
    schedule_id = db.Column(db.Integer, db.ForeignKey('schedules.id'), nullable=True)
    schedule_execution_id = db.Column(db.String(36), nullable=True, index=True)
    cloud_storage_id = db.Column(db.Integer, db.ForeignKey('cloud_storages.id'), nullable=True)
    database_name = db.Column(db.String(100), nullable=False)
    filename = db.Column(db.String(256), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow, index=True)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    backup_format = db.Column(db.String(20), nullable=False)
    size_bytes = db.Column(db.BigInteger)
    mode = db.Column(db.String(20), nullable=False, default='logical') # 'logical' ou 'physical'
    compression = db.Column(db.String(10), default='gzip') # gzip, zstd, none
    backup_type = db.Column(db.String(20), nullable=False, default='full') # 'full', 'diff', 'incr'
    status = db.Column(db.String(20), nullable=False, default='Pending', index=True)
    percentage = db.Column(db.Integer, default=0)
    log_file = db.Column(db.String(256))
    destination_path = db.Column(db.String(1024))
    encryption_enabled = db.Column(db.Boolean, default=False)
    checksum = db.Column(db.String(64)) # SHA256
    first_lsn = db.Column(db.String(50))
    last_lsn = db.Column(db.String(50))
    checkpoint_lsn = db.Column(db.String(50))
    database_backup_lsn = db.Column(db.String(50))
    parent_backup_id = db.Column(db.Integer, db.ForeignKey('backups.id', ondelete='SET NULL'), nullable=True)
    parent_backup = db.relationship('Backup', remote_side=[id], backref='child_backups')
    manifest_json = db.Column(db.JSON, nullable=True)
    error_details = db.Column(db.Text)
    details = db.relationship('BackupDetail', backref='backup', lazy=True, cascade="all, delete-orphan")

    @property
    def duration(self):
        if self.started_at and self.finished_at:
            diff = self.finished_at - self.started_at
            if diff.total_seconds() < 0:
                return "0:00:00"
            return str(diff).split('.')[0]
        return None

    @property
    def created_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.created_at)

    @property
    def started_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.started_at)

    @property
    def finished_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.finished_at)

    def to_dict(self):
        from app.utils import get_local_datetime
        local_created = get_local_datetime(self.created_at)
        created_at_str = local_created.strftime('%Y-%m-%d %H:%M:%S') if local_created else (self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None)
        srv_name = '[Servidor Excluído]'
        srv_host = None
        try:
            srv = getattr(self, 'server', None)
            if srv:
                srv_name = srv.name
                srv_host = srv.host
        except BaseException:
            pass

        cs_name = None
        try:
            cs = getattr(self, 'cloud_storage', None)
            if cs:
                cs_name = cs.name
        except BaseException:
            pass

        return {
            'id': self.id,
            'task_id': self.task_id,
            'server_id': self.server_id,
            'server_name': srv_name,
            'server_host': srv_host,
            'database_name': self.database_name,
            'filename': self.filename,
            'created_at': created_at_str,
            'duration': self.duration,
            'backup_format': self.backup_format,
            'mode': self.mode,
            'compression': self.compression,
            'backup_type': self.backup_type,
            'size_mb': f"{(self.size_bytes / (1024*1024)):.2f} MB" if self.size_bytes else "N/A",
            'status': self.status,
            'percentage': self.percentage,
            'log_file': self.log_file,
            'destination_path': self.destination_path,
            'encryption_enabled': self.encryption_enabled,
            'error_details': self.error_details,
            'schedule_id': self.schedule_id,
            'cloud_storage_name': cs_name,
            'first_lsn': self.first_lsn,
            'last_lsn': self.last_lsn,
            'checkpoint_lsn': self.checkpoint_lsn,
            'database_backup_lsn': self.database_backup_lsn,
            'parent_backup_id': self.parent_backup_id,
            'manifest_json': self.manifest_json
        }

    def __repr__(self):
        return f'<Backup {self.filename} ({self.status})>'

class Restore(db.Model):
    __tablename__ = 'restores'
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(36), unique=True, nullable=False)
    backup_id = db.Column(db.Integer, db.ForeignKey('backups.id', ondelete='SET NULL'), nullable=True) # Agora pode ser nulo
    server_id = db.Column(db.String(36), db.ForeignKey('servers.id'), nullable=True)  # Nullable: modo container local não exige servidor
    server = db.relationship('Server')
    source_filename = db.Column(db.String(256), nullable=True) # Nome do arquivo de backup usado
    new_db_name = db.Column(db.String(100), nullable=False)
    db_owner = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), nullable=False, default='Pending')
    percentage = db.Column(db.Integer, default=0)
    log_file = db.Column(db.String(256), nullable=True)
    error_details = db.Column(db.Text)
    destination_path = db.Column(db.String(1024)) # Para saber onde o log está
    
    # Campos para container ephemeral de validação (restore físico)
    ephemeral_container_id = db.Column(db.String(100), nullable=True)
    ephemeral_host = db.Column(db.String(100), nullable=True)
    ephemeral_port = db.Column(db.Integer, nullable=True)
    ephemeral_user = db.Column(db.String(100), nullable=True)
    ephemeral_password = db.Column(db.String(100), nullable=True)

    @property
    def duration(self):
        if self.started_at and self.finished_at:
            diff = self.finished_at - self.started_at
            if diff.total_seconds() < 0:
                return "0:00:00"
            return str(diff).split('.')[0]
        return None

    @property
    def created_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.created_at)

    @property
    def started_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.started_at)

    @property
    def finished_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.finished_at)

    def to_dict(self):
        duration = None
        if self.started_at and self.finished_at:
            duration = str(self.finished_at - self.started_at).split('.')[0]

        backup_fname = self.source_filename
        if not backup_fname and getattr(self, 'backup', None):
            backup_fname = self.backup.filename

        from app.utils import get_local_datetime
        local_created = get_local_datetime(self.created_at)
        created_at_str = local_created.strftime('%Y-%m-%d %H:%M:%S') if local_created else self.created_at.strftime('%Y-%m-%d %H:%M:%S')

        server_obj = self.server
        if not server_obj and self.ephemeral_host:
            from app.models import Server
            server_obj = Server.query.filter_by(host=self.ephemeral_host).first()
        if not server_obj and getattr(self, 'backup', None) and self.backup and self.backup.server:
            server_obj = self.backup.server
        if not server_obj and backup_fname:
            from app.models import Server
            prefix = backup_fname.split('_')[0]
            if prefix:
                server_obj = Server.query.filter(Server.name.ilike(prefix)).first()

        server_name = server_obj.name if server_obj else '[Servidor Excluído]'
        server_host = server_obj.host if server_obj else (self.ephemeral_host or None)

        result = {
            'id': self.id,
            'task_id': self.task_id,
            'server_id': self.server_id or (server_obj.id if server_obj else None),
            'server_name': server_name,
            'server_host': server_host,
            'new_db_name': self.new_db_name,
            'backup_filename': backup_fname, # Mantém a chave 'backup_filename' para consistência com o frontend
            'created_at': created_at_str,
            'duration': duration,
            'status': self.status,
            'percentage': self.percentage,
            'log_file': self.log_file,
            'error_details': self.error_details
        }
        
        # Adiciona credenciais do container ephemeral se disponíveis
        if self.ephemeral_host and self.ephemeral_port:
            result['ephemeral'] = {
                'host': self.ephemeral_host,
                'port': self.ephemeral_port,
                'user': self.ephemeral_user or 'project_restore',
                'password': self.ephemeral_password,
                'connection_string': f"postgresql://{self.ephemeral_user or 'project_restore'}:{self.ephemeral_password}@{self.ephemeral_host}:{self.ephemeral_port}/postgres"
            }
        
        return result

class Migration(db.Model):
    __tablename__ = 'migrations'
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(36), unique=True, nullable=False)
    
    source_server_id = db.Column(db.String(36), db.ForeignKey('servers.id'), nullable=False)
    source_database_name = db.Column(db.String(100), nullable=False)
    
    destination_server_id = db.Column(db.String(36), db.ForeignKey('servers.id'), nullable=False)
    new_db_name = db.Column(db.String(100), nullable=False)
    new_db_owner = db.Column(db.String(100), nullable=False)
    
    backup_share_path = db.Column(db.String(1024), nullable=True)
    schemas = db.Column(db.Text, nullable=True) # Lista de schemas separados por vírgula
    backup_filename = db.Column(db.String(256), nullable=True)
    
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    
    status = db.Column(db.String(20), nullable=False, default='Pending')
    percentage = db.Column(db.Integer, default=0)
    log_file = db.Column(db.String(256), nullable=True)
    log_path = db.Column(db.String(1024))
    error_details = db.Column(db.Text)

    source_server = db.relationship('Server', foreign_keys=[source_server_id])
    destination_server = db.relationship('Server', foreign_keys=[destination_server_id])

    @property
    def duration(self):
        if self.started_at and self.finished_at:
            diff = self.finished_at - self.started_at
            if diff.total_seconds() < 0:
                return "0:00:00"
            return str(diff).split('.')[0]
        return None

    @property
    def created_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.created_at)

    @property
    def started_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.started_at)

    @property
    def finished_at_local(self):
        from app.utils import get_local_datetime
        return get_local_datetime(self.finished_at)

    def to_dict(self):
        from app.utils import get_local_datetime
        local_created = get_local_datetime(self.created_at)
        created_at_str = local_created.strftime('%Y-%m-%d %H:%M:%S') if local_created else self.created_at.strftime('%Y-%m-%d %H:%M:%S')

        local_started = get_local_datetime(self.started_at)
        started_at_str = local_started.strftime('%d/%m/%Y %H:%M:%S') if local_started else None

        local_finished = get_local_datetime(self.finished_at)
        finished_at_str = local_finished.strftime('%d/%m/%Y %H:%M:%S') if local_finished else None

        return {
            'id': self.id,
            'task_id': self.task_id,
            'created_at': created_at_str,
            'started_at': started_at_str,
            'finished_at': finished_at_str,
            'source_server_id': self.source_server_id,
            'source_server_name': self.source_server.name if self.source_server else '[Excluído]',
            'source_server_host': self.source_server.host if self.source_server else None,
            'source_database_name': self.source_database_name,
            'destination_server_id': self.destination_server_id,
            'destination_server_name': self.destination_server.name if self.destination_server else '[Excluído]',
            'destination_server_host': self.destination_server.host if self.destination_server else None,
            'new_db_name': self.new_db_name,
            'status': self.status,
            'duration': self.duration,
            'log_file': self.log_file,
            'schemas': self.schemas
        }

class TableExport(db.Model):
    __tablename__ = 'table_exports'
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(36), unique=True, nullable=False)
    server_id = db.Column(db.String(36), db.ForeignKey('servers.id'), nullable=False)
    server = db.relationship('Server')
    database_name = db.Column(db.String(100), nullable=False)
    schema_name = db.Column(db.String(100), nullable=False, default='public')
    table_name = db.Column(db.String(256), nullable=False)
    export_format = db.Column(db.String(10), nullable=False) # csv, txt, sql
    filename = db.Column(db.String(256), nullable=False)
    destination_path = db.Column(db.String(1024))
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default='Pending')
    error_details = db.Column(db.Text)

    @property
    def duration(self):
        if self.started_at and self.finished_at:
            diff = self.finished_at - self.started_at
            if diff.total_seconds() < 0:
                return "0:00:00"
            return str(diff).split('.')[0]
        return None

    def to_dict(self):
        created_str = self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else ''
        return {
            'id': self.id,
            'task_id': self.task_id,
            'server_name': self.server.name if self.server else '[Excluído]',
            'database_name': self.database_name,
            'schema_name': self.schema_name,
            'table_name': self.table_name,
            'export_format': self.export_format,
            'filename': self.filename,
            'destination_path': self.destination_path,
            'created_at': created_str,
            'duration': self.duration,
            'status': self.status,
            'error_details': self.error_details
        }

def ensure_table_exports_table():
    """Garante que a tabela table_exports existe no banco de metadados."""
    try:
        TableExport.__table__.create(db.engine, checkfirst=True)
    except Exception:
        pass

class BackupDetail(db.Model):
    __tablename__ = 'backup_details'
    id = db.Column(db.Integer, primary_key=True)
    backup_id = db.Column(db.Integer, db.ForeignKey('backups.id'), nullable=False)
    table_name = db.Column(db.String(256), nullable=False)
    row_count = db.Column(db.BigInteger)
    table_size_bytes = db.Column(db.BigInteger)

class Log(db.Model):
    __tablename__ = 'logs'
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(36), nullable=False)
    timestamp = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    level = db.Column(db.String(20), nullable=False)
    message = db.Column(db.Text, nullable=False)

class Schedule(db.Model):
    __tablename__ = 'schedules'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    server_id = db.Column(db.String(36), db.ForeignKey('servers.id'), nullable=False)
    database_names = db.Column(db.Text, nullable=False)  # Comma-separated list or __ALL__
    frequency = db.Column(db.String(20), nullable=True)  # 'weekly', 'monthly'
    day_of_week = db.Column(db.String(30), nullable=True) # Comma-separated for weekly frequency
    day_of_month = db.Column(db.Integer, nullable=True) # Day of the month for monthly frequency
    execute_time = db.Column(db.Time, nullable=True)
    cron_expression = db.Column(db.String(100), nullable=True)
    next_run = db.Column(db.DateTime, nullable=True)
    server_version = db.Column(db.String(50), nullable=True) # Versão específica para este job
    mode = db.Column(db.String(20), nullable=False, default='logical') # 'logical' ou 'physical'
    compression = db.Column(db.String(10), default='gzip') # gzip, zstd, none
    backup_type = db.Column(db.String(20), nullable=False, default='full') # 'full', 'diff', 'incr'
    parallelism = db.Column(db.Integer, nullable=False, default=1)
    pg_cpu_limit_percent = db.Column(db.Integer, nullable=True)
    retention_days = db.Column(db.Integer, nullable=True, default=30) # Dias para manter os backups
    keep_daily = db.Column(db.Integer, default=7)   # GFS: Quantos backups diários manter
    keep_weekly = db.Column(db.Integer, default=4)  # GFS: Quantos backups semanais manter
    keep_monthly = db.Column(db.Integer, default=12) # GFS: Quantos backups mensais manter
    keep_yearly = db.Column(db.Integer, default=0)   # GFS: Quantos backups anuais manter
    immutable_days = db.Column(db.Integer, default=0) # Object Lock / Immutability (Dias)
    full_backup_day = db.Column(db.Integer, nullable=True) # Dia da semana para Full no modo Smart (0=Seg, 6=Dom)
    log_backup_interval_minutes = db.Column(db.Integer, nullable=True) # Intervalo em minutos para backup de Log
    cloud_storage_id = db.Column(db.Integer, db.ForeignKey('cloud_storages.id'), nullable=True)
    encryption_enabled = db.Column(db.Boolean, default=False)
    deduplication_enabled = db.Column(db.Boolean, default=False)
    destination_path = db.Column(db.String(1024), nullable=False, default='schedules')
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    backups = db.relationship('Backup', backref='schedule', lazy='dynamic')
    authorized_users = db.relationship('User', secondary=user_schedules, back_populates='accessible_schedules', lazy='dynamic')

    @property
    def last_execution_duration(self):
        # Busca a última execução do agendamento e soma a duração de todos os backups
        # pertencentes a essa mesma execução. Usa schedule_execution_id quando disponível.
        last_backup = self.backups.order_by(Backup.created_at.desc()).first()
        if not last_backup:
            return None

        if last_backup.schedule_execution_id:
            group_backups = self.backups.filter(Backup.schedule_execution_id == last_backup.schedule_execution_id).all()
        else:
            group_backups = [last_backup]

        total_seconds = 0
        for backup in group_backups:
            if backup.started_at and backup.finished_at:
                diff = backup.finished_at - backup.started_at
                if diff.total_seconds() > 0:
                    total_seconds += int(diff.total_seconds())

        if total_seconds <= 0:
            return None

        return str(datetime.timedelta(seconds=total_seconds))

    @property
    def latest_backup(self):
        # Propriedade para buscar o último backup de forma explícita e eficiente.
        return self.backups.order_by(Backup.created_at.desc()).first()

    @property
    def last_running_task_id(self):
        # Busca o backup mais recente em execução associado a este agendamento
        running_backup = self.backups.filter(Backup.status.in_(['Running', 'Pending'])).order_by(Backup.created_at.desc()).first()
        if running_backup:
            return running_backup.task_id
        return None
        
    @property
    def last_execution_status(self):
        last_backup = self.backups.order_by(Backup.created_at.desc()).first()
        if last_backup:
            return last_backup.status
        return None

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'server_id': self.server_id,
            'server_name': self.server.name if self.server else '[Servidor Excluído]',
            'server_host': self.server.host if self.server else None,
            'database_names': self.database_names,
            'frequency': self.frequency.capitalize() if self.frequency else 'Não Definida',
            'day_of_week': self.day_of_week,
            'day_of_month': self.day_of_month,
            'execute_time': self.execute_time.strftime('%H:%M') if (self.execute_time and hasattr(self.execute_time, 'strftime')) else 'N/A',
            'cron_expression': None,
            'next_run': None,
            'server_version': self.server_version,
            'mode': self.mode,
            'compression': self.compression,
            'backup_type': self.backup_type,
            'parallelism': self.parallelism,
            'pg_cpu_limit_percent': self.pg_cpu_limit_percent,
            'retention_days': self.retention_days,
            'keep_daily': self.keep_daily,
            'keep_weekly': self.keep_weekly,
            'keep_monthly': self.keep_monthly,
            'keep_yearly': self.keep_yearly,
            'immutable_days': self.immutable_days,
            'full_backup_day': self.full_backup_day,
            'log_backup_interval_minutes': self.log_backup_interval_minutes,
            'cloud_storage_id': self.cloud_storage_id,
            'encryption_enabled': self.encryption_enabled,
            'deduplication_enabled': self.deduplication_enabled,
            'destination_path': self.destination_path,
            'is_active': self.is_active,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'last_duration': self.last_execution_duration,
            'last_running_task_id': self.last_running_task_id,
            'last_execution_status': self.last_execution_status,
            'latest_backup_id': self.latest_backup.id if self.latest_backup else None
        }

class AuditLog(db.Model):
    __tablename__ = 'audit_logs'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    user = db.relationship('User')
    action = db.Column(db.String(100), nullable=False)
    target_type = db.Column(db.String(50))
    target_id = db.Column(db.String(100)) # String to accommodate UUIDs from Server
    details = db.Column(db.JSON)
    timestamp = db.Column(db.DateTime, default=datetime.datetime.utcnow, index=True)

    def to_dict(self):
        return {
            'id': self.id,
            'username': self.user.username if self.user else 'Sistema',
            'action': self.action,
            'details': self.details,
            'timestamp': self.timestamp.strftime('%Y-%m-%d %H:%M:%S')
        }

class MaskingPolicy(db.Model):
    __tablename__ = 'masking_policies'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    servers = db.relationship('Server', backref='masking_policy', lazy=True)
    rules = db.relationship('MaskingRule', backref='policy', lazy=True, cascade="all, delete-orphan")

    def to_dict(self):
        # Reconstrói o formato JSON esperado pelo frontend a partir das linhas do banco
        rules_map = {}
        for rule in self.rules:
            if rule.table_name not in rules_map:
                rules_map[rule.table_name] = []
            
            r_dict = {'name': rule.column_name, 'method': rule.method}
            if rule.params:
                try:
                    r_dict.update(json.loads(rule.params))
                except: pass
            rules_map[rule.table_name].append(r_dict)
        
        formatted_policies = [{'table': t, 'columns': c} for t, c in rules_map.items()]

        return {
            'id': self.id,
            'name': self.name,
            'rules': json.dumps({'masking_policies': formatted_policies}),
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S')
        }

class MaskingRule(db.Model):
    __tablename__ = 'masking_rules'
    id = db.Column(db.Integer, primary_key=True)
    policy_id = db.Column(db.Integer, db.ForeignKey('masking_policies.id'), nullable=False)
    table_name = db.Column(db.String(100), nullable=False)
    column_name = db.Column(db.String(100), nullable=False)
    method = db.Column(db.String(50), nullable=False)
    params = db.Column(db.Text) # Armazena parâmetros extras (ex: value, pattern) como JSON

class SandboxTest(db.Model):
    __tablename__ = 'sandbox_tests'
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(36), unique=True, nullable=False)
    backup_id = db.Column(db.Integer, db.ForeignKey('backups.id'), nullable=False)
    backup = db.relationship('Backup')
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    finished_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default='Running') # Running, Success, Failed
    log_file = db.Column(db.String(256))
    details = db.Column(db.Text) # JSON ou Texto com o relatório de validação

    @property
    def duration(self):
        if self.created_at and self.finished_at:
            diff = self.finished_at - self.created_at
            return str(diff).split('.')[0]
        return None

    def to_dict(self):
        return {
            'id': self.id,
            'task_id': self.task_id,
            'backup_filename': self.backup.filename if self.backup else 'N/A',
            'server_name': self.backup.server.name if self.backup and self.backup.server else 'N/A',
            'database_name': self.backup.database_name if self.backup else 'N/A',
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'finished_at': self.finished_at.strftime('%Y-%m-%d %H:%M:%S') if self.finished_at else None,
            'duration': self.duration,
            'status': self.status,
            'log_file': self.log_file,
            'details': self.details
        }

class BackupExplorer(db.Model):
    __tablename__ = 'backup_explorers'
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(36), unique=True, nullable=False)
    backup_id = db.Column(db.Integer, db.ForeignKey('backups.id'), nullable=False)
    backup = db.relationship('Backup')
    temp_db_name = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    status = db.Column(db.String(20), default='Pending') # Pending, Ready, Failed, Terminated
    error_details = db.Column(db.Text)
    
    # Campos para container efêmero
    container_id = db.Column(db.String(100), nullable=True)
    ephemeral_host = db.Column(db.String(100), nullable=True)
    ephemeral_port = db.Column(db.Integer, nullable=True)
    ephemeral_user = db.Column(db.String(100), nullable=True)
    ephemeral_password = db.Column(db.String(100), nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'backup_filename': self.backup.filename if self.backup else 'N/A',
            'temp_db_name': self.temp_db_name,
            'status': self.status,
            'expires_at': self.expires_at.strftime('%Y-%m-%d %H:%M:%S'),
            'server_name': self.backup.server.name if self.backup and self.backup.server else 'N/A'
        }

class LdapGroupMapping(db.Model):
    __tablename__ = 'ldap_group_mappings'
    id = db.Column(db.Integer, primary_key=True)
    ldap_group_dn = db.Column(db.String(256), nullable=False, unique=True)
    role_id = db.Column(db.Integer, db.ForeignKey('roles.id'), nullable=False)
    role = db.relationship('Role')

    def to_dict(self):
        return {
            'id': self.id,
            'ldap_group_dn': self.ldap_group_dn,
            'role_name': self.role.name if self.role else 'N/A'
        }

class SystemSetting(db.Model):
    __tablename__ = 'system_settings'
    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.Text, nullable=True)

    def set_value(self, plaintext_value):
        if plaintext_value is None:
            self.value = None
            return
        key = current_app.config['ENCRYPTION_KEY']
        fernet = Fernet(key)
        self.value = fernet.encrypt(str(plaintext_value).encode()).decode()

    def get_value(self):
        if not self.value:
            return None
        key = current_app.config['ENCRYPTION_KEY']
        try:
            fernet = Fernet(key)
            return fernet.decrypt(self.value.encode()).decode()
        except Exception:
            # Se a chave mudou, retorna None para indicar que o dado está inacessível
            return None

    def __repr__(self):
        return f'<SystemSetting {self.key}>'

class ServerSpecsHistory(db.Model):
    __tablename__ = 'server_specs_history'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    server_id = db.Column(db.String(36), db.ForeignKey('servers.id', ondelete='CASCADE'), nullable=False)
    timestamp = db.Column(db.DateTime, nullable=False, default=datetime.datetime.utcnow)
    specs = db.Column(db.Text, nullable=False) # JSON containing comprehensive specifications
    
    server = db.relationship('Server', backref=db.backref('specs_history', lazy=True, cascade="all, delete-orphan"))
