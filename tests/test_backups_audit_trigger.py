import os
import unittest
from unittest.mock import MagicMock

from app.services.audit_trigger import (
    AUDIT_FUNCTION_NAME,
    AUDIT_TRIGGER_NAME,
    build_backups_audit_trigger_sql,
    ensure_backups_audit_trigger,
    is_postgres_session,
    set_backup_audit_context,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


class TestBackupsAuditAndUiRestrictions(unittest.TestCase):
    def test_mark_success_hidden_in_backups_and_schedules_ui(self):
        with open(os.path.join(REPO_ROOT, 'app', 'static', 'js', 'backups.js'), 'r', encoding='utf-8') as f:
            backups_js = f.read()
        self.assertNotIn('mark-success-backup-btn', backups_js)
        self.assertNotIn('Marcar Sucesso', backups_js)
        self.assertNotIn('delete-backup-btn', backups_js)

        with open(os.path.join(REPO_ROOT, 'app', 'templates', 'backup_details.html'), 'r', encoding='utf-8') as f:
            backup_details_html = f.read()
        self.assertNotIn('Alterar Status', backup_details_html)
        self.assertNotIn('changeBackupStatus', backup_details_html)

        with open(os.path.join(REPO_ROOT, 'app', 'static', 'js', 'schedules.js'), 'r', encoding='utf-8') as f:
            schedules_js = f.read()
        self.assertNotIn('Marcar Sucesso', schedules_js)
        self.assertNotIn('mark-success', schedules_js)

    def test_build_trigger_sql_contains_portal_fields_and_schema(self):
        stmts = build_backups_audit_trigger_sql(schema='projeto')
        self.assertEqual(len(stmts), 3)
        fn_ddl, drop_ddl, create_ddl = stmts

        self.assertIn(f'CREATE OR REPLACE FUNCTION "projeto".{AUDIT_FUNCTION_NAME}()', fn_ddl)
        self.assertIn('to_jsonb(OLD) IS NOT DISTINCT FROM to_jsonb(NEW)', fn_ddl)
        self.assertNotIn('OLD IS NOT DISTINCT FROM NEW', fn_ddl)
        self.assertIn("(v_changes - 'size_bytes' - 'percentage')", fn_ddl)
        self.assertIn('TG_TABLE_SCHEMA', fn_ddl)
        self.assertIn("app.current_user_id", fn_ddl)
        self.assertIn("app.audit_action", fn_ddl)
        self.assertIn("delete_backup", fn_ddl)
        self.assertIn("'filename'", fn_ddl)
        self.assertIn("'Backup'", fn_ddl)
        self.assertIn(f'DROP TRIGGER IF EXISTS {AUDIT_TRIGGER_NAME} ON "projeto".backups;', drop_ddl)
        self.assertIn(f'AFTER UPDATE OR DELETE ON "projeto".backups', create_ddl)

    def test_build_trigger_sql_rejects_invalid_schema_name(self):
        with self.assertRaises(ValueError):
            build_backups_audit_trigger_sql(schema='projeto; DROP TABLE backups;--')
        with self.assertRaises(ValueError):
            build_backups_audit_trigger_sql(schema='')

    def test_set_backup_audit_context_sqlite_noop(self):
        session = MagicMock()
        bind = MagicMock()
        bind.dialect.name = 'sqlite'
        session.get_bind.return_value = bind

        self.assertFalse(is_postgres_session(session))
        self.assertFalse(set_backup_audit_context(session, user_id=1, action='delete_backup'))
        session.execute.assert_not_called()

    def test_set_backup_audit_context_postgres_sets_local_vars(self):
        session = MagicMock()
        bind = MagicMock()
        bind.dialect.name = 'postgresql'
        session.get_bind.return_value = bind

        self.assertTrue(is_postgres_session(session))
        result = set_backup_audit_context(session, user_id=7, action='delete_backup', source='portal')
        self.assertTrue(result)
        self.assertEqual(session.execute.call_count, 3)

        calls = [(str(c.args[0]), c.args[1]) for c in session.execute.call_args_list]
        self.assertIn(("SELECT set_config('app.current_user_id', :val, true)", {'val': '7'}), calls)
        self.assertIn(("SELECT set_config('app.audit_action', :val, true)", {'val': 'delete_backup'}), calls)
        self.assertIn(("SELECT set_config('app.audit_source', :val, true)", {'val': 'portal'}), calls)

    def test_ensure_backups_audit_trigger_skips_non_postgres(self):
        engine = MagicMock()
        engine.dialect.name = 'sqlite'
        self.assertFalse(ensure_backups_audit_trigger(engine))

    def test_ensure_backups_audit_trigger_executes_ddl_on_postgres(self):
        engine = MagicMock()
        engine.dialect.name = 'postgresql'
        conn = MagicMock()
        engine.connect.return_value.__enter__.return_value = conn

        # 1: schema 'projeto'; 2: audit_logs exists; 3: SET LOCAL lock_timeout; 4: fn_ddl;
        # 5: trigger_exists -> None; 6: drop_ddl; 7: create_ddl
        conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value=('projeto',))),
            MagicMock(fetchone=MagicMock(return_value=(1,))),
            MagicMock(),
            MagicMock(),
            MagicMock(fetchone=MagicMock(return_value=None)),
            MagicMock(),
            MagicMock(),
        ]

        self.assertTrue(ensure_backups_audit_trigger(engine))
        self.assertEqual(conn.execute.call_count, 7)
        conn.commit.assert_called_once()

    def test_ensure_backups_audit_trigger_skips_recreate_when_trigger_exists(self):
        engine = MagicMock()
        engine.dialect.name = 'postgresql'
        conn = MagicMock()
        engine.connect.return_value.__enter__.return_value = conn

        # trigger_exists returns (1,) -> should NOT run DROP/CREATE TRIGGER (avoids table lock)
        conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value=('projeto',))),
            MagicMock(fetchone=MagicMock(return_value=(1,))),
            MagicMock(),
            MagicMock(),
            MagicMock(fetchone=MagicMock(return_value=(1,))),
        ]

        self.assertTrue(ensure_backups_audit_trigger(engine))
        self.assertEqual(conn.execute.call_count, 5)
        conn.commit.assert_called_once()


if __name__ == '__main__':
    unittest.main()
