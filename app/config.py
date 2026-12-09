import os
from configparser import ConfigParser
import base64
from sqlalchemy.pool import NullPool

# Remove DATABASE_URL do ambiente para garantir que config.ini seja sempre usado.
# O .env pode conter credenciais incorretas que conflitam com o config.ini.
os.environ.pop('DATABASE_URL', None)

basedir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


def load_conn_string():
    config = ConfigParser()
    config_path = os.path.join(basedir, 'config.ini')
    if not os.path.exists(config_path):
        # If not configured, use a temporary in-memory SQLite database.
        return 'sqlite:///:memory:'
    config.read(config_path)
    if 'postgres' in config and 'conn_string' in config['postgres']:
        conn_string = config['postgres']['conn_string']
        # Se estiver rodando fora do Docker (no Windows host), redireciona host.docker.internal para localhost
        if not os.path.exists('/.dockerenv') and 'host.docker.internal' in conn_string:
            conn_string = conn_string.replace('host.docker.internal', '127.0.0.1')
        # Ensure the connection string is in the correct format for SQLAlchemy and uses the psycopg driver
        if 'postgresql://' in conn_string and 'psycopg' not in conn_string:
            conn_string = conn_string.replace('postgresql://', 'postgresql+psycopg://', 1)
        elif 'postgres://' in conn_string:
            conn_string = conn_string.replace('postgres://', 'postgresql+psycopg://', 1)
        elif 'dbname=' in conn_string:
             # Assumes format dbname=... user=...
            parts = {p.split('=')[0].strip(): p.split('=')[1].strip() for p in conn_string.split()}
            conn_string = f"postgresql+psycopg://{parts['user']}:{parts['password']}@{parts['host']}/{parts['dbname']}"
        return conn_string
    return 'sqlite:///:memory:' # Fallback to temporary db if config is incomplete

def load_encryption_key():
    env_key = os.environ.get('ENCRYPTION_KEY')
    if env_key:
        return env_key
    
    try:
        config = ConfigParser()
        config.read(os.path.join(basedir, 'config.ini'))
        if 'system' in config and 'encryption_key' in config['system']:
            return config['system']['encryption_key']
    except:
        pass
    return None

_uri = load_conn_string()
_engine_opts = {'pool_pre_ping': True, 'poolclass': NullPool}
if 'postgres' in _uri:
    _engine_opts['connect_args'] = {'options': '-c timezone=America/Sao_Paulo'}

class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY') or 'a-very-secret-key-that-is-long-and-secure'
    SQLALCHEMY_DATABASE_URI = _uri
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Adiciona verificação de conexão para evitar erros de "conexão fechada"
    SQLALCHEMY_ENGINE_OPTIONS = _engine_opts
    # Prioriza a ENCRYPTION_KEY do ambiente, depois do config.ini. Se não existir, usa uma chave derivada da SECRET_KEY como fallback.
    ENCRYPTION_KEY = load_encryption_key() or base64.urlsafe_b64encode(SECRET_KEY.encode().ljust(32)[:32])