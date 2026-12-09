import secrets
from flask import jsonify, request, Response, redirect, url_for, flash
from flask_login import login_required, current_user

try:
    import requests
except ImportError:
    requests = None

try:
    import paramiko
except ImportError:
    paramiko = None

from app.models import db, Server, AuditLog
from app.routes import bp, get_external_url
from app.routes.servers_agent_template import AGENT_CODE_TEMPLATE


@bp.route('/server/download_agent_script')
@bp.route('/server/download_agent_script/<string:server_id>')
def download_agent_script(server_id=None):
    """Disponibiliza o script agent.py para download."""
    content = AGENT_CODE_TEMPLATE
    if server_id:
        server = Server.query.get(server_id)
        if server:
            token = server.get_agent_token()
            if not token or token == "TOKEN_NAO_CONFIGURADO":
                token = secrets.token_hex(16)
                server.set_agent_token(token)
                db.session.commit()
            
            content = content.replace("'seu-token-secreto-aqui'", f"'{token}'")

    return Response(
        content,
        mimetype="text/x-python",
        headers={"Content-Disposition": "attachment;filename=agent.py"}
    )


@bp.route('/server/download_agent_installer/<string:server_id>')
def download_agent_installer(server_id):
    """Gera um script bash para instalação automática do agente."""
    server = Server.query.get_or_404(server_id)
    
    token = server.get_agent_token()
    if not token or token == "TOKEN_NAO_CONFIGURADO":
        token = secrets.token_hex(16)
        server.set_agent_token(token)
        db.session.commit()
    
    agent_download_url = get_external_url('main.download_agent_script', server_id=server.id, rotate='false')
    
    script = f"""#!/bin/bash
AGENT_DIR="/opt/bkprest_agent"
AGENT_URL="{agent_download_url}"
AGENT_TOKEN="{token}"
SERVICE_FILE="/etc/systemd/system/bkprest-agent.service"

if [ "$EUID" -ne 0 ]; then
  echo "Por favor, execute como root (sudo)."
  exit 1
fi

echo "--- Iniciando Instalação do Agente para {server.name} ---"
if command -v apt-get &> /dev/null; then
    apt-get update -qq && apt-get install -y python3-pip wget -qq
elif command -v yum &> /dev/null; then
    yum install -y python3-pip wget
fi

pip3 install flask waitress > /dev/null
mkdir -p $AGENT_DIR
wget -q "$AGENT_URL" -O "$AGENT_DIR/agent.py"

if [ ! -f "$AGENT_DIR/agent.py" ]; then
    echo "Erro: Falha ao baixar agent.py."
    exit 1
fi

if grep -q "<!DOCTYPE html>" "$AGENT_DIR/agent.py"; then
    echo "Erro: O arquivo agent.py baixado é inválido."
    exit 1
fi

cat <<EOF > $SERVICE_FILE
[Unit]
Description=PostgreSQL Backup Agent ({server.name})
After=network.target

[Service]
User=postgres
Group=postgres
WorkingDirectory=$AGENT_DIR
Environment="AGENT_TOKEN=$AGENT_TOKEN"
Environment="PG_BIN_DIR=/usr/bin"
ExecStart=/usr/bin/python3 agent.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable bkprest-agent
systemctl restart bkprest-agent
echo "--- Instalação Concluída! ---"
"""
    
    return Response(
        script,
        mimetype="text/x-shellscript",
        headers={"Content-Disposition": f"attachment;filename=install_agent_{server.name.replace(' ', '_')}.sh"}
    )


@bp.route('/server/get_agent_config/<string:server_id>')
@login_required
def get_agent_config(server_id):
    """Gera o arquivo de serviço systemd para o agente."""
    server = Server.query.get_or_404(server_id)
    
    token = server.get_agent_token()
    if not token or token == "TOKEN_NAO_CONFIGURADO":
        token = secrets.token_hex(16)
        server.set_agent_token(token)
        db.session.commit()
    
    download_url = get_external_url('main.download_agent_script', server_id=server.id, rotate='false')
    installer_url = get_external_url('main.download_agent_installer', server_id=server.id)
    
    config = []
    config.append(f"# ==========================================")
    config.append(f"# OPÇÃO A: INSTALAÇÃO AUTOMÁTICA")
    config.append(f"# ==========================================")
    config.append(f"wget -O install_agent.sh {installer_url} && sudo bash install_agent.sh")
    config.append("")
    config.append(f"# ==========================================")
    config.append(f"# OPÇÃO B: CONFIGURAÇÃO MANUAL (Systemd)")
    config.append(f"# ==========================================")
    config.append("")
    config.append("[Unit]")
    config.append(f"Description=PostgreSQL Backup Agent ({server.name})")
    config.append("After=network.target")
    config.append("")
    config.append("[Service]")
    config.append("User=postgres")
    config.append("Group=postgres")
    config.append("WorkingDirectory=/opt/bkprest_agent")
    config.append(f"Environment=\"AGENT_TOKEN={token}\"")
    config.append("Environment=\"PG_BIN_DIR=/usr/bin\"")
    config.append("ExecStart=/usr/bin/python3 agent.py")
    config.append("Restart=always")
    config.append("RestartSec=10")
    config.append("")
    config.append("[Install]")
    config.append("WantedBy=multi-user.target")

    return jsonify({'config': "\n".join(config)})


