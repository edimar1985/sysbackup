import os
import importlib
import pkgutil

def load_plugins(app):
    """
    Varre o diretório app/plugins, importa os pacotes e chama a função 'init_plugin'
    se ela existir no __init__.py do plugin.
    """
    plugins_dir = os.path.join(app.root_path, 'plugins')
    
    if not os.path.exists(plugins_dir):
        os.makedirs(plugins_dir)

    # Itera sobre todas as pastas dentro de app/plugins
    for importer, package_name, ispkg in pkgutil.iter_modules([plugins_dir]):
        if ispkg:
            module_name = f"app.plugins.{package_name}"
            try:
                plugin_module = importlib.import_module(module_name)
                if hasattr(plugin_module, 'init_plugin'):
                    app.logger.info(f"Carregando plugin: {package_name}")
                    plugin_module.init_plugin(app)
            except Exception as e:
                app.logger.error(f"Erro ao carregar o plugin {package_name}: {e}")