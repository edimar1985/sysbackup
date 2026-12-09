from app import create_app, db

app = create_app()

try:
    with app.app_context():
        print("Verificando e criando tabelas faltantes...")
        db.create_all()
    print("Banco de dados atualizado com sucesso.")
except Exception as e:
    print(f"Ocorreu um erro: {e}")