@bp.route('/server/download_windows_agent_installer/<string:server_id>')
@login_required
def download_windows_agent_installer(server_id):
    """Gera um script PowerShell para instalação portátil do agente no Windows."""
    server = Server.query.get_or_404(server_id)
    
    token = server.get_agent_token()
    if not token or token == "TOKEN_NAO_CONFIGURADO":
        token = secrets.token_hex(16)
        server.set_agent_token(token)
        db.session.commit()
        
    agent_download_url = get_external_url('main.download_agent_script', server_id=server.id, rotate='false')
    
    ps_script = f"""<# :
@echo off
setlocal
set "PS_FILE=%TEMP%\\%~n0_%RANDOM%.ps1"
copy /y "%~f0" "%PS_FILE%" >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%PS_FILE%"
del "%PS_FILE%"
endlocal
pause
exit /b
#>
$AgentDir = "C:\\bkprest_agent"
$PythonUrl = "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip"
$AgentUrl = "{agent_download_url}"
$Token = "{token}"

Write-Host "--- Iniciando Configuração do Agente Portátil ---"
try {{
    $procs = Get-WmiObject Win32_Process -Filter "name='python.exe'"
    $stopped = $false
    foreach ($p in $procs) {{
        if ($p.CommandLine -like "*agent.py*") {{
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
            $stopped = $true
        }}
    }}
    if ($stopped) {{ Start-Sleep -Seconds 2 }}
}} catch {{}}

if (-not (Test-Path $AgentDir)) {{
    New-Item -ItemType Directory -Force -Path $AgentDir | Out-Null
}}
Set-Location $AgentDir

if (-not (Test-Path "$AgentDir\\python.exe")) {{
    Invoke-WebRequest -Uri $PythonUrl -OutFile "python.zip"
    Expand-Archive -Path "python.zip" -DestinationPath $AgentDir -Force
    Remove-Item "python.zip"
    
    $PthFile = Get-ChildItem "$AgentDir\\*._pth" | Select-Object -First 1
    if ($PthFile) {{
        $Content = Get-Content $PthFile.FullName
        $Content = $Content -replace "#import site", "import site"
        Set-Content $PthFile.FullName $Content
    }}
    
    Invoke-WebRequest -Uri "https://bootstrap.pypa.io/get-pip.py" -OutFile "get-pip.py"
    & ".\\python.exe" get-pip.py --no-warn-script-location
    & ".\\python.exe" -m pip install flask waitress --no-warn-script-location
}}

Invoke-WebRequest -Uri $AgentUrl -OutFile "agent.py"
$TokenPath = "$AgentDir\\token.secret"
[System.IO.File]::WriteAllText($TokenPath, "$Token", [System.Text.Encoding]::UTF8)

$BatContent = @"
@echo off
where sqlcmd >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERRO] 'sqlcmd' nao encontrado!
    pause
    exit /b 1
)
cd /d "$AgentDir"
".\\python.exe" agent.py
pause
"@
Set-Content "start_agent.bat" $BatContent
Write-Host "--- Concluído! ---"
"""
    return Response(
        ps_script,
        mimetype="application/x-bat",
        headers={"Content-Disposition": f"attachment;filename=install_agent_portable_{server.name.replace(' ', '_')}.bat"}
    )


