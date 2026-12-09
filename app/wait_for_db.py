import time
import sys
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from app import create_app
from sqlalchemy import text, create_engine

app = create_app()
with app.app_context():
    from app.models import db
    # Cria uma engine apenas para o check com timeout de 10s para tolerar cargas altas
    check_engine = create_engine(db.engine.url, connect_args={'connect_timeout': 10})

    for i in range(60):
        try:
            with check_engine.connect() as conn:
                conn.execute(text('SELECT 1'))
                if 'postgres' in check_engine.url.drivername:
                    if conn.execute(text('SELECT pg_is_in_recovery()')).scalar():
                        raise Exception('O banco de dados está em modo de recuperação (recovery mode).')
                sys.exit(0)
        except Exception as e:
            print(f'[{i+1}/60] Aguardando conexão com o banco... ({e})', flush=True)
            time.sleep(2)
    sys.exit(1)