import os
import secrets
from flask import request, render_template, redirect, url_for, flash, current_app
from flask_login import login_user, logout_user, login_required, current_user
from sqlalchemy import create_engine
from sqlalchemy.orm import joinedload
from configparser import ConfigParser

try:
    from ldap3 import Server as LdapServer, Connection, ALL, NTLM
except ImportError:
    LdapServer = Connection = ALL = NTLM = None

from app.models import db, User, Role, LdapGroupMapping
from app.config_utils import get_config
from . import bp, CONFIG_FILE, CONFIG_LOCK_FILE, is_configured

@bp.route('/setup', methods=['GET', 'POST'])
def setup_config():
    # Se a DATABASE_URL está configurada via variável de ambiente, o setup manual não é necessário.
    if os.environ.get('DATABASE_URL'):
        flash('A aplicação já está configurada para usar um banco de dados externo.', 'info')
        return redirect(url_for('main.login'))

    if is_configured() and request.args.get('force') != 'true':
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        form_data = request.form
        conn_string = f"postgresql+psycopg://{form_data['user']}:{form_data['password']}@{form_data['host']}:{form_data['port']}/{form_data['dbname']}"
        
        try:
            engine = create_engine(conn_string)
            with engine.connect() as connection:
                pass # Connection successful

            # Save config.ini
            config = ConfigParser()
            config['postgres'] = {'conn_string': conn_string}
            with open(CONFIG_FILE, 'w') as configfile:
                config.write(configfile)

            # Create lock file
            with open(CONFIG_LOCK_FILE, 'w') as f:
                f.write('configured')

            # Now that config is saved, create the database tables
            with current_app.app_context():
                db.create_all()

            return render_template('setup_config.html', success=True, form_data=form_data)

        except Exception as e:
            error_message = f"Falha ao conectar ao banco de dados: {e}"
            return render_template('setup_config.html', error=error_message, form_data=form_data)

    return render_template('setup_config.html', form_data={})

@bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = User.query.filter_by(username=username).first()
        if user is None or not user.check_password(password):
            flash('Usuário ou senha inválidos.', 'error')
            return redirect(url_for('main.login'))
        login_user(user, remember=True)
        return redirect(url_for('main.index'))
    
    # Verifica se o SSO está habilitado para mostrar o link na tela de login
    sso_enabled = get_config('ldap_enabled', 'False') == 'True'
    return render_template('login.html', sso_enabled=sso_enabled)

@bp.route('/login/sso', methods=['GET', 'POST'])
def login_sso():
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    sso_enabled = get_config('ldap_enabled', 'False') == 'True'
    if not sso_enabled:
        flash('O login Single Sign-On não está habilitado.', 'error')
        return redirect(url_for('main.login'))

    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')

        if not LdapServer:
            flash('Integração LDAP/AD habilitada, mas a biblioteca ldap3 não está instalada.', 'error')
            return render_template('login_sso.html')

        try:
            ldap_server_val = get_config('ldap_server', '')
            ldap_port_val = int(get_config('ldap_port', '389'))
            ldap_use_ssl_val = get_config('ldap_use_ssl', 'False') == 'True'
            ldap_base_dn_val = get_config('ldap_base_dn', '')
            
            user_dn_for_bind = username
            # Auto-append domain if not present (e.g., user -> user@domain.com)
            if '@' not in username and '\\' not in username:
                domain_part = '.'.join([part.replace('dc=', '') for part in ldap_base_dn_val.split(',') if 'dc=' in part.lower()])
                if domain_part:
                    user_dn_for_bind = f"{username}@{domain_part}"

            server = LdapServer(ldap_server_val, port=ldap_port_val, use_ssl=ldap_use_ssl_val, get_info=ALL)
            conn = Connection(server, user=user_dn_for_bind, password=password, authentication=NTLM if '\\' in user_dn_for_bind else None, auto_bind=True)
            
            if conn.bound:
                # --- INÍCIO DA SINCRONIZAÇÃO DE GRUPOS ---
                plain_username = username.split('@')[0] if '@' in username else (username.split('\\')[1] if '\\' in username else username)
                search_filter = f'(sAMAccountName={plain_username})'
                
                conn.search(search_base=ldap_base_dn_val, search_filter=search_filter, attributes=['memberOf'])

                user_groups = []
                if conn.entries:
                    user_entry = conn.entries[0]
                    if 'memberOf' in user_entry:
                        user_groups = user_entry.memberOf.values

                mappings = LdapGroupMapping.query.options(joinedload(LdapGroupMapping.role)).all()
                mapping_dict = {m.ldap_group_dn.lower(): m.role for m in mappings}
                
                user_roles_to_assign = set()
                for group_dn in user_groups:
                    if group_dn.lower() in mapping_dict:
                        user_roles_to_assign.add(mapping_dict[group_dn.lower()])
                # --- FIM DA SINCRONIZAÇÃO DE GRUPOS ---

                user = User.query.filter_by(username=plain_username).first()
                if user is None: # Se usuário não existe, cria
                    user = User(username=plain_username)
                    user.set_password(secrets.token_urlsafe(16))
                    db.session.add(user)
                    flash('Usuário SSO autenticado e provisionado localmente.', 'info')
                
                # --- ATRIBUIÇÃO DE ROLES ---
                if user_roles_to_assign:
                    user.roles = list(user_roles_to_assign)
                    flash(f'Papéis sincronizados via AD: {", ".join([r.name for r in user.roles])}', 'success')
                elif not user.roles: # Só atribui default se o usuário não tiver nenhum papel
                    default_role = Role.query.filter_by(default=True).first()
                    if default_role:
                        user.roles.append(default_role)
                        flash('Nenhum mapeamento de grupo encontrado. Atribuído papel padrão.', 'info')
                
                user.ldap_dn = conn.user
                db.session.commit()
                login_user(user, remember=True)
                conn.unbind()
                return redirect(url_for('main.index'))
            else:
                flash('Credenciais de Single Sign-On inválidas.', 'warning')
        except Exception as e:
            flash(f'Erro na autenticação SSO: {e}', 'error')
            current_app.logger.error(f"SSO/LDAP Auth Error: {e}")

    return render_template('login_sso.html')

@bp.route('/logout')
@login_required
def logout():
    logout_user()
    flash('Você foi desconectado.', 'success')
    return redirect(url_for('main.login'))
