import os
import re
import socket
import time
import shutil
import secrets

try:
    import docker
except ImportError:
    docker = None

try:
    import pyodbc
except ImportError:
    pyodbc = None

try:
    import psycopg
except ImportError:
    psycopg = None

def _detect_host_backups_dir(client, log_callback=print):
    """
    Autodetecta o diretório base de backups no host inspecionando as montagens do contêiner atual.
    Retorna o caminho do host ou None se não conseguir detectar.
    """
    try:
        hostname = socket.gethostname()
        current_container = client.containers.get(hostname)
        worker_mounts = current_container.attrs.get('Mounts', [])
        for m in worker_mounts:
            dest = m.get('Destination', '')
            if dest.startswith('/app/backups/'):
                source = m.get('Source', '')
                subfolder = dest.split('/')[-1]
                if source.endswith(subfolder):
                    base_path = source.rsplit(subfolder, 1)[0].rstrip('/\\')
                    log_callback(f"Autodetectado diretório base de backups no host: {base_path}")
                    return base_path
    except Exception as e:
        log_callback(f"Aviso ao autodetectar mapeamentos de volume do worker: {e}")
    return None

def start_ephemeral_sql_server(task_id, backup_filepath, log_callback=print):
    """
    Sobe um container efêmero do SQL Server para montar um backup.
    Retorna o ID do container, IP interno e a senha gerada do SA.
    """
    if not docker:
        raise Exception("Biblioteca 'docker' não instalada no ambiente.")
        
    client = docker.from_env()
    container_name = f"sql_explorer_{task_id}"
    db_password = secrets.token_urlsafe(12) + "A1!"
    
    # Converte o caminho do container para o caminho do host para montar o volume corretamente
    host_base_dir = _detect_host_backups_dir(client, log_callback)
    if not host_base_dir:
        host_backup_path = os.environ.get('HOST_BACKUP_PATH', '/mnt/storage/backups')
        host_base_dir = host_backup_path
        if host_backup_path.endswith('PRD') or host_backup_path.endswith('PRD/'):
            host_base_dir = host_backup_path.rsplit('PRD', 1)[0].rstrip('/\\')
        elif host_backup_path.endswith('PRD\\'):
            host_base_dir = host_backup_path.rsplit('PRD', 1)[0].rstrip('/\\')

    relative_path = os.path.relpath(backup_filepath, '/app/backups')
    host_file_dir = os.path.dirname(os.path.join(host_base_dir, relative_path))
    host_data_dir = os.path.join(host_base_dir, 'temp_explorer', f'sqldata_{task_id}')
    
    # Normaliza barras
    if '\\' in host_base_dir or (':' in host_base_dir and '/' not in host_base_dir):
        host_file_dir = host_file_dir.replace('/', '\\')
        host_data_dir = host_data_dir.replace('/', '\\')
    else:
        host_file_dir = host_file_dir.replace('\\', '/')
        host_data_dir = host_data_dir.replace('\\', '/')
        
    docker_tag = "2022-latest"
    try:
        from app.models import BackupExplorer
        explorer = BackupExplorer.query.filter_by(task_id=task_id).first()
        if explorer and explorer.backup and explorer.backup.server:
            server_version = explorer.backup.server.version or ""
            match = re.search(r'(20\d{2})', str(server_version))
            if match: docker_tag = f"{match.group(1)}-latest"
    except: pass
    image_name = f"mcr.microsoft.com/mssql/server:{docker_tag}"

    from app.config_utils import get_config
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    local_data_dir = os.path.join(base_backup_dir, 'temp_explorer', f'sqldata_{task_id}')
    os.makedirs(local_data_dir, exist_ok=True)
    try: os.chmod(local_data_dir, 0o777)
    except: pass

    try:
        # Ajusta permissões do diretório mapeado para o usuário mssql (UID 10001) usando a própria imagem
        c_chown = client.containers.run(
            image_name,
            command=["/bin/sh", "-c", "chown -R 10001:0 /var/opt/mssql/restored_data || chmod -R 777 /var/opt/mssql/restored_data; chmod -R a+r /var/opt/mssql/backup"],
            user="root",
            entrypoint="",
            volumes={
                host_data_dir: {'bind': '/var/opt/mssql/restored_data', 'mode': 'rw'},
                host_file_dir: {'bind': '/var/opt/mssql/backup', 'mode': 'rw'}
            },
            detach=True
        )
        c_chown.wait()
        try: c_chown.remove(force=True)
        except: pass
    except Exception as e:
        log_callback(f"Aviso ao provisionar permissões do diretório de dados: {e}")

    try:
        hostname = socket.gethostname()
        current_container = client.containers.get(hostname)
        network_name = list(current_container.attrs['NetworkSettings']['Networks'].keys())[0]
        log_callback(f"Rede Docker detectada: {network_name}. Anexando container a esta rede.")
    except Exception as e:
        log_callback(f"Aviso: Não foi possível detectar a rede ({e}). Usando rede bridge padrão.")
        network_name = None

    log_callback(f"Subindo container efêmero do SQL Server ({container_name} via {image_name})...")
    
    run_kwargs = {
        "name": container_name,
        # Flags -T1800 e -T3979 injetadas no boot para contornar falha de alocação em discos SMB (Erro 1105)
        "command": ["/opt/mssql/bin/sqlservr", "-T1800", "-T3979"],
        "environment": {
            "ACCEPT_EULA": "Y",
            "MSSQL_SA_PASSWORD": db_password,
            "MSSQL_TELEMETRY_ENABLED": "FALSE",
            "MSSQL_MEMORY_LIMIT_MB": "2048",
            "MSSQL_PID": "Developer"
        },
        "volumes": {
            host_file_dir: {'bind': '/var/opt/mssql/backup', 'mode': 'ro'},
            host_data_dir: {'bind': '/var/opt/mssql/restored_data', 'mode': 'rw'}
        },
        "detach": True
    }
    
    if network_name:
        run_kwargs["network"] = network_name

    container = client.containers.run(image_name, **run_kwargs)
    
    # Pega o IP interno do container na rede docker
    internal_ip = None
    for _ in range(10):
        try:
            container.reload()
            if network_name and network_name in container.attrs['NetworkSettings']['Networks']:
                internal_ip = container.attrs['NetworkSettings']['Networks'][network_name]['IPAddress']
            if not internal_ip:
                internal_ip = container.attrs['NetworkSettings']['IPAddress']
            if internal_ip: 
                break
        except docker.errors.NotFound:
            raise Exception("O container efêmero do SQL Server encerrou inesperadamente logo após iniciar. Verifique a memória disponível (>2GB RAM).")
        time.sleep(1)
            
    log_callback(f"Container no ar (IP Interno: {internal_ip}). Aguardando inicialização do motor SQL...")
    
    ready = False
    for _ in range(240): # Polling mais agressivo (240 * 0.5s = ~2 minutos limite)
        try:
            # Verifica se o container não "morreu" silenciosamente (ex: falta de RAM)
            container.reload()
        except docker.errors.NotFound:
            raise Exception("O container efêmero do SQL Server encerrou inesperadamente antes de iniciar (Possível falta de recursos/RAM > 2GB).")
            
        try:
            with socket.create_connection((internal_ip, 1433), timeout=1):
                # A porta TCP abriu, mas o motor do SQL Server pode demorar alguns segundos a mais para aceitar logins
                if pyodbc:
                    conn_str = (
                        f"DRIVER={{ODBC Driver 18 for SQL Server}};"
                        f"SERVER={internal_ip},1433;"
                        f"DATABASE=master;"
                        f"UID=sa;PWD={db_password};"
                        f"TrustServerCertificate=yes;"
                        f"Connection Timeout=2;Login Timeout=2;"
                    )
                    try:
                        with pyodbc.connect(conn_str, autocommit=True):
                            ready = True
                            break
                    except pyodbc.Error:
                        time.sleep(0.5)
                        continue
                else:
                    time.sleep(5)
                    ready = True
                    break
        except (ConnectionRefusedError, socket.timeout, OSError):
            time.sleep(0.5) # Verifica a porta a cada 0.5s para resposta quase em tempo real
            
    if not ready:
        try:
            logs = container.logs(tail=30).decode('utf-8', errors='ignore')
            log_callback(f"Logs do Motor SQL Server antes da falha:\n{logs}")
        except: pass
        container.stop()
        raise Exception("Tempo limite esgotado aguardando o SQL Server iniciar no container efêmero.")
        
    log_callback("SQL Server inicializado com sucesso no ambiente efêmero.")
    return container.id, internal_ip, db_password

