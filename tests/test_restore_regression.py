import unittest
from unittest.mock import MagicMock, patch
import datetime

class TestPhysicalRestoreChainRegression(unittest.TestCase):
    """
    Teste de Regressao: Garante que restores de backups fisicos de cluster (FULL_CLUSTER)
    JAMAIS incluam backups logicos (ex: dumps do banco 'postgres' ou dumps 'ALL' de rotina)
    na cadeia de pg_combinebackup, mesmo que esses backups logicos tenham backup_type='full'.
    """

    @classmethod
    def setUpClass(cls):
        from app import create_app
        cls.app = create_app()
        cls.ctx = cls.app.app_context()
        cls.ctx.push()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()

    def setUp(self):
        self.server_id = 5

        # 1. Backup FULL fisico da semana (o pai verdadeiro)
        self.b_full_cluster = MagicMock()
        self.b_full_cluster.id = 100
        self.b_full_cluster.server_id = self.server_id
        self.b_full_cluster.filename = "ECS-PRE-RPL-PGDB-05_FULL_CLUSTER_20261006-170033.zip"
        self.b_full_cluster.backup_type = "full"
        self.b_full_cluster.mode = "physical"
        self.b_full_cluster.status = "Success"
        self.b_full_cluster.database_name = "FULL_CLUSTER"
        self.b_full_cluster.created_at = datetime.datetime(2026, 10, 6, 17, 0, 33)

        # 2. Dumps logicos que ocorrem entre o Full e o Diff
        self.b_logical_all = MagicMock()
        self.b_logical_all.id = 101
        self.b_logical_all.server_id = self.server_id
        self.b_logical_all.filename = "ECS-PRE-RPL-PGDB-05_ALL_20261011-000004.zip"
        self.b_logical_all.backup_type = "full"
        self.b_logical_all.mode = "logical"
        self.b_logical_all.status = "Success"
        self.b_logical_all.database_name = "ALL"
        self.b_logical_all.created_at = datetime.datetime(2026, 10, 11, 0, 0, 4)

        self.b_logical_postgres = MagicMock()
        self.b_logical_postgres.id = 102
        self.b_logical_postgres.server_id = self.server_id
        self.b_logical_postgres.filename = "ECS-PRE-RPL-PGDB-05_postgres_20261011-090004.zip"
        self.b_logical_postgres.backup_type = "full"
        self.b_logical_postgres.mode = "logical"
        self.b_logical_postgres.status = "Success"
        self.b_logical_postgres.database_name = "postgres"
        self.b_logical_postgres.created_at = datetime.datetime(2026, 10, 11, 9, 0, 4)

        # 3. Backup DIFF fisico alvo do restore
        self.b_diff_cluster = MagicMock()
        self.b_diff_cluster.id = 103
        self.b_diff_cluster.server_id = self.server_id
        self.b_diff_cluster.filename = "ECS-PRE-RPL-PGDB-05_FULL_CLUSTER_20261011-170022.zip"
        self.b_diff_cluster.backup_type = "diff"
        self.b_diff_cluster.mode = "physical"
        self.b_diff_cluster.status = "Success"
        self.b_diff_cluster.database_name = "FULL_CLUSTER"
        self.b_diff_cluster.created_at = datetime.datetime(2026, 10, 11, 17, 0, 22)
        self.b_diff_cluster.parent_backup_id = None

    def test_get_physical_backup_chain_ignores_logical_dumps(self):
        from app.tasks.restore import get_physical_backup_chain
        from app.models import Backup

        with patch.object(Backup, 'query') as mock_query:
            query_mock = MagicMock()
            mock_query.filter.return_value = query_mock
            query_mock.filter.return_value = query_mock
            query_mock.order_by.return_value = query_mock
            query_mock.first.return_value = self.b_full_cluster

            chain = get_physical_backup_chain(self.b_diff_cluster)

            self.assertEqual(len(chain), 2, "A cadeia deve conter exatamente 2 backups (Full + Diff)")
            self.assertEqual(chain[0].filename, "ECS-PRE-RPL-PGDB-05_FULL_CLUSTER_20261006-170033.zip")
            self.assertEqual(chain[1].filename, "ECS-PRE-RPL-PGDB-05_FULL_CLUSTER_20261011-170022.zip")

            for item in chain:
                self.assertNotIn("_postgres_", item.filename, "Dump logico do banco 'postgres' JAMAIS pode estar na cadeia fisica")
                self.assertIn("FULL_CLUSTER", item.filename, "Todos os itens de cluster fisico devem conter FULL_CLUSTER")

    def test_diff_without_parent_raises_exception(self):
        from app.tasks.restore import get_physical_backup_chain
        from app.models import Backup

        with patch.object(Backup, 'query') as mock_query:
            query_mock = MagicMock()
            mock_query.filter.return_value = query_mock
            query_mock.filter.return_value = query_mock
            query_mock.order_by.return_value = query_mock
            query_mock.first.return_value = None  # Nenhum pai encontrado

            with patch('os.walk', return_value=[]): # Nenhum pai no disco
                with self.assertRaises(Exception) as ctx:
                    get_physical_backup_chain(self.b_diff_cluster)
                self.assertIn("NÃO contém um cluster completo", str(ctx.exception))