@bp.route('/server/install_agent_remote/<string:server_id>', methods=['POST'])
@login_required
def install_agent_remote(server_id):
    """Instala o agente no servidor remoto via SSH."""
    server = Server.query.get_or_404(server_id)
    if not server.ssh_user:
        return jsonify({'status': 'error', 'message': 'Usuário SSH não configurado neste servidor.'}), 400

    try:
        if not paramiko: return jsonify({'status': 'error', 'message': 'Paramiko ausente.'}), 500
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        
        pkey = None
        ssh_key_content = server.get_ssh_key()
        if ssh_key_content:
            from io import StringIO
            for key_class in [paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey] + ([paramiko.DSSKey] if hasattr(paramiko, 'DSSKey') else []):
                try:
                    pkey = key_class.from_private_key(StringIO(ssh_key_content))
                    break
                except: continue
        
        client.connect(server.host, port=server.ssh_port, username=server.ssh_user, password=server.get_ssh_password(), pkey=pkey, timeout=20)
        
        install_cmd = "sudo apt-get update -qq && sudo apt-get install -y python3-pip || sudo yum install -y python3-pip"
        client.exec_command(install_cmd)
        
        stdin, stdout, stderr = client.exec_command("sudo pip3 install flask waitress")
        if stdout.channel.recv_exit_status() != 0:
             err = stderr.read().decode()
             if "error" in err.lower():
                  return jsonify({'status': 'error', 'message': f'Falha ao instalar libs Python: {err}'}), 500

        client.exec_command("sudo mkdir -p /opt/bkprest_agent")
        client.exec_command("sudo chown postgres:postgres /opt/bkprest_agent")

        sftp = client.open_sftp()
        with sftp.open('/tmp/agent.py', 'w') as f:
            f.write(AGENT_CODE_TEMPLATE)
        sftp.close()
        
        client.exec_command("sudo mv /tmp/agent.py /opt/bkprest_agent/agent.py")
        client.exec_command("sudo chown postgres:postgres /opt/bkprest_agent/agent.py")

        token = server.get_agent_token() or "TOKEN_NAO_CONFIGURADO"
        service_content = f"""[Unit]
Description=PostgreSQL Backup Agent ({server.name})
After=network.target
[Service]
User=postgres
Group=postgres
WorkingDirectory=/opt/bkprest_agent
Environment="AGENT_TOKEN={token}"
Environment="PG_BIN_DIR=/usr/bin"
ExecStart=/usr/bin/python3 agent.py
Restart=always
RestartSec=10
[Install]
WantedBy=multi-user.target
"""
        import base64
        b64_service = base64.b64encode(service_content.encode()).decode()
        client.exec_command(f"echo '{b64_service}' | base64 -d | sudo tee /etc/systemd/system/bkprest-agent.service")

        stdin, stdout, stderr = client.exec_command("sudo systemctl daemon-reload && sudo systemctl enable bkprest-agent && sudo systemctl restart bkprest-agent")
        if stdout.channel.recv_exit_status() != 0:
             return jsonify({'status': 'error', 'message': f'Falha ao iniciar serviço: {stderr.read().decode()}'}), 500

        client.close()
        return jsonify({'status': 'success', 'message': 'Agente instalado e iniciado com sucesso no servidor remoto!'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro na instalação remota: {str(e)}'}), 500


@bp.route('/test_agent_connection/<string:server_id>', methods=['POST'])
@login_required
def test_agent_connection(server_id):
    """Testa a conexão com o Agente Remoto."""
    server = Server.query.get_or_404(server_id)
    data = request.get_json() if request.is_json else request.form
    agent_url = data.get('agent_url') or server.agent_url
    agent_token = data.get('agent_token')
    
    if not agent_token:
        agent_token = server.get_agent_token()

    if not agent_url:
        return jsonify({'status': 'error', 'message': 'URL do Agente não configurada.'}), 400
    
    if not requests:
        return jsonify({'status': 'error', 'message': 'Biblioteca requests não instalada.'}), 500

    try:
        base_url = agent_url.rstrip('/')
        
        def try_connect(token_val):
            headers = {'X-Agent-Token': token_val} if token_val else {}
            return requests.get(f"{base_url}/status", headers=headers, timeout=5)

        response = try_connect(agent_token)
        new_token_found = None
        if response.status_code == 401:
            db_token = server.get_agent_token()
            if db_token and db_token != agent_token:
                retry_response = try_connect(db_token)
                if retry_response.status_code == 200:
                    response = retry_response
                    new_token_found = db_token
        
        if response.status_code == 200:
            data_resp = response.json()
            msg = f"Agente Online! Versão: {data_resp.get('version', 'N/A')}, OS: {data_resp.get('os', 'N/A')}"
            if new_token_found:
                msg += " (Token sincronizado automaticamente)"
            return jsonify({'status': 'success', 'message': msg, 'new_token': new_token_found})
        elif response.status_code == 401:
            try:
                err_data = response.json()
                detail = err_data.get('details', 'Token inválido.')
            except:
                detail = 'Token inválido.'
            return jsonify({'status': 'error', 'message': f'Falha de autenticação: {detail}'}), 401
        else:
            return jsonify({'status': 'error', 'message': f'O agente respondeu com erro HTTP {response.status_code}.'}), 500
    except requests.exceptions.ConnectionError as e:
        msg = f'Não foi possível conectar ao agente em {base_url}.'
        if 'localhost' in base_url or '127.0.0.1' in base_url:
            msg += " (DICA: Se você usa Docker, 'localhost' refere-se ao container. Use o IP da máquina host)."
        return jsonify({'status': 'error', 'message': f'{msg} Detalhe técnico: {e}'}), 500
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao testar agente: {str(e)}'}), 500


def delete_server_and_dependencies(server):
    """
    Remove um servidor e todos os seus registros dependentes em ordem segura
    de chaves estrangeiras para evitar ForeignKeyViolation no PostgreSQL.
    Preserva o histórico de restores desvinculando backup_id/server_id (SET NULL)
    sempre que o schema permitir.
    """
    from sqlalchemy import or_
    from sqlalchemy.exc import IntegrityError
    from app.models import (
        Backup,
        BackupDetail,
        BackupExplorer,
        Migration,
        Restore,
        SandboxTest,
        Schedule,
        ServerSpecsHistory,
        TableExport,
        user_schedules,
        user_servers,
    )

    server_id = server.id
    schedule_ids_subq = (
        db.session.query(Schedule.id)
        .filter(Schedule.server_id == server_id)
        .scalar_subquery()
    )
    backup_ids_subq = (
        db.session.query(Backup.id)
        .filter(Backup.server_id == server_id)
        .scalar_subquery()
    )

    # 1. Remove vínculos M2M de permissões (lazy='dynamic' não faz cascade automático)
    db.session.execute(
        user_servers.delete().where(user_servers.c.server_id == server_id)
    )
    db.session.execute(
        user_schedules.delete().where(user_schedules.c.schedule_id.in_(schedule_ids_subq))
    )

    # 2. Desvincula backups de agendamentos deste servidor antes de remover schedules/backups
    Backup.query.filter(Backup.schedule_id.in_(schedule_ids_subq)).update(
        {'schedule_id': None}, synchronize_session=False
    )

    # 3. Trata dependências dos backups deste servidor
    try:
        with db.session.begin_nested():
            Restore.query.filter(Restore.backup_id.in_(backup_ids_subq)).update(
                {'backup_id': None}, synchronize_session=False
            )
    except IntegrityError:
        Restore.query.filter(Restore.backup_id.in_(backup_ids_subq)).delete(
            synchronize_session=False
        )

    Backup.query.filter(Backup.parent_backup_id.in_(backup_ids_subq)).update(
        {'parent_backup_id': None}, synchronize_session=False
    )
    SandboxTest.query.filter(SandboxTest.backup_id.in_(backup_ids_subq)).delete(
        synchronize_session=False
    )
    BackupExplorer.query.filter(BackupExplorer.backup_id.in_(backup_ids_subq)).delete(
        synchronize_session=False
    )
    BackupDetail.query.filter(BackupDetail.backup_id.in_(backup_ids_subq)).delete(
        synchronize_session=False
    )
    Backup.query.filter(Backup.server_id == server_id).delete(
        synchronize_session=False
    )

    # 4. Trata dependências diretas do servidor
    try:
        with db.session.begin_nested():
            Restore.query.filter(Restore.server_id == server_id).update(
                {'server_id': None}, synchronize_session=False
            )
    except IntegrityError:
        Restore.query.filter(Restore.server_id == server_id).delete(
            synchronize_session=False
        )

    Migration.query.filter(
        or_(
            Migration.source_server_id == server_id,
            Migration.destination_server_id == server_id,
        )
    ).delete(synchronize_session=False)
    TableExport.query.filter(TableExport.server_id == server_id).delete(
        synchronize_session=False
    )
    ServerSpecsHistory.query.filter(ServerSpecsHistory.server_id == server_id).delete(
        synchronize_session=False
    )
    Schedule.query.filter(Schedule.server_id == server_id).delete(
        synchronize_session=False
    )

    # 5. Expira coleções em cache na sessão antes de deletar o Server
    db.session.flush()
    db.session.expire(server)
    db.session.delete(server)


@bp.route('/server/delete/<string:server_id>', methods=['POST'])
@login_required
def delete_server(server_id):
    from flask import current_app
    server = Server.query.get_or_404(server_id)
    server_name = server.name
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.is_json

    try:
        audit_log = AuditLog(
            user_id=current_user.id,
            action='delete_server',
            target_type='Server',
            target_id=server_id,
            details={'name': server_name},
        )
        db.session.add(audit_log)
        delete_server_and_dependencies(server)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception(f"Erro ao excluir servidor {server_id} ({server_name}): {e}")
        if is_ajax:
            return jsonify({'status': 'error', 'message': f'Erro ao excluir servidor: {str(e)}'}), 500
        flash(f'Erro ao excluir servidor: {str(e)}', 'error')
        return redirect(url_for('main.index'))

    if is_ajax:
        return jsonify({'status': 'success', 'message': f'Servidor "{server_name}" excluído com sucesso.'})

    flash('Servidor excluído com sucesso.', 'success')
    return redirect(url_for('main.index'))