def start_ephemeral_postgres_server(task_id, backup_filepath, server_version=None, log_callback=print):
    """
    Sobe um container efêmero do PostgreSQL para montar um backup.
    Retorna o ID do container, IP interno e a senha gerada do postgres.
    """
    if not docker:
        raise Exception("Biblioteca 'docker' não instalada no ambiente.")
        
    client = docker.from_env()
    container_name = f"pg_explorer_{task_id}"
    db_password = secrets.token_urlsafe(12) + "A1!"
    
    host_base_dir = _detect_host_backups_dir(client, log_callback)
    if not host_base_dir:
        host_backup_path = os.environ.get('HOST_BACKUP_PATH', '/mnt/storage/backups')
        host_base_dir = host_backup_path
        if host_backup_path.endswith('PRD') or host_backup_path.endswith('PRD/'):
            host_base_dir = host_backup_path.rsplit('PRD', 1)[0].rstrip('/\\')
        elif host_backup_path.endswith('PRD\\'):
            host_base_dir = host_backup_path.rsplit('PRD', 1)[0].rstrip('/\\')

    relative_path = os.path.relpath(backup_filepath, '/app/backups')
    host_file_dir = os.path.dirname(os.path.join(host_base_dir, relative_path))
    
    from app.config_utils import get_config
    base_backup_dir = get_config('local_backup_path', '/app/backups')
    local_data_dir = os.path.join(base_backup_dir, 'temp_explorer', f'pgdata_{task_id}')
    os.makedirs(local_data_dir, exist_ok=True)
    try: os.chmod(local_data_dir, 0o777)
    except: pass
    host_data_dir = os.path.join(host_base_dir, 'temp_explorer', f'pgdata_{task_id}')

    # Normaliza barras
    if '\\' in host_base_dir or (':' in host_base_dir and '/' not in host_base_dir):
        host_file_dir = host_file_dir.replace('/', '\\')
        host_data_dir = host_data_dir.replace('/', '\\')
    else:
        host_file_dir = host_file_dir.replace('\\', '/')
        host_data_dir = host_data_dir.replace('\\', '/')

    docker_tag = "16"
    if server_version:
        match = re.search(r'(\d+)', str(server_version))
        if match:
            docker_tag = match.group(1)
    image_name = f"postgres:{docker_tag}"

    try:
        # Ajusta permissões do diretório mapeado para o usuário postgres (UID 999) usando a própria imagem
        c_chown = client.containers.run(
            image_name,
            command=["/bin/sh", "-c", "chown -R 999:999 /var/lib/postgresql/data || chmod -R 777 /var/lib/postgresql/data"],
            user="root",
            entrypoint="",
            volumes={host_data_dir: {'bind': '/var/lib/postgresql/data', 'mode': 'rw'}},
            detach=True
        )
        c_chown.wait()
        try: c_chown.remove(force=True)
        except: pass
    except Exception as e:
        log_callback(f"Aviso ao provisionar permissões do diretório pgdata: {e}")

    try:
        hostname = socket.gethostname()
        current_container = client.containers.get(hostname)
        network_name = list(current_container.attrs['NetworkSettings']['Networks'].keys())[0]
        log_callback(f"Rede Docker detectada: {network_name}. Anexando container a esta rede.")
    except Exception as e:
        log_callback(f"Aviso: Não foi possível detectar a rede ({e}). Usando rede bridge padrão.")
        network_name = None

    log_callback(f"Subindo container efêmero do PostgreSQL ({container_name} via {image_name})...")
    
    run_kwargs = {
        "name": container_name,
        "environment": {
            "POSTGRES_PASSWORD": db_password,
            "POSTGRES_USER": "postgres",
            "POSTGRES_DB": "postgres",
            "PGDATA": "/var/lib/postgresql/data/pgdata"
        },
        "volumes": {
            host_file_dir: {'bind': '/var/lib/postgresql/backup', 'mode': 'ro'},
            host_data_dir: {'bind': '/var/lib/postgresql/data', 'mode': 'rw'}
        },
        "detach": True
    }
    
    if network_name:
        run_kwargs["network"] = network_name

    container = client.containers.run(image_name, **run_kwargs)
    
    # Pega o IP interno do container na rede docker
    internal_ip = None
    for _ in range(10):
        try:
            container.reload()
            if network_name and network_name in container.attrs['NetworkSettings']['Networks']:
                internal_ip = container.attrs['NetworkSettings']['Networks'][network_name]['IPAddress']
            if not internal_ip:
                internal_ip = container.attrs['NetworkSettings']['IPAddress']
            if internal_ip: 
                break
        except docker.errors.NotFound:
            raise Exception("O container efêmero do PostgreSQL encerrou inesperadamente logo após iniciar.")
        time.sleep(1)
            
    if not internal_ip:
        raise Exception("Não foi possível obter o IP do container efêmero.")
        
    log_callback(f"Container no ar (IP Interno: {internal_ip}). Aguardando inicialização do motor PostgreSQL...")
    
    ready = False
    for _ in range(60): # Aguarda até ~30s (intervalo de 0.5s)
        try:
            # Verifica se o container não "morreu" silenciosamente
            container.reload()
        except docker.errors.NotFound:
            raise Exception("O container efêmero do PostgreSQL encerrou inesperadamente antes de iniciar.")
            
        try:
            with socket.create_connection((internal_ip, 5432), timeout=1):
                # Testa o login real via psycopg
                conn_string = f"host='{internal_ip}' port='5432' dbname='postgres' user='postgres' password='{db_password}' connect_timeout=2"
                try:
                    with psycopg.connect(conn_string, autocommit=True):
                        ready = True
                        break
                except psycopg.OperationalError:
                    time.sleep(0.5)
                    continue
        except (ConnectionRefusedError, socket.timeout, OSError):
            time.sleep(0.5)
            
    if not ready:
        try:
            logs = container.logs(tail=30).decode('utf-8', errors='ignore')
            log_callback(f"Logs do Motor PostgreSQL antes da falha:\n{logs}")
        except: pass
        container.stop()
        raise Exception("Tempo limite esgotado aguardando o PostgreSQL iniciar no container efêmero.")
        
    log_callback("PostgreSQL inicializado com sucesso no ambiente efêmero.")
    return container.id, internal_ip, db_password

