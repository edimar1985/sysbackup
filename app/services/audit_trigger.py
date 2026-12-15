"""
Trigger PostgreSQL de auditoria para a tabela ``backups``.

Qualquer UPDATE (com alteração efetiva de dados) ou DELETE na tabela ``backups``
— realizado via portal, worker, limpeza de retenção ou SQL direto no banco —
grava automaticamente um registro na tabela ``audit_logs`` contendo o mesmo
contrato do portal (user_id, action, target_type='Backup', target_id,
details->>'filename', timestamp UTC) enriquecido com diff de campos alterados
e metadados da sessão PostgreSQL (db_user, client_addr, application_name, source).
"""

import re
from sqlalchemy import text

AUDIT_TRIGGER_NAME = 'trg_audit_backups_changes'
AUDIT_FUNCTION_NAME = 'audit_backups_changes'

_VALID_SCHEMA_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def _validate_schema_name(schema_name):
    if not schema_name or not _VALID_SCHEMA_RE.match(schema_name):
        raise ValueError(f"Nome de schema PostgreSQL inválido: {schema_name!r}")
    return schema_name


def build_backups_audit_trigger_sql(schema='public'):
    """Retorna os comandos DDL idempotentes para instalar função e trigger de auditoria em ``<schema>.backups``."""
    sch = _validate_schema_name(schema)
    fn_ddl = f"""
CREATE OR REPLACE FUNCTION "{sch}".{AUDIT_FUNCTION_NAME}()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_ctx_user_id INTEGER;
    v_user_id INTEGER;
    v_ctx_action TEXT;
    v_ctx_source TEXT;
    v_action TEXT;
    v_details JSONB;
    v_changes JSONB;
    v_old_json JSONB;
    v_new_json JSONB;
BEGIN
    IF TG_OP = 'UPDATE' AND to_jsonb(OLD) IS NOT DISTINCT FROM to_jsonb(NEW) THEN
        RETURN NEW;
    END IF;

    -- 1. Resolve user_id do contexto da aplicação (portal), quando disponível
    BEGIN
        v_ctx_user_id := NULLIF(current_setting('app.current_user_id', true), '')::INTEGER;
    EXCEPTION WHEN OTHERS THEN
        v_ctx_user_id := NULL;
    END;

    IF v_ctx_user_id IS NOT NULL THEN
        EXECUTE format('SELECT id FROM %I.users WHERE id = $1 LIMIT 1', TG_TABLE_SCHEMA)
        INTO v_user_id
        USING v_ctx_user_id;
    END IF;

    -- Fallback seguro para alterações diretas no banco / worker / retenção (respeita FK NOT NULL)
    IF v_user_id IS NULL THEN
        EXECUTE format(
            'SELECT id FROM %I.users '
            'ORDER BY CASE WHEN lower(username) = ''backup'' THEN 1 '
            '              WHEN lower(username) = ''admin'' THEN 2 '
            '              ELSE 3 END, id ASC LIMIT 1',
            TG_TABLE_SCHEMA
        )
        INTO v_user_id;
    END IF;

    IF v_user_id IS NULL THEN
        RETURN COALESCE(NEW, OLD);
    END IF;

    v_ctx_action := NULLIF(current_setting('app.audit_action', true), '');
    v_ctx_source := COALESCE(
        NULLIF(current_setting('app.audit_source', true), ''),
        CASE WHEN v_ctx_user_id IS NOT NULL THEN 'portal' ELSE 'database' END
    );

    IF TG_OP = 'DELETE' THEN
        v_action := COALESCE(v_ctx_action, 'delete_backup');
        v_details := jsonb_build_object(
            'filename', OLD.filename,
            'database_name', OLD.database_name,
            'server_id', OLD.server_id,
            'schedule_id', OLD.schedule_id,
            'mode', OLD.mode,
            'backup_type', OLD.backup_type,
            'status', OLD.status,
            'size_bytes', OLD.size_bytes,
            'created_at', OLD.created_at,
            'started_at', OLD.started_at,
            'finished_at', OLD.finished_at,
            'error_details', OLD.error_details,
            'operation', 'DELETE',
            'source', v_ctx_source,
            'db_user', current_user,
            'session_user', session_user,
            'client_addr', COALESCE(host(inet_client_addr()), 'local'),
            'application_name', NULLIF(current_setting('application_name', true), '')
        );
    ELSIF TG_OP = 'UPDATE' THEN
        IF v_ctx_action IS NOT NULL THEN
            v_action := v_ctx_action;
        ELSIF OLD.status IS DISTINCT FROM NEW.status THEN
            IF NEW.status = 'Paused' THEN
                v_action := 'pause_backup';
            ELSIF OLD.status = 'Paused' AND NEW.status = 'Running' THEN
                v_action := 'resume_backup';
            ELSE
                v_action := 'update_backup';
            END IF;
        ELSE
            v_action := 'update_backup';
        END IF;

        v_old_json := to_jsonb(OLD) - 'manifest_json';
        v_new_json := to_jsonb(NEW) - 'manifest_json';

        SELECT COALESCE(
            jsonb_object_agg(
                k,
                jsonb_build_object('old', v_old_json -> k, 'new', v_new_json -> k)
            ),
            '{{}}'::jsonb
        )
        INTO v_changes
        FROM jsonb_object_keys(v_old_json || v_new_json) AS k
        WHERE (v_old_json -> k) IS DISTINCT FROM (v_new_json -> k);

        IF (to_jsonb(OLD) -> 'manifest_json') IS DISTINCT FROM (to_jsonb(NEW) -> 'manifest_json') THEN
            v_changes := v_changes || jsonb_build_object(
                'manifest_json',
                jsonb_build_object('old', '<omitted>', 'new', '<updated>')
            );
        END IF;

        IF v_changes = '{{}}'::jsonb THEN
            RETURN NEW;
        END IF;

        -- Evita ruído de telemetria (atualizações periódicas de size_bytes/percentage
        -- enquanto o backup está em andamento Running -> Running sem alterar outros campos)
        IF OLD.status = 'Running'
           AND NEW.status = 'Running'
           AND (v_changes - 'size_bytes' - 'percentage') = '{{}}'::jsonb THEN
            RETURN NEW;
        END IF;

        v_details := jsonb_build_object(
            'filename', COALESCE(NEW.filename, OLD.filename),
            'database_name', COALESCE(NEW.database_name, OLD.database_name),
            'server_id', COALESCE(NEW.server_id, OLD.server_id),
            'mode', COALESCE(NEW.mode, OLD.mode),
            'backup_type', COALESCE(NEW.backup_type, OLD.backup_type),
            'old_status', OLD.status,
            'new_status', NEW.status,
            'changes', v_changes,
            'operation', 'UPDATE',
            'source', v_ctx_source,
            'db_user', current_user,
            'session_user', session_user,
            'client_addr', COALESCE(host(inet_client_addr()), 'local'),
            'application_name', NULLIF(current_setting('application_name', true), '')
        );
    ELSE
        RETURN COALESCE(NEW, OLD);
    END IF;

    EXECUTE format(
        'INSERT INTO %I.audit_logs (user_id, action, target_type, target_id, details, timestamp) '
        'VALUES ($1, $2, $3, $4, $5::json, timezone(''UTC'', clock_timestamp()))',
        TG_TABLE_SCHEMA
    )
    USING v_user_id, v_action, 'Backup', OLD.id::TEXT, v_details;

    RETURN COALESCE(NEW, OLD);
END;
$$;
""".strip()

    drop_ddl = f'DROP TRIGGER IF EXISTS {AUDIT_TRIGGER_NAME} ON "{sch}".backups;'
    create_ddl = (
        f'CREATE TRIGGER {AUDIT_TRIGGER_NAME} '
        f'AFTER UPDATE OR DELETE ON "{sch}".backups '
        f'FOR EACH ROW EXECUTE FUNCTION "{sch}".{AUDIT_FUNCTION_NAME}();'
    )
    return [fn_ddl, drop_ddl, create_ddl]


