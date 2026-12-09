#!/bin/sh

# Encerra o script imediatamente se um comando falhar.
set -e

export FLASK_APP=app

echo "Ambiente detectado: ${FLASK_ENV:-production}"
echo "Usando banco de dados: $(echo $DATABASE_URL | sed 's/:.*@/:****@/')"

# Debug: Lista arquivos para verificar se o volume foi montado corretamente
ls -la /app

# Só executa migrações e init se for o container WEB (flask ou gunicorn)
if [ "$1" = "gunicorn" ] || [ "$1" = "flask" ] || [ "$FLASK_RUN_FROM_CLI" = "true" ]; then
    echo "Aguardando o banco de dados ficar pronto..."
    python -u -m app.wait_for_db

    echo "Executando migrações do banco de dados..."

    # A única responsabilidade do entrypoint é aplicar as migrações existentes.
    # Primeiro, garantimos que o schema básico exista.
    echo "Garantindo estrutura do banco de dados..."
    python -c "from app import create_app, db; app=create_app(); app.app_context().push(); db.create_all()" || echo "Aviso: create_all falhou, tentando migrações..."

    # Em seguida, tentamos aplicar migrações pendentes
    echo "Aplicando migrações do banco de dados..."
    python -m flask db upgrade || echo "Aviso: Nenhuma migração nova aplicada via Alembic."

    echo "Inicializando papéis (roles) do banco de dados..."
    python -m flask init-db || echo "Aviso: Erro ao inicializar papéis ou eles já existem."

    echo "Verificando usuários existentes..."
    USER_COUNT=$(python -c "from app import create_app; from app.models import User; app=create_app(); app.app_context().push(); print(User.query.count())")

    if [ "$USER_COUNT" -eq 0 ]; then
        echo "Nenhum usuário encontrado. Criando administrador padrão..."
        python -m flask create-user --role Administrator admin admin || echo "Erro ao criar usuário admin."
    fi
else
    echo "Container de suporte detectado ($1). Pulando inicialização de banco de dados."
fi


# Executa o comando principal que foi passado para o script (o CMD do Dockerfile)
exec "$@"