def start_ephemeral_postgres_for_physical_restore(task_id, restore_data_dir, log_callback=print):
    """
    Inicia um container PostgreSQL efêmero para validação de restore físico.
    
    Funcionalidade:
    - Detecta automaticamente a versão do PostgreSQL a partir do arquivo PG_VERSION
    - Encontra uma porta disponível no host
    - Detecta o IP correto da máquina hospedeira
    - Ajusta permissões do diretório restaurado
    - Inicia o container com PGDATA apontando para os dados restaurados
    - Retorna: (container_id, host_ip, port, username, password)
    """
    try:
        import docker
    except ImportError:
        raise Exception("Docker não disponível. Instalação automática do container ignorada.")
    
    client = docker.from_env()
    
    # Converte o caminho do container para o caminho do host para montar o volume do container efêmero corretamente (Docker-in-Docker)
    host_base_dir = _detect_host_backups_dir(client, log_callback)
    if not host_base_dir:
        host_backup_path = os.environ.get('HOST_BACKUP_PATH', '/mnt/storage/backups')
        host_base_dir = host_backup_path
        if host_backup_path.endswith('PRD') or host_backup_path.endswith('PRD/'):
            host_base_dir = host_backup_path.rsplit('PRD', 1)[0].rstrip('/\\')
        elif host_backup_path.endswith('PRD\\'):
            host_base_dir = host_backup_path.rsplit('PRD', 1)[0].rstrip('/\\')

    relative_path = os.path.relpath(restore_data_dir, '/app/backups')
    host_restore_dir = os.path.join(host_base_dir, relative_path)
    
    # Normaliza as barras com base no formato do host_base_dir
    if '\\' in host_base_dir or (':' in host_base_dir and '/' not in host_base_dir):
        host_restore_dir = host_restore_dir.replace('/', '\\')
    else:
        host_restore_dir = host_restore_dir.replace('\\', '/')
    
    # 1. Detectar versão do PostgreSQL a partir do arquivo PG_VERSION
    log_callback("Detectando versão do PostgreSQL do backup...")
    pg_version = "16"  # fallback padrão
    version_file = os.path.join(restore_data_dir, "PG_VERSION")
    if os.path.exists(version_file):
        try:
            with open(version_file, "r") as vf:
                version_content = vf.read().strip()
                if version_content:
                    pg_version = version_content
                    log_callback(f"Versão detectada: PostgreSQL {pg_version}")
        except Exception as e:
            log_callback(f"Aviso ao ler PG_VERSION: {e}. Usando versão padrão: {pg_version}")
    else:
        log_callback(f"Arquivo PG_VERSION não encontrado. Usando versão padrão: {pg_version}")
    
    # 2. Limpar containers efêmeros órfãos anteriores (libera portas alocadas pelo Docker)
    log_callback("Verificando containers efêmeros anteriores...")
    try:
        orphans = client.containers.list(all=True, filters={"name": "sis_restore_validacao_"})
        for orphan in orphans:
            log_callback(f"Removendo container órfão: {orphan.name}")
            try:
                orphan.remove(force=True)
            except Exception as e_rm:
                log_callback(f"Aviso ao remover {orphan.name}: {e_rm}")
    except Exception as e:
        log_callback(f"Aviso ao listar containers órfãos: {e}")

    # 3. Encontrar porta disponível — verifica tanto o SO quanto as portas já alocadas pelo Docker
    log_callback("Encontrando porta disponível no host...")

    def _docker_used_ports(docker_client):
        """Retorna conjunto de portas do host já alocadas por containers Docker em execução."""
        used = set()
        try:
            for c in docker_client.containers.list():
                ports = c.attrs.get("NetworkSettings", {}).get("Ports", {})
                for bindings in ports.values():
                    if bindings:
                        for b in bindings:
                            try:
                                used.add(int(b["HostPort"]))
                            except (KeyError, ValueError, TypeError):
                                pass
        except Exception:
            pass
        return used

    def find_free_port(docker_client, start_port=5433, max_attempts=100):
        docker_ports = _docker_used_ports(docker_client)
        port = start_port
        for _ in range(max_attempts):
            if port in docker_ports:
                port += 1
                continue
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
                    s.bind(('0.0.0.0', port))
                    return port
            except OSError:
                port += 1
        raise Exception(f"Nenhuma porta disponível encontrada entre {start_port} e {start_port + max_attempts}")

    available_port = find_free_port(client)
    log_callback(f"Porta disponível encontrada: {available_port}")
    
    # 3. Detectar IP do host (não apenas 127.0.0.1)
    log_callback("Detectando endereço IP da máquina hospedeira...")
    host_ip = None

    # 3.1. Tenta obter da variável de ambiente HOST_IP
    env_host_ip = os.environ.get('HOST_IP')
    if env_host_ip:
        host_ip = env_host_ip
        log_callback(f"IP da máquina obtido via env HOST_IP: {host_ip}")

    # 3.2. Tenta obter da configuração external_url do banco
    if not host_ip:
        try:
            from app.config_utils import get_config
            external_url = get_config('external_url', None)
            if external_url:
                from urllib.parse import urlparse
                if '://' not in external_url:
                    external_url = 'http://' + external_url
                parsed = urlparse(external_url)
                if parsed.hostname and parsed.hostname not in ('localhost', '127.0.0.1'):
                    host_ip = parsed.hostname
                    log_callback(f"IP da máquina obtido via external_url: {host_ip}")
        except Exception as e:
            log_callback(f"Aviso ao analisar external_url: {e}")

    # 3.3. Tenta obter do host da DATABASE_URL
    if not host_ip:
        db_url = os.environ.get('DATABASE_URL')
        if db_url:
            try:
                from urllib.parse import urlparse
                clean_url = db_url
                if '://' in clean_url:
                    scheme, rest = clean_url.split('://', 1)
                    clean_url = f"http://{rest}"
                parsed = urlparse(clean_url)
                if parsed.hostname and parsed.hostname not in ('localhost', '127.0.0.1', 'db', 'postgres', 'redis', 'sis_bkprest_db', 'sis_bkprest_redis'):
                    host_ip = parsed.hostname
                    log_callback(f"IP da máquina obtido via DATABASE_URL: {host_ip}")
            except Exception as e:
                log_callback(f"Aviso ao analisar DATABASE_URL: {e}")

    # 3.4. Fallback padrão: detecção de IP via socket
    if not host_ip:
        host_ip = "127.0.0.1"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                host_ip = s.getsockname()[0]
                log_callback(f"IP da máquina detectado via socket: {host_ip}")
        except Exception as e:
            log_callback(f"Aviso ao detectar IP externo: {e}. Usando localhost como fallback.")
    
    # 4. Ajustar permissões do diretório restaurado
    log_callback(f"Ajustando permissões do diretório restaurado: {restore_data_dir}")
    try:
        # Tenta via chmod local primeiro
        os.chmod(restore_data_dir, 0o755)
        log_callback("Permissões do diretório ajustadas (local).")
    except Exception as e:
        log_callback(f"Aviso ao ajustar permissões locais: {e}. O container tentará contornar isso.")
    
    # 5. Gerar senha temporária e configurar acesso via pg_hba.conf
    # Não criamos um novo usuário — usamos o superusuário 'postgres' que já existe no cluster restaurado.
    # O pg_hba.conf já foi sobrescrito acima com trust local + md5 remoto.
    # Para acesso externo com senha, precisamos definir a senha do usuário postgres via arquivo de senha.
    db_user = "postgres"
    db_password = secrets.token_urlsafe(16)
    log_callback(f"Usuário de acesso: '{db_user}' (superusuário do cluster restaurado)")

    # Cria um script SQL de inicialização que será executado pelo entrypoint do container
    # para redefinir a senha do postgres antes de aceitar conexões externas.
    # O diretório /docker-entrypoint-initdb.d/ só é processado em clusters novos,
    # então usamos uma abordagem diferente: injetamos via postgresql.auto.conf + pg_hba trust local
    # e executamos ALTER USER após o container subir.
    # Por ora, configuramos pg_hba para trust local (sem senha) e md5 remoto com a senha gerada.
    # A senha será definida via psql após o container estar pronto.
    
    # 6. Nome do container
    container_name = f"sis_restore_validacao_{task_id}"
    log_callback(f"Nome do container: {container_name}")
    
    # 7. Remover container antigo se existir
    try:
        old_container = client.containers.get(container_name)
        log_callback(f"Removendo container anterior {container_name}...")
        old_container.remove(force=True)
    except docker.errors.NotFound:
        pass
    except Exception as e:
        log_callback(f"Aviso ao remover container anterior: {e}")
    
    # 8. Pré-configurar pg_hba.conf e postgresql.conf para acesso remoto
    # Os arquivos do backup podem ter configurações restritivas (apenas local/127.0.0.1).
    # Sobrescrevemos antes de subir o container para garantir acesso externo.
    log_callback("Configurando pg_hba.conf e postgresql.conf para acesso remoto...")
    try:
        hba_path = os.path.join(restore_data_dir, "pg_hba.conf")
        if os.path.exists(hba_path):
            hba_content = (
                "# Gerado automaticamente pelo SYS Backup Manager - restore efêmero\n"
                "# trust local permite ALTER USER postgres PASSWORD sem autenticação inicial\n"
                "local   all             all                                     trust\n"
                "host    all             all             127.0.0.1/32            trust\n"
                "host    all             all             ::1/128                 trust\n"
                "host    all             all             0.0.0.0/0               md5\n"
            )
            with open(hba_path, "w") as f:
                f.write(hba_content)
            log_callback("pg_hba.conf atualizado: acesso remoto liberado (md5).")
        else:
            log_callback("Aviso: pg_hba.conf não encontrado no diretório restaurado.")

        conf_path = os.path.join(restore_data_dir, "postgresql.conf")
        if os.path.exists(conf_path):
            # Lê o conteúdo atual e substitui/adiciona listen_addresses
            with open(conf_path, "r", encoding="utf-8", errors="ignore") as f:
                conf_lines = f.readlines()

            new_lines = []
            listen_set = False
            logging_collector_set = False
            for line in conf_lines:
                stripped = line.strip().lstrip("#").strip()
                if stripped.startswith("listen_addresses"):
                    new_lines.append("listen_addresses = '*'\t\t# Liberado pelo SYS Backup Manager\n")
                    listen_set = True
                elif stripped.startswith("dynamic_shared_memory_type"):
                    new_lines.append("dynamic_shared_memory_type = posix\t\t# Ajustado para Linux pelo SYS Backup Manager\n")
                elif stripped.startswith("logging_collector"):
                    new_lines.append("logging_collector = off\t\t# Desativado pelo SYS Backup Manager para capturar logs no container\n")
                    logging_collector_set = True
                else:
                    new_lines.append(line)

            if not listen_set:
                new_lines.append("\nlisten_addresses = '*'\t\t# Liberado pelo SYS Backup Manager\n")
            if not logging_collector_set:
                new_lines.append("\nlogging_collector = off\t\t# Desativado pelo SYS Backup Manager para capturar logs no container\n")

            with open(conf_path, "w", encoding="utf-8") as f:
                f.writelines(new_lines)
            log_callback("postgresql.conf atualizado: listen_addresses = '*' e logging_collector = off.")
        else:
            log_callback("Aviso: postgresql.conf não encontrado. O container usará configurações padrão.")

    except Exception as e:
        log_callback(f"Aviso ao pré-configurar acesso remoto: {e}. O container pode não aceitar conexões externas.")

    # 9. Iniciar o container
    log_callback(f"Baixando/usando imagem postgres:{pg_version}-alpine...")
    try:
        image_name = f"postgres:{pg_version}-alpine"

        # Corrige permissões do restore_data_dir para o usuário postgres (UID 999) da imagem oficial.
        # O entrypoint da imagem postgres verifica ownership e trata como "não inicializado" se
        # o diretório pertencer ao root, mesmo que PG_VERSION exista.
        log_callback("Ajustando ownership do PGDATA para UID 999 (postgres da imagem)...")
        try:
            chown_container = client.containers.run(
                image_name,
                command=["chown", "-R", "999:999", "/pgdata"],
                user="root",
                entrypoint="",
                volumes={host_restore_dir: {'bind': '/pgdata', 'mode': 'rw'}},
                detach=True,
                remove=False
            )
            chown_container.wait()
            try:
                chown_container.remove(force=True)
            except Exception:
                pass
            log_callback("Ownership ajustado.")
        except Exception as e:
            log_callback(f"Aviso ao ajustar ownership: {e}")

        # Tenta detectar a rede do container atual (worker) para anexar o efêmero nela
        try:
            hostname = socket.gethostname()
            current_container = client.containers.get(hostname)
            network_name = list(current_container.attrs['NetworkSettings']['Networks'].keys())[0]
            log_callback(f"Rede Docker detectada: {network_name}. Anexando container a esta rede.")
        except Exception as e:
            log_callback(f"Aviso ao detectar rede Docker: {e}. Usando rede bridge padrão.")
            network_name = None

        run_kwargs = {
            "name": container_name,
            "detach": True,
            "ports": {'5432/tcp': available_port},
            "environment": {
                # POSTGRES_PASSWORD é exigido pelo entrypoint mesmo quando PGDATA já existe.
                # Quando o cluster já está inicializado (PG_VERSION presente), o entrypoint
                # ignora essa variável e usa os dados existentes — mas precisa do valor para não abortar.
                "POSTGRES_PASSWORD": db_password,
                "PGDATA": "/var/lib/postgresql/data"
            },
            "volumes": {
                host_restore_dir: {'bind': '/var/lib/postgresql/data', 'mode': 'rw'}
            }
        }
        if network_name:
            run_kwargs["network"] = network_name

        container = client.containers.run(image_name, **run_kwargs)
        log_callback(f"✅ Container iniciado: {container.id[:12]}")
    except Exception as e:
        raise Exception(f"Erro ao iniciar container: {e}")

    # 10. Aguardar o PostgreSQL ficar pronto
    # Conecta via porta mapeada no host (127.0.0.1:available_port), não pelo IP interno do container,
    # pois o worker pode estar fora da rede Docker.
    log_callback("Aguardando inicialização do PostgreSQL no container...")
    ready = False
    for attempt in range(120):  # 60 segundos (120 * 0.5s)
        try:
            container.reload()
            if container.status != "running":
                logs = container.logs(tail=20).decode('utf-8', errors='ignore')
                raise Exception(f"Container encerrou inesperadamente. Status: {container.status}\nLogs:\n{logs}")

            # Verifica nos logs se o PostgreSQL sinalizou que está pronto
            try:
                logs = container.logs().decode('utf-8', errors='ignore')
                if "database system is ready to accept connections" in logs:
                    log_callback("✅ PostgreSQL está pronto para conexões (detectado nos logs)")
                    ready = True
                    break
            except Exception:
                pass

            # Fallback 1: tenta conexão via IP interno do container (se na mesma rede)
            if psycopg and network_name:
                try:
                    container_ip = container.attrs['NetworkSettings']['Networks'][network_name]['IPAddress']
                    if container_ip:
                        conn_string = (
                            f"host='{container_ip}' port='{5432}' dbname='postgres' "
                            f"user='postgres' connect_timeout=1"
                        )
                        with psycopg.connect(conn_string, autocommit=True):
                            log_callback("✅ PostgreSQL está pronto para conexões (conexão bem-sucedida via IP do container)")
                            ready = True
                            break
                except Exception:
                    pass

            # Fallback 2: tenta conexão real via porta mapeada no host (se localhost/workstation)
            if psycopg and not ready:
                try:
                    conn_string = (
                        f"host='127.0.0.1' port='{available_port}' dbname='postgres' "
                        f"user='postgres' connect_timeout=1"
                    )
                    with psycopg.connect(conn_string, autocommit=True):
                        log_callback("✅ PostgreSQL está pronto para conexões (conexão bem-sucedida via porta mapeada)")
                        ready = True
                        break
                except Exception:
                    pass

            if attempt % 10 == 0 and attempt > 0:
                log_callback(f"⏳ Aguardando PostgreSQL (tentativa {attempt}/120)...")

            time.sleep(0.5)

        except Exception as e:
            if attempt < 5:
                log_callback(f"Tentativa {attempt + 1}/120: {e}")
            time.sleep(0.5)

    if not ready:
        try:
            logs = container.logs(tail=50).decode('utf-8', errors='ignore')
            log_callback(f"\n--- LOGS DO CONTAINER (últimas 50 linhas) ---\n{logs}\n--- FIM DOS LOGS ---")
        except Exception:
            pass
        try:
            container.stop()
            container.remove(force=True)
        except Exception:
            pass
        raise Exception("Tempo limite esgotado (60s) aguardando PostgreSQL iniciar no container.")

    # 11. Redefinir senha do superusuário postgres via docker exec (conexão local trust)
    log_callback("Definindo senha de acesso para o superusuário 'postgres'...")
    try:
        alter_cmd = f"psql -U postgres -c \"ALTER USER postgres PASSWORD '{db_password}';\""
        exit_code, output = container.exec_run(["sh", "-c", alter_cmd], user="postgres")
        if exit_code == 0:
            log_callback("✅ Senha do usuário 'postgres' definida com sucesso.")
        else:
            log_callback(f"Aviso: ALTER USER retornou código {exit_code}: {output.decode('utf-8', errors='ignore')}")
    except Exception as e:
        log_callback(f"Aviso ao definir senha: {e}. Tente conectar sem senha via localhost.")

    # 12. Listar bancos disponíveis no cluster restaurado
    databases_available = []
    try:
        list_cmd = "psql -U postgres -t -c \"SELECT datname FROM pg_database WHERE datistemplate = false ORDER BY datname;\""
        exit_code, output = container.exec_run(["sh", "-c", list_cmd], user="postgres")
        if exit_code == 0:
            databases_available = [d.strip() for d in output.decode('utf-8', errors='ignore').splitlines() if d.strip()]
    except Exception as e:
        log_callback(f"Aviso ao listar bancos: {e}")

    # 13. Retornar informações de acesso
    log_callback("\n" + "="*70)
    log_callback("🎉 RESTORE FÍSICO CONCLUÍDO - AMBIENTE DISPONIBILIZADO")
    log_callback("="*70)
    log_callback(f"Container: {container_name}")
    log_callback(f"Status: ✅ Cluster completo restaurado")
    log_callback(f"Versão PostgreSQL: {pg_version}")
    if databases_available:
        log_callback(f"\n🗄️  Bancos disponíveis no cluster ({len(databases_available)}):")
        for db_name in databases_available:
            log_callback(f"   • {db_name}")
    log_callback(f"\n📍 Endereço de Acesso:")
    log_callback(f"   Host: {host_ip} (ou localhost)")
    log_callback(f"   Porta: {available_port}")
    log_callback(f"   Usuário: {db_user}")
    log_callback(f"   Senha: {db_password}")
    log_callback(f"\n💡 Conecte-se a qualquer banco listado acima com as mesmas credenciais.")
    log_callback(f"   Exemplo: psql -h {host_ip} -p {available_port} -U {db_user} -d <nome_do_banco>")
    log_callback(f"\n⏱️  Nota: Este ambiente será destruído quando você encerrar a sessão de restore")
    log_callback("="*70 + "\n")

    return container.id, host_ip, available_port, db_user, db_password


