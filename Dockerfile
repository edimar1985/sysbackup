# Use uma imagem Python oficial como base
FROM python:3.11-slim-bookworm

# Define o diretório de trabalho no contêiner
WORKDIR /app

# Evita que o Python escreva arquivos .pyc
ENV PYTHONDONTWRITEBYTECODE 1
# Garante que a saída do Python seja exibida imediatamente
ENV PYTHONUNBUFFERED 1
# Define o fuso horário padrão para Brasília
ENV TZ=America/Sao_Paulo

# Atualiza o gerenciador de pacotes e instala as dependências do sistema
# - postgresql-client: Fornece pg_dump, pg_restore, etc.
# - Adiciona o repositório oficial do PostgreSQL para obter as versões corretas do client.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    gnupg \
    && echo "deb http://apt.postgresql.org/pub/repos/apt/ bookworm-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && echo "deb http://apt.postgresql.org/pub/repos/apt/ bookworm-pgdg-snapshot main" > /etc/apt/sources.list.d/pgdg-snapshot.list \
    && curl -sS https://www.postgresql.org/media/keys/ACCC4CF8.asc | gpg --dearmor | tee /etc/apt/trusted.gpg.d/postgresql.gpg > /dev/null \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
    postgresql-client-12 postgresql-client-13 postgresql-client-14 postgresql-client-15 postgresql-client-16 postgresql-client-17 postgresql-client-18 \
    openssl \
    build-essential \
    unixodbc-dev \
    restic \
    mariadb-client \
    zstd \
    pigz \
    openssh-client \
    sshpass \
    tzdata \
    && ln -snf /usr/share/zoneinfo/America/Sao_Paulo /etc/localtime && echo "America/Sao_Paulo" > /etc/timezone \
    && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
    && curl https://packages.microsoft.com/config/debian/12/prod.list | tee /etc/apt/sources.list.d/mssql-release.list \
    && apt-get update \
    && ACCEPT_EULA=Y apt-get install -y msodbcsql18 mssql-tools18 \
    # Instala mydumper/myloader oficial (v1.0.19-1 Bookworm com ZSTD e multi-thread) com fallback para apt
    && ARCH="$(dpkg --print-architecture)" \
    && (curl -fsSL "https://github.com/mydumper/mydumper/releases/download/v1.0.19-1/mydumper_1.0.19-1.bookworm_${ARCH}.deb" -o /tmp/mydumper.deb \
        && apt-get install -y --no-install-recommends /tmp/mydumper.deb \
        && rm -f /tmp/mydumper.deb \
        || apt-get install -y --no-install-recommends mydumper) \
    # Instala mongodb-database-tools (mongodump, mongorestore) oficial para Debian 12
    && curl -fsSL https://fastdl.mongodb.org/tools/db/mongodb-database-tools-debian12-x86_64-100.9.4.tgz -o /tmp/mongodb-tools.tgz \
    && tar -xvf /tmp/mongodb-tools.tgz -C /tmp \
    && cp /tmp/mongodb-database-tools-debian12-x86_64-*/bin/* /usr/local/bin/ \
    && rm -rf /tmp/mongodb-tools.tgz /tmp/mongodb-database-tools-* \
    && apt-get purge -y --auto-remove curl gnupg \
    && rm -rf /var/lib/apt/lists/*

# Instala o obsutil (Huawei Cloud CLI)
# Usa o endpoint internacional e a versão 'current' para corrigir o erro 403
RUN apt-get update && apt-get install -y --no-install-recommends wget && \
    wget https://obs-community-intl.obs.ap-southeast-1.myhuaweicloud.com/obsutil/current/obsutil_linux_amd64.tar.gz -O /tmp/obsutil.tar.gz && \
    tar -xvf /tmp/obsutil.tar.gz -C /tmp && \
    cp /tmp/obsutil_linux_amd64_*/obsutil /usr/local/bin/obsutil && \
    chmod +x /usr/local/bin/obsutil && \
    rm -rf /tmp/obsutil.tar.gz /tmp/obsutil_linux_amd64_* && \
    apt-get purge -y wget && \
    rm -rf /var/lib/apt/lists/*

# Copia o arquivo de dependências
COPY requirements.txt .

# Instala as dependências do Python
RUN pip install --no-cache-dir -r requirements.txt

# Copia o restante do código da aplicação para o diretório de trabalho
COPY . .

# Copia o script de entrypoint e o torna executável
COPY entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/entrypoint.sh

# Expõe a porta em que o Gunicorn irá rodar
EXPOSE 5001

# Define o entrypoint que será executado ao iniciar o contêiner
ENTRYPOINT ["entrypoint.sh"]
# O comando padrão que o entrypoint irá executar após as migrações
CMD ["gunicorn", "-b", "0.0.0.0:5001", "run:app"]
