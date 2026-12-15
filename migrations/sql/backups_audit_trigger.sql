-- Trigger de auditoria para a tabela backups (UPDATE e DELETE)
-- Grava automaticamente em audit_logs no mesmo formato utilizado pelo portal
-- (user_id, action, target_type='Backup', target_id, details->>'filename', timestamp UTC),
-- enriquecido com diff de campos alterados e metadados da sessão PostgreSQL.
--
-- Uso no schema de produção (projeto):
--   SET search_path TO projeto, public;
--   \i migrations/sql/backups_audit_trigger.sql

CREATE OR REPLACE FUNCTION audit_backups_changes()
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
            '{}'::jsonb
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

        IF v_changes = '{}'::jsonb THEN
            RETURN NEW;
        END IF;

        -- Evita ruído de telemetria (atualizações periódicas de size_bytes/percentage
        -- enquanto o backup está em andamento Running -> Running sem alterar outros campos)
        IF OLD.status = 'Running'
           AND NEW.status = 'Running'
           AND (v_changes - 'size_bytes' - 'percentage') = '{}'::jsonb THEN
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

DROP TRIGGER IF EXISTS trg_audit_backups_changes ON backups;
CREATE TRIGGER trg_audit_backups_changes
AFTER UPDATE OR DELETE ON backups
FOR EACH ROW
EXECUTE FUNCTION audit_backups_changes();
