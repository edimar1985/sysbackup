import datetime
import unittest
from uuid import uuid4
from unittest.mock import MagicMock, patch

from app import create_app
from app.models import AuditLog, Log, Restore, Server, User, db
from app.restores import _parse_pg_recovery_log_events
from app.tasks.restore import (
    _extract_missing_preload_library,
    _filter_preload_libraries,
    _get_pg_library_package_candidates,
    _sanitize_remote_preload_libraries,
)


class FakeSSHChannel:
    def __init__(self, rc=0):
        self._rc = rc

    def recv_exit_status(self):
        return self._rc


class FakeSSHStream:
    def __init__(self, text="", rc=0):
        self._text = text
        self.channel = FakeSSHChannel(rc)

    def read(self):
        return self._text.encode('utf-8')


class TestRestoreSanitizationAndCompletion(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def test_extract_missing_preload_library_and_candidates(self):
        log_sample = (
            'Dec 07 18:52:59 host postgres[14292]: 2026-12-07 18:52:59.552 -03 [14292] '
            'FATAL:  could not access file "pg_cron": No such file or directory'
        )
        self.assertEqual(_extract_missing_preload_library(log_sample), 'pg_cron')
        self.assertIsNone(_extract_missing_preload_library('LOG: database system is ready'))

        rpm_cands, deb_cands = _get_pg_library_package_candidates('pg_cron', '18')
        self.assertIn('pg_cron_18', rpm_cands)
        self.assertIn('postgresql-18-cron', deb_cands)

        kept, removed, new_val = _filter_preload_libraries(
            "'pg_stat_statements, pg_cron, $libdir/pgaudit'", ['pg_cron']
        )
        self.assertEqual(kept, ['pg_stat_statements', '$libdir/pgaudit'])
        self.assertEqual(removed, ['pg_cron'])
        self.assertEqual(new_val, 'pg_stat_statements, $libdir/pgaudit')

    def test_sanitize_remote_preload_libraries_auto_installs_then_keeps(self):
        """Quando pg_cron falta, tenta instalar pg_cron_18 via dnf; se instalar com sucesso, mantém no conf."""
        installed_state = {'pg_cron': False}

        def fake_exec(cmd, timeout=None):
            if 'grep -E' in cmd and 'shared_preload_libraries' in cmd:
                return None, FakeSSHStream("shared_preload_libraries = 'pg_stat_statements, pg_cron'\n"), FakeSSHStream()
            if 'PG_VER=$(cat' in cmd:
                return None, FakeSSHStream("18|/usr/pgsql-18/lib\n"), FakeSSHStream()
            if 'pg_stat_statements.so' in cmd:
                return None, FakeSSHStream("OK\n"), FakeSSHStream()
            if 'pg_cron.so' in cmd:
                return None, FakeSSHStream("OK\n" if installed_state['pg_cron'] else "MISSING\n"), FakeSSHStream()
            if 'command -v dnf' in cmd:
                return None, FakeSSHStream("dnf\n"), FakeSSHStream()
            if 'dnf install -y' in cmd and 'pg_cron_18' in cmd:
                installed_state['pg_cron'] = True
                return None, FakeSSHStream("Complete!\n", rc=0), FakeSSHStream()
            return None, FakeSSHStream("", rc=0), FakeSSHStream()

        ssh = MagicMock()
        ssh.exec_command.side_effect = fake_exec
        logs = []

        removed = _sanitize_remote_preload_libraries(ssh, '/pgdata/data/default_data', log_callback=logs.append)
        self.assertEqual(removed, [])
        self.assertTrue(installed_state['pg_cron'])
        self.assertTrue(any('instalada automaticamente com sucesso' in l for l in logs))

    def test_sanitize_remote_preload_libraries_fallback_when_install_fails(self):
        """Se dnf falhar (sem repositório/internet), aplica fallback seguro removendo apenas a lib ausente."""
        written_cmds = []

        def fake_exec(cmd, timeout=None):
            if 'grep -E' in cmd and 'shared_preload_libraries' in cmd:
                return None, FakeSSHStream("shared_preload_libraries = 'pg_stat_statements, pg_cron'\n"), FakeSSHStream()
            if 'PG_VER=$(cat' in cmd:
                return None, FakeSSHStream("18|/usr/pgsql-18/lib\n"), FakeSSHStream()
            if 'pg_stat_statements.so' in cmd:
                return None, FakeSSHStream("OK\n"), FakeSSHStream()
            if 'pg_cron.so' in cmd:
                return None, FakeSSHStream("MISSING\n"), FakeSSHStream()
            if 'command -v dnf' in cmd:
                return None, FakeSSHStream("dnf\n"), FakeSSHStream()
            if 'dnf install -y' in cmd:
                return None, FakeSSHStream("", rc=1), FakeSSHStream("No match for argument: pg_cron_18")
            if 'postgresql.auto.conf' in cmd:
                written_cmds.append(cmd)
                return None, FakeSSHStream("", rc=0), FakeSSHStream()
            return None, FakeSSHStream("", rc=0), FakeSSHStream()

        ssh = MagicMock()
        ssh.exec_command.side_effect = fake_exec
        logs = []

        removed = _sanitize_remote_preload_libraries(ssh, '/pgdata/data/default_data', log_callback=logs.append)
        self.assertEqual(removed, ['pg_cron'])
        self.assertTrue(any('pg_stat_statements' in c and 'pg_cron' not in c for c in written_cmds))

    def test_complete_restore_endpoint_collects_live_pg_and_marks_success(self):
        srv_id = str(uuid4())
        task_id = str(uuid4())

        fake_pg_promoted = {
            'connection_method': 'ssh_psql',
            'host': '10.144.17.227',
            'port': 5432,
            'database_checked': 'postgres',
            'version': 'PostgreSQL 18.1 on x86_64-pc-linux-gnu',
            'in_recovery': False,
            'state_label': 'Promovido (Leitura/Escrita)',
            'postmaster_start_time': '08/12/2026 08:23:30',
            'current_timestamp': '08/12/2026 08:40:00',
            'lsn': 'C3E/AA3F6DF8',
            'last_xact_replay_timestamp': '07/12/2026 09:40:15',
            'databases': [
                {'name': 'postgres', 'size': '8 MB', 'size_bytes': 8388608},
                {'name': 'prd_br_swift', 'size': '46 GB', 'size_bytes': 49392123904},
            ],
            'total_databases': 2,
            'tablespaces': [
                {'oid': '1663', 'name': 'pg_default', 'location': '(padrão PGDATA)'},
                {'oid': '16393', 'name': 'ts_tempdata', 'location': '/pgdata/data/tablespaces/16393'},
            ],
        }
        fake_pg_recovery = dict(fake_pg_promoted, in_recovery=True, state_label='Em Recuperação (Somente Leitura)')

        with patch('app.routes.is_configured', return_value=True):
            with self.app.app_context():
                admin_user = User.query.filter_by(username='admin').first() or User.query.first()
                self.assertIsNotNone(admin_user)

                restore_id = None
                try:
                    srv = Server(
                        id=srv_id,
                        name=f'TMP_RESTORE_SRV_{srv_id[:6]}',
                        host='10.144.17.227',
                        port=5432,
                        username='postgres',
                        password_encrypted='dummy',
                        environment='PREPRD',
                        db_type='postgres',
                    )
                    db.session.add(srv)
                    db.session.flush()

                    rest = Restore(
                        task_id=task_id,
                        server_id=srv_id,
                        source_filename='ECS-PRD-RPL-PGDB-05_FULL_CLUSTER_20261207.zip',
                        new_db_name='ALL',
                        db_owner='postgres',
                        status='Failed',
                        percentage=87,
                        error_details='O serviço PostgreSQL falhou durante a inicialização (pg_cron).',
                        started_at=datetime.datetime.utcnow() - datetime.timedelta(hours=9),
                    )
                    db.session.add(rest)
                    db.session.commit()
                    restore_id = rest.id

                    client = self.app.test_client()
                    with client.session_transaction() as sess:
                        sess['_user_id'] = str(admin_user.id)
                        sess['_fresh'] = True

                    # 1. Quando ainda em recovery (sem force_in_recovery), retorna 409 com os dados coletados
                    with patch('app.restores._inspect_live_postgres_for_restore', return_value=fake_pg_recovery):
                        res_rec = client.post(
                            f'/restores/complete_restore/{restore_id}',
                            json={'force_in_recovery': False},
                        )
                        self.assertEqual(res_rec.status_code, 409)
                        rec_json = res_rec.get_json()
                        self.assertEqual(rec_json['status'], 'in_recovery')
                        self.assertEqual(rec_json['pg_info']['lsn'], 'C3E/AA3F6DF8')

                    # 2. Quando promovido (in_recovery=False), conclui (Success / 100%) usando horário exato do fim dos WALs
                    sample_pg_log = "\n".join([
                        '2026-12-08 08:20:00.100 -03 [106024] LOG:  starting PostgreSQL 18.1',
                        '2026-12-08 08:20:01.200 -03 [106032] LOG:  starting point-in-time recovery to 2026-12-07 09:40:16-03',
                        '2026-12-08 08:20:02.000 -03 [106032] LOG:  restored log file "0000000100000C3E000000A0" from archive',
                        '2026-12-08 08:23:38.664 -03 [106032] LOG:  restored log file "0000000100000C3E000000AB" from archive',
                        '2026-12-08 08:23:38.689 -03 [106032] LOG:  completed backup recovery with redo LSN C3E/A10002B8 and end LSN C3E/AA3F6DF8',
                        '2026-12-08 08:23:38.689 -03 [106032] LOG:  consistent recovery state reached at C3E/AA3F6DF8',
                        '2026-12-08 08:23:38.689 -03 [106024] LOG:  database system is ready to accept read-only connections',
                        '2026-12-08 08:30:10.000 -03 [106032] LOG:  redo done at C3E/AA999999',
                        '2026-12-08 08:30:11.000 -03 [106032] LOG:  archive recovery complete',
                        '2026-12-08 08:30:12.000 -03 [106024] LOG:  database system is ready to accept connections',
                    ])
                    parsed_timeline = _parse_pg_recovery_log_events(sample_pg_log)
                    self.assertEqual(parsed_timeline['wal_restored_count'], 2)
                    self.assertEqual(parsed_timeline['first_wal'], '0000000100000C3E000000A0')
                    self.assertEqual(parsed_timeline['last_wal'], '0000000100000C3E000000AB')
                    self.assertEqual(parsed_timeline['recovery_finished_at'], '08/12/2026 08:30:12')
                    self.assertEqual(parsed_timeline['recovery_phase_duration'], '0:10:12')

                    # Ajusta started_at para 07/12/2026 09:47:21-03 (12:47:21 UTC) para validar duração exata start -> WALs
                    rest.started_at = datetime.datetime(2026, 12, 7, 12, 47, 21)
                    db.session.commit()

                    with patch('app.restores._inspect_live_postgres_for_restore', return_value=fake_pg_promoted), \
                         patch('app.restores._collect_remote_pg_recovery_events', return_value=parsed_timeline):
                        res_ok = client.post(
                            f'/restores/complete_restore/{restore_id}',
                            json={'note': 'pg_cron_18 instalado e serviço reiniciado'},
                        )
                        self.assertEqual(res_ok.status_code, 200, msg=res_ok.get_data(as_text=True))
                        ok_json = res_ok.get_json()
                        self.assertEqual(ok_json['status'], 'success')
                        self.assertEqual(ok_json['restore']['status'], 'Success')
                        self.assertEqual(ok_json['restore']['percentage'], 100)
                        # 07/12 09:47:21-03 até 08/12 08:30:12-03 = 22:42:51
                        self.assertEqual(ok_json['restore']['duration'], '22:42:51')
                        self.assertEqual(ok_json['pg_info']['total_databases'], 2)
                        self.assertEqual(ok_json['pg_info']['wal_restored_count'], 2)
                        self.assertTrue(len(ok_json['pg_info']['recovery_events']) >= 5)

                    db.session.expire_all()
                    updated = db.session.get(Restore, restore_id)
                    self.assertEqual(updated.status, 'Success')
                    self.assertEqual(updated.percentage, 100)
                    self.assertIsNone(updated.error_details)
                    self.assertEqual(updated.finished_at, datetime.datetime(2026, 12, 8, 11, 30, 12))
                    self.assertEqual(updated.duration, '22:42:51')

                    log_rows = Log.query.filter_by(task_id=task_id).all()
                    self.assertTrue(any('VALIDAÇÃO MANUAL E CONCLUSÃO DE RESTORE' in r.message for r in log_rows))
                    self.assertTrue(any('prd_br_swift' in r.message for r in log_rows))
                    self.assertTrue(any('Sequência de Eventos do Recovery / WAL' in r.message for r in log_rows))
                finally:
                    db.session.rollback()
                    Log.query.filter_by(task_id=task_id).delete(synchronize_session=False)
                    if restore_id:
                        AuditLog.query.filter_by(target_id=str(restore_id), action='manual_complete_restore').delete(synchronize_session=False)
                        Restore.query.filter_by(id=restore_id).delete(synchronize_session=False)
                    Server.query.filter_by(id=srv_id).delete(synchronize_session=False)
                    db.session.commit()


if __name__ == '__main__':
    unittest.main()