def is_postgres_session(session):
    """Retorna True se a sessão SQLAlchemy estiver conectada a um banco PostgreSQL."""
    try:
        bind = session.get_bind()
        return bind is not None and bind.dialect.name == 'postgresql'
    except Exception:
        return False


def set_backup_audit_context(session, user_id=None, action=None, source='portal'):
    """
    Configura variáveis locais de transação PostgreSQL (``set_config(..., true)``)
    consumidas pela trigger ``trg_audit_backups_changes``.

    Retorna True quando executado em PostgreSQL (indicando que a trigger
    registrará o evento atomicamente na tabela ``audit_logs``), ou False em
    outros bancos (ex: SQLite), permitindo fallback para inserção via ORM.
    """
    if not is_postgres_session(session):
        return False

    if user_id is not None:
        session.execute(
            text("SELECT set_config('app.current_user_id', :val, true)"),
            {'val': str(user_id)},
        )
    if action:
        session.execute(
            text("SELECT set_config('app.audit_action', :val, true)"),
            {'val': str(action)},
        )
    if source:
        session.execute(
            text("SELECT set_config('app.audit_source', :val, true)"),
            {'val': str(source)},
        )
    return True


def ensure_backups_audit_trigger(engine):
    """
    Instala/atualiza de forma idempotente a trigger de auditoria de UPDATE/DELETE
    na tabela ``backups`` em bancos PostgreSQL, detectando automaticamente o schema
    real onde ``backups`` e ``audit_logs`` residem (ex: ``projeto`` ou ``public``).
    """
    if engine is None or engine.dialect.name != 'postgresql':
        return False

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT n.nspname "
                "FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relname = 'backups' "
                "  AND c.relkind IN ('r', 'p') "
                "  AND pg_table_is_visible(c.oid) "
                "LIMIT 1"
            )
        ).fetchone()
        if not row:
            return False

        schema = row[0]
        audit_exists = conn.execute(
            text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = :schema AND table_name = 'audit_logs'"
            ),
            {'schema': schema},
        ).fetchone()
        if not audit_exists:
            return False

        stmts = build_backups_audit_trigger_sql(schema=schema)
        fn_ddl, drop_ddl, create_ddl = stmts

        # Atualiza a função (CREATE OR REPLACE FUNCTION não adquire lock na tabela backups)
        conn.execute(text("SET LOCAL lock_timeout = '3s'"))
        conn.execute(text(fn_ddl))

        # Só executa DROP/CREATE TRIGGER se a trigger ainda não existir (evita lock desnecessário em boot concorrente)
        trigger_exists = conn.execute(
            text(
                "SELECT 1 FROM pg_trigger t "
                "JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relname = 'backups' "
                "  AND t.tgname = :tgname AND NOT t.tgisinternal"
            ),
            {'schema': schema, 'tgname': AUDIT_TRIGGER_NAME},
        ).fetchone()

        if not trigger_exists:
            conn.execute(text(drop_ddl))
            conn.execute(text(create_ddl))

        conn.commit()
        return True
