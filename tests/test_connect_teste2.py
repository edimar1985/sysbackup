import os
import sys
import time

# Ajusta o path do Python para encontrar a app
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from app.models import db, Server

def test_connection():
    app = create_app()
    with app.app_context():
        server = Server.query.filter_by(name='teste2').first()
        if not server:
            print("Servidor 'teste2' não encontrado no banco de dados!")
            return

        print(f"Servidor: {server.name}")
        print(f"Host: {server.host}:{server.port}")
        print(f"User: {server.username}")
        
        conn_string_admin = f"host='{server.host}' port='{server.port}' dbname='postgres' user='{server.username}' password='{server.get_password()}'"
        
        print("\n[1] Tentando conectar via psycopg...")
        start_time = time.time()
        try:
            import psycopg
            conn = psycopg.connect(conn_string_admin, connect_timeout=10)
            conn.autocommit = True
            print(f"-> CONECTADO com sucesso em {time.time() - start_time:.2f}s!")
            
            with conn.cursor() as cur:
                print("\n[2] Definindo timeouts de statement e lock...")
                cur.execute("SET statement_timeout = 15000")
                cur.execute("SET lock_timeout = 10000")
                print("-> Timeouts configurados.")
                
                print("\n[3] Verificando existência do banco 'sa'...")
                cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", ('sa',))
                exists = cur.fetchone()
                print(f"-> Resultado existe: {bool(exists)}")
                
                if exists:
                    print("\n[4] Terminando conexões ativas no banco 'sa'...")
                    cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", ('sa',))
                    print("-> Conexões terminadas.")
                    
                    print("\n[5] Executando DROP DATABASE 'sa'...")
                    cur.execute("DROP DATABASE sa")
                    print("-> Banco 'sa' removido com sucesso!")
                    exists = False
                
                if not exists:
                    print("\n[6] Executando CREATE DATABASE 'sa'...")
                    cur.execute("CREATE DATABASE sa")
                    print("-> Banco 'sa' criado com sucesso!")
            
            conn.close()
            print("\nConexão fechada. Teste concluído com sucesso!")
            
        except Exception as e:
            print(f"\n[ERRO] Ocorreu uma exceção: {e}")
            import traceback
            traceback.print_exc()

if __name__ == '__main__':
    test_connection()
