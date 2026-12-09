import os

try:
    from google import genai
except ImportError:
    genai = None

try:
    from openai import AzureOpenAI
except ImportError:
    AzureOpenAI = None

def get_ai_client_service():
    """Retorna o cliente de IA configurado (Azure ou Gemini)."""
    # Usa o helper centralizado de ai_routes para garantir consistência
    from ..ai_routes import _get_ai_client_helper
    client, _ = _get_ai_client_helper()
    return client

def analyze_error_with_ai(log_content):
    """Usa IA para analisar erro e decidir se deve retentar."""
    client = get_ai_client_service()
    if not client: return "IA não configurada.", False

    prompt = f"""
    Analise este log de erro de backup PostgreSQL. Identifique a causa raiz.
    Se for um erro transiente (rede, lock, timeout) ou corrigível automaticamente, responda com 'RETRY: <motivo>'.
    Se for erro fatal (senha, configuração), responda 'FATAL: <motivo>'.
    Log: {log_content[-2000:]}
    """
    try:
        from ..config_utils import get_config as get_config_service
        if genai and isinstance(client, genai.Client):
            response = client.models.generate_content(model='gemini-2.0-flash', contents=prompt)
            text = response.text
        else:
            deployment = get_config_service('azure_deployment', os.environ.get('AZURE_OPENAI_DEPLOYMENT'))
            response = client.chat.completions.create(model=deployment, messages=[{"role": "user", "content": prompt}])
            text = response.choices[0].message.content
        
        should_retry = "RETRY:" in text
        return text, should_retry
    except Exception as e:
        return f"Erro na análise de IA: {e}", False

def analyze_sandbox_result(log_content):
    """Usa IA para gerar um relatório de certificação do teste de sandbox."""
    client = get_ai_client_service()
    if not client: return "IA não configurada para análise."

    prompt = f"""
    Atue como um Auditor de QA de Banco de Dados. Analise o log de execução de um Teste de Recuperabilidade (Sandbox) abaixo.
    
    O teste consiste em:
    1. Criação de banco temporário.
    2. Restore do backup.
    3. Validação de contagem de linhas (Origem vs Destino).
    
    LOG:
    {log_content}
    
    TAREFA:
    Gere um parecer técnico curto e formal (Certificado de Validação).
    - Se houve sucesso: Confirme a integridade e a recuperabilidade dos dados.
    - Se houve falha: Aponte o ponto exato da falha e a gravidade.
    - Se houver divergência de linhas: Analise se é aceitável ou crítica.
    
    Responda em Markdown.
    """
    try:
        from ..config_utils import get_config as get_config_service
        if genai and isinstance(client, genai.Client):
            response = client.models.generate_content(model='gemini-2.0-flash', contents=prompt)
            return response.text
        else:
            deployment = get_config_service('azure_deployment', os.environ.get('AZURE_OPENAI_DEPLOYMENT'))
            response = client.chat.completions.create(model=deployment, messages=[{"role": "user", "content": prompt}])
            return response.choices[0].message.content
    except Exception as e:
        return f"Erro na análise de IA: {e}"
