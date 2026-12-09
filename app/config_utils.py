from configparser import ConfigParser, NoSectionError
import os
from flask import current_app, has_app_context

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
CONFIG_FILE = os.path.join(BASE_DIR, 'config.ini')

def get_config(key, default):
    # 1. Prioridade: Tenta buscar no banco de dados de forma segura
    if has_app_context():
        try:
            from .models import db, SystemSetting
            # Usa session.get para maior performance e precisão
            setting = db.session.get(SystemSetting, key)
            if setting:
                # Padronização de palavras-chave sensíveis (apenas segredos reais)
                sensitive_keywords = ['api_key', 'secret', 'token', 'password', 'endpoint', 'deployment']
                if any(s in key.lower() for s in sensitive_keywords):
                    val = setting.get_value()
                else:
                    val = setting.value
                
                # Retorna apenas se tivermos um valor descriptografado real e não for um placeholder
                if val and "PLACEHOLDER_" not in str(val).upper():
                    return val
        except Exception:
            pass 

    # 2. Fallback: Lê do arquivo config.ini
    config = ConfigParser()
    config.read(CONFIG_FILE)
    try:
        if config.has_option('system', key):
            val = config.get('system', key)
            if val is not None and val != "" and "PLACEHOLDER_" not in str(val).upper():
                return val
    except (NoSectionError, Exception):
        pass
        
    return default

def save_config(key, value):
    # 1. Persiste no Banco de Dados (Criptografado se sensível)
    if has_app_context():
        try:
            from .models import db, SystemSetting
            setting = db.session.get(SystemSetting, key)
            if not setting:
                setting = SystemSetting(key=key)
                db.session.add(setting)
            
            # Garante que apenas segredos sejam criptografados
            sensitive_keywords = ['api_key', 'secret', 'token', 'password', 'endpoint', 'deployment']
            if any(s in key.lower() for s in sensitive_keywords):
                setting.set_value(value)
            else:
                setting.value = str(value)
            
            db.session.commit()
        except Exception as e:
            print(f"Erro ao salvar config '{key}' no DB: {e}")

    # 2. Sincroniza no config.ini para compatibilidade de boot
    try:
        config = ConfigParser()
        config.read(CONFIG_FILE)
        if not config.has_section('system'):
            config.add_section('system')
        config.set('system', key, str(value))
        with open(CONFIG_FILE, 'w') as configfile:
            config.write(configfile)
    except Exception as e:
        current_app.logger.warning(f"Não foi possível sincronizar config.ini (Permissão?): {e}")

def save_configs(config_dict):
    """Salva múltiplas configurações de uma vez para evitar múltiplas escritas no disco."""
    # 1. Salva em lote no DB
    if has_app_context():
        try:
            from .models import db, SystemSetting
            sensitive_keywords = ['api_key', 'secret', 'token', 'password', 'endpoint', 'deployment']
            for key, value in config_dict.items():
                setting = db.session.get(SystemSetting, key)
                if not setting:
                    setting = SystemSetting(key=key)
                    db.session.add(setting)
                if any(s in key.lower() for s in sensitive_keywords):
                    setting.set_value(value)
                else:
                    setting.value = str(value)
            db.session.commit()
        except Exception as e:
            current_app.logger.error(f"Erro ao salvar configs no DB: {e}")

    # 2. Salva em lote no arquivo
    try:
        config = ConfigParser()
        config.read(CONFIG_FILE)
        if not config.has_section('system'):
            config.add_section('system')
        for key, value in config_dict.items():
            config.set('system', key, str(value))
        with open(CONFIG_FILE, 'w') as configfile:
            config.write(configfile)
    except Exception as e:
        print(f"Erro ao salvar arquivo config: {e}")