def stop_ephemeral_container(container_id, log_callback=print):
    """Para e destrói um container efêmero (SQL Server ou PostgreSQL)."""
    if not docker: return
    try:
        client = docker.from_env()
        container = client.containers.get(container_id)
        container_name = container.name
        log_callback(f"Encerrando container efêmero {container_name}...")
        try:
            container.stop(timeout=5)
        except: pass
        try:
            container.remove(force=True)
        except: pass
        
        task_id = container_name.split('_')[-1]
        if task_id:
            if 'sql_explorer' in container_name:
                try: client.volumes.get(f"sqldata_{task_id}").remove(force=True)
                except: pass
            elif 'pg_explorer' in container_name:
                try: client.volumes.get(f"pgdata_{task_id}").remove(force=True)
                except: pass
                
            from app.config_utils import get_config
            base_backup_dir = get_config('local_backup_path', '/app/backups')
            if 'sql_explorer' in container_name:
                local_data_dir = os.path.join(base_backup_dir, 'temp_explorer', f'sqldata_{task_id}')
            elif 'pg_explorer' in container_name:
                local_data_dir = os.path.join(base_backup_dir, 'temp_explorer', f'pgdata_{task_id}')
            else:
                local_data_dir = None
                
            if local_data_dir and os.path.exists(local_data_dir):
                shutil.rmtree(local_data_dir, ignore_errors=True)
    except docker.errors.NotFound:
        pass
    except Exception as e:
        log_callback(f"Aviso ao parar container efêmero: {e}")
