import requests
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from app.config_utils import get_config

def send_generic_notification(title, message, level="INFO", color="28a745"):
    """Envia uma notificação genérica para os canais configurados (Teams e E-mail)."""
    webhook_url = get_config('teams_webhook_url', None)
    if webhook_url and webhook_url.strip():
        payload = {
            "type": "message",
            "attachments": [
                {
                    "contentType": "application/vnd.microsoft.card.adaptive",
                    "content": {
                        "type": "AdaptiveCard", "version": "1.2", "msteams": {"width": "Full"},
                        "body": [
                            {"type": "TextBlock", "text": title, "size": "Large", "weight": "Bolder", "color": "attention" if color == "dc3545" else "good"},
                            {"type": "TextBlock", "text": message, "wrap": True}
                        ]
                    }
                }
            ]
        }
        try:
            requests.post(webhook_url, json=payload, timeout=10)
        except Exception as e:
            print(f"Erro ao enviar notificação Teams: {e}")

    # Envio de E-mail (SMTP)
    smtp_server = get_config('smtp_server', None)
    smtp_port = get_config('smtp_port', 587)
    smtp_user = get_config('smtp_user', None)
    smtp_password = get_config('smtp_password', None)
    smtp_receiver = get_config('smtp_receiver', None)

    if smtp_server and smtp_receiver:
        try:
            msg = MIMEMultipart()
            msg['From'] = smtp_user or "alertas@backupmanager.local"
            msg['To'] = smtp_receiver
            msg['Subject'] = title

            body = f"<h2>{title}</h2><p>{message.replace(chr(10), '<br>')}</p>"
            msg.attach(MIMEText(body, 'html'))

            server = smtplib.SMTP(smtp_server, int(smtp_port))
            server.starttls()
            if smtp_user and smtp_password:
                server.login(smtp_user, smtp_password)
            server.send_message(msg)
            server.quit()
            print("Notificação por e-mail enviada com sucesso.")
        except Exception as e:
            print(f"Erro ao enviar e-mail (SMTP): {e}")

def send_notification(backup_obj):
    """
    Envia notificações sobre o status do backup para os canais configurados.
    """
    # Define a cor do card com base no status
    if backup_obj.status == 'Success':
        color = "28a745" # Verde
        title = f"✅ Sucesso no Backup: {backup_obj.database_name}"
    elif backup_obj.status == 'Failed':
        color = "dc3545" # Vermelho
        title = f"❌ Falha no Backup: {backup_obj.database_name}"
    else:
        return # Não notifica para outros status

    # Detalhes do Backup
    message = f"**Servidor:** {backup_obj.server.name if backup_obj.server else 'N/A'}\n"
    message += f"**Banco de Dados:** {backup_obj.database_name}\n"
    message += f"**Status:** {backup_obj.status}\n"
    message += f"**Duração:** {backup_obj.duration or 'N/A'}\n"
    
    if backup_obj.status == 'Failed' and backup_obj.error_details:
        message += f"\n**Erro:**\n{backup_obj.error_details}"

    webhook_url = get_config('teams_webhook_url', None)
    if webhook_url and webhook_url.strip():
        facts = [
            {"name": "Servidor:", "value": backup_obj.server.name if backup_obj.server else "N/A"},
            {"name": "Banco de Dados:", "value": backup_obj.database_name},
            {"name": "Status:", "value": backup_obj.status},
            {"name": "Duração:", "value": backup_obj.duration or "N/A"},
        ]
        if backup_obj.status == 'Failed' and backup_obj.error_details:
            facts.append({"name": "Erro:", "value": backup_obj.error_details})

        payload = {
            "type": "message",
            "attachments": [{
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "type": "AdaptiveCard", "version": "1.2", "msteams": {"width": "Full"},
                    "body": [
                        {"type": "TextBlock", "text": title, "size": "Large", "weight": "Bolder", "color": "attention" if backup_obj.status == 'Failed' else "good"},
                        {"type": "FactSet", "facts": facts}
                    ]
                }
            }]
        }
        try:
            requests.post(webhook_url, json=payload, timeout=10)
        except requests.exceptions.RequestException as e:
            print(f"Erro ao enviar notificação para o Teams: {e}")

    # Envio de E-mail (SMTP)
    smtp_server = get_config('smtp_server', None)
    smtp_port = get_config('smtp_port', 587)
    smtp_user = get_config('smtp_user', None)
    smtp_password = get_config('smtp_password', None)
    smtp_receiver = get_config('smtp_receiver', None)

    if smtp_server and smtp_receiver:
        try:
            msg = MIMEMultipart()
            msg['From'] = smtp_user or "alertas@backupmanager.local"
            msg['To'] = smtp_receiver
            msg['Subject'] = title
            
            html_body = f"""
            <h3>{title}</h3>
            <ul>
                <li><b>Servidor:</b> {backup_obj.server.name if backup_obj.server else "N/A"}</li>
                <li><b>Banco:</b> {backup_obj.database_name}</li>
                <li><b>Status:</b> {backup_obj.status}</li>
                <li><b>Duração:</b> {backup_obj.duration or "N/A"}</li>
            </ul>
            """
            if backup_obj.status == 'Failed' and backup_obj.error_details:
                html_body += f"<p><b>Erro:</b><br>{backup_obj.error_details.replace(chr(10), '<br>')}</p>"
                
            msg.attach(MIMEText(html_body, 'html'))

            server = smtplib.SMTP(smtp_server, int(smtp_port))
            server.starttls()
            if smtp_user and smtp_password:
                server.login(smtp_user, smtp_password)
            server.send_message(msg)
            server.quit()
        except Exception as e:
            print(f"Erro ao enviar e-mail de status (SMTP): {e}")