class TestPgRestoreErrorHandlingRegression(unittest.TestCase):
    """
    Garante que erros inofensivos e avisos ignorados do pg_restore (ex: funções RDS preexistentes,
    já existentes no template) não abortem o restore, ao mesmo tempo em que falhas reais de dados
    (ex: erro no COPY de tabelas) continuam gerando exceções imediatamente.
    """

    def test_benign_preexisting_function_does_not_fail(self):
        """Simula a saída real do pg_restore contendo a função RDS control_tablespace já existente."""
        simulated_log = [
            "pg_restore: while PROCESSING TOC:",
            "pg_restore: from TOC entry 852; 1255 16738 FUNCTION control_tablespace(boolean) rdsAdmin",
            'pg_restore: error: could not execute query: ERROR:  function "control_tablespace" already exists with same argument types',
            'Command was: CREATE FUNCTION "public"."control_tablespace"("is_create" boolean) RETURNS boolean',
            '    LANGUAGE "plpgsql"',
            '    AS $_$',
            'declare',
            '    error_log  varchar;',
            'begin',
            '    IF error_log IS NOT NULL',
            "      RAISE '%', error_log;",
            'end;',
            '$_$;',
            'pg_restore: processing data for table "public.powa_wait_sampling_history_current_db"',
            'pg_restore: finished item 5389 TABLE DATA locks',
            'pg_restore: finished main parallel loop',
            'pg_restore: warning: errors ignored on restore: 9'
        ]

        last_errors = []
        in_command_block = False
        ignored_error_count = 0

        def process_restore_line(decoded_line):
            nonlocal in_command_block, ignored_error_count
            if not decoded_line: return
            if "errors ignored on restore:" in decoded_line.lower():
                try: ignored_error_count = int(decoded_line.split(":")[-1].strip())
                except: ignored_error_count = 1
                return
            if decoded_line.startswith("Command was:"):
                in_command_block = True
                return
            elif decoded_line.startswith("pg_restore:") or decoded_line.startswith("ERROR:") or decoded_line.startswith("FATAL:"):
                in_command_block = False

            if in_command_block: return

            lower_line = decoded_line.lower()
            is_diag_error = (
                decoded_line.startswith("pg_restore: error:") or
                decoded_line.startswith("pg_restore: [archiver] error:") or
                decoded_line.startswith("pg_restore: fatal:") or
                decoded_line.startswith("pg_restore: [archiver] fatal:") or
                decoded_line.startswith("ERROR:") or
                decoded_line.startswith("FATAL:")
            )
            if is_diag_error:
                if "transaction_timeout" in lower_line: return
                if "already exists" in lower_line: return
                if "must be owner of" in lower_line: return
                if "must be member of role" in lower_line: return
                if "does not exist" in lower_line and "role" in lower_line: return
                if "permission denied" in lower_line and any(k in lower_line for k in ["schema", "extension", "system", "tablespace"]): return
                last_errors.append(decoded_line)

        for line in simulated_log:
            process_restore_line(line)

        # last_errors DEVE estar vazio para a função já existente
        self.assertEqual(len(last_errors), 0, "Linhas de código dentro de 'Command was:' não podem ser classificadas como erro")
        self.assertEqual(ignored_error_count, 9)

    def test_genuine_table_data_error_is_captured(self):
        """Garante que falhas reais durante restauração de dados de tabela NUNCA sejam ignoradas."""
        simulated_log = [
            'pg_restore: processing data for table "public.clientes"',
            'pg_restore: error: could not execute query: ERROR:  insert or update on table "clientes" violates foreign key constraint',
            'Command was: COPY "public"."clientes" FROM stdin;',
            'pg_restore: finished main parallel loop'
        ]

        last_errors = []
        in_command_block = False
        ignored_error_count = 0

        def process_restore_line(decoded_line):
            nonlocal in_command_block, ignored_error_count
            if not decoded_line: return
            if "errors ignored on restore:" in decoded_line.lower():
                try: ignored_error_count = int(decoded_line.split(":")[-1].strip())
                except: ignored_error_count = 1
                return
            if decoded_line.startswith("Command was:"):
                in_command_block = True
                return
            elif decoded_line.startswith("pg_restore:") or decoded_line.startswith("ERROR:") or decoded_line.startswith("FATAL:"):
                in_command_block = False

            if in_command_block: return

            lower_line = decoded_line.lower()
            is_diag_error = (
                decoded_line.startswith("pg_restore: error:") or
                decoded_line.startswith("pg_restore: [archiver] error:") or
                decoded_line.startswith("pg_restore: fatal:") or
                decoded_line.startswith("pg_restore: [archiver] fatal:") or
                decoded_line.startswith("ERROR:") or
                decoded_line.startswith("FATAL:")
            )
            if is_diag_error:
                if "transaction_timeout" in lower_line: return
                if "already exists" in lower_line: return
                if "must be owner of" in lower_line: return
                if "must be member of role" in lower_line: return
                if "does not exist" in lower_line and "role" in lower_line: return
                if "permission denied" in lower_line and any(k in lower_line for k in ["schema", "extension", "system", "tablespace"]): return
                last_errors.append(decoded_line)

        for line in simulated_log:
            process_restore_line(line)

        # O erro real de chave estrangeira DEVE ser capturado
        self.assertEqual(len(last_errors), 1)
        self.assertIn("violates foreign key constraint", last_errors[0])


if __name__ == '__main__':
    unittest.main()
