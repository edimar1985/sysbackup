import unittest
from unittest.mock import MagicMock, patch
import datetime

class TestRetentionPolicy(unittest.TestCase):
    """
    Testes unitários para validar a governança da política de retenção (cleanup_old_backups).
    Garante:
    1. Backups que excedem 'retention_days' são excluídos.
    2. Backups dentro de 'retention_days' são mantidos.
    3. O backup mais recente com sucesso NUNCA é excluído (regra de segurança de 0 backups).
    4. INVARIANTE SAGRADA (AGENTS.md): FULL base é preservado se houver DIFF ativo dependente dele.
    5. Imutabilidade (immutable_days) é rigorosamente respeitada.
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
        self.now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

        # Cria agendamento mock com retention_days = 7
        self.schedule = MagicMock()
        self.schedule.id = 1
        self.schedule.name = "Teste Retencao"
        self.schedule.retention_days = 7
        self.schedule.backup_type = "full"
        self.schedule.immutable_days = 0

    @patch('app.services.cleanup._delete_single_backup')
    @patch('app.models.Backup.query')
    @patch('app.models.Schedule.query')
    def test_backups_older_than_retention_days_are_deleted(self, mock_schedule_query, mock_backup_query, mock_delete):
        from app.services.cleanup import cleanup_old_backups

        mock_schedule_query.get.return_value = self.schedule

        # Backup recente (3 dias atrás)
        b_recent = MagicMock()
        b_recent.id = 101
        b_recent.status = 'Success'
        b_recent.created_at = self.now - datetime.timedelta(days=3)
        b_recent.parent_backup_id = None
        b_recent.mode = 'logical'
        b_recent.backup_type = 'full'

        # Backup expirado (10 dias atrás)
        b_old = MagicMock()
        b_old.id = 102
        b_old.status = 'Success'
        b_old.created_at = self.now - datetime.timedelta(days=10)
        b_old.parent_backup_id = None
        b_old.mode = 'logical'
        b_old.backup_type = 'full'

        query_mock = MagicMock()
        mock_backup_query.filter.return_value = query_mock
        query_mock.order_by.return_value = query_mock
        query_mock.all.return_value = [b_recent, b_old]

        deleted_count = cleanup_old_backups(self.schedule.id)

        self.assertEqual(deleted_count, 1)
        mock_delete.assert_called_once_with(b_old)

    @patch('app.services.cleanup._delete_single_backup')
    @patch('app.models.Backup.query')
    @patch('app.models.Schedule.query')
    def test_latest_successful_backup_is_never_deleted_even_if_expired(self, mock_schedule_query, mock_backup_query, mock_delete):
        """Se todos os backups expiraram, o mais recente DEVE ser preservado (nunca deixar 0 backups)."""
        from app.services.cleanup import cleanup_old_backups

        mock_schedule_query.get.return_value = self.schedule

        # Único backup tem 30 dias de idade (expirado para retention_days=7)
        b_lone = MagicMock()
        b_lone.id = 200
        b_lone.status = 'Success'
        b_lone.created_at = self.now - datetime.timedelta(days=30)
        b_lone.parent_backup_id = None
        b_lone.mode = 'logical'
        b_lone.backup_type = 'full'

        query_mock = MagicMock()
        mock_backup_query.filter.return_value = query_mock
        query_mock.order_by.return_value = query_mock
        query_mock.all.return_value = [b_lone]

        deleted_count = cleanup_old_backups(self.schedule.id)

        self.assertEqual(deleted_count, 0)
        mock_delete.assert_not_called()

    @patch('app.services.cleanup._delete_single_backup')
    @patch('app.models.Backup.query')
    @patch('app.models.Schedule.query')
    def test_parent_full_is_kept_if_child_diff_is_still_active(self, mock_schedule_query, mock_backup_query, mock_delete):
        """AGENTS.md Invariante 2.B.3: FULL base nunca pode ser deletado se houver DIFF ativo dependente."""
        from app.services.cleanup import cleanup_old_backups

        mock_schedule_query.get.return_value = self.schedule

        # Full de 10 dias atrás (expirado pelo tempo de retenção de 7 dias)
        b_full = MagicMock()
        b_full.id = 300
        b_full.server_id = 1
        b_full.status = 'Success'
        b_full.created_at = self.now - datetime.timedelta(days=10)
        b_full.parent_backup_id = None
        b_full.mode = 'physical'
        b_full.backup_type = 'full'

        # Diff de 2 dias atrás (ativo, dentro da retenção) que aponta para b_full
        b_diff = MagicMock()
        b_diff.id = 301
        b_diff.server_id = 1
        b_diff.status = 'Success'
        b_diff.created_at = self.now - datetime.timedelta(days=2)
        b_diff.parent_backup_id = b_full.id
        b_diff.mode = 'physical'
        b_diff.backup_type = 'diff'

        query_mock = MagicMock()
        mock_backup_query.filter.return_value = query_mock
        query_mock.order_by.return_value = query_mock
        query_mock.all.return_value = [b_diff, b_full]

        deleted_count = cleanup_old_backups(self.schedule.id)

        # O b_full NÃO pode ser deletado porque b_diff ainda está ativo
        self.assertEqual(deleted_count, 0)
        mock_delete.assert_not_called()

    @patch('app.services.cleanup._delete_single_backup')
    @patch('app.models.Backup.query')
    @patch('app.models.Schedule.query')
    def test_immutability_protects_backups(self, mock_schedule_query, mock_backup_query, mock_delete):
        """Backups dentro do período de imutabilidade nunca são deletados."""
        from app.services.cleanup import cleanup_old_backups

        self.schedule.retention_days = 3
        self.schedule.immutable_days = 10  # Protegido por 10 dias

        mock_schedule_query.get.return_value = self.schedule

        # Backup de 5 dias atrás (expirado por retention_days=3, mas protegido por immutable_days=10)
        b_imm = MagicMock()
        b_imm.id = 400
        b_imm.status = 'Success'
        b_imm.created_at = self.now - datetime.timedelta(days=5)
        b_imm.parent_backup_id = None
        b_imm.mode = 'logical'
        b_imm.backup_type = 'full'

        b_recent = MagicMock()
        b_recent.id = 401
        b_recent.status = 'Success'
        b_recent.created_at = self.now - datetime.timedelta(days=1)
        b_recent.parent_backup_id = None
        b_recent.mode = 'logical'
        b_recent.backup_type = 'full'

        query_mock = MagicMock()
        mock_backup_query.filter.return_value = query_mock
        query_mock.order_by.return_value = query_mock
        query_mock.all.return_value = [b_recent, b_imm]

        deleted_count = cleanup_old_backups(self.schedule.id)

        self.assertEqual(deleted_count, 0)
        mock_delete.assert_not_called()

    def test_parse_date_folder(self):
        """Valida que apenas nomes válidos de pastas de data sejam reconhecidos."""
        from app.services.cleanup import _parse_date_folder

        # Formatos válidos
        self.assertEqual(_parse_date_folder("20261106"), datetime.date(2026, 11, 6))
        self.assertEqual(_parse_date_folder("2026-11-06"), datetime.date(2026, 11, 6))
        self.assertEqual(_parse_date_folder("2026_11_06"), datetime.date(2026, 11, 6))

        # Nomes que não são datas (devem retornar None)
        self.assertIsNone(_parse_date_folder("PRD"))
        self.assertIsNone(_parse_date_folder("DEV"))
        self.assertIsNone(_parse_date_folder("migration_temp"))
        self.assertIsNone(_parse_date_folder("restic_repo"))
        self.assertIsNone(_parse_date_folder("wal"))
        self.assertIsNone(_parse_date_folder("Backup_Diario"))
        self.assertIsNone(_parse_date_folder("123"))
        self.assertIsNone(_parse_date_folder(""))
        self.assertIsNone(_parse_date_folder(None))

    @patch('app.services.cleanup.get_config_service')
    @patch('app.services.cleanup._has_active_backups_in_dir')
    @patch('app.services.cleanup._safe_remove_dir')
    @patch('os.path.exists')
    @patch('os.listdir')
    @patch('os.path.isdir')
    def test_cleanup_expired_date_folders_removes_expired_folder_without_active_backups(
        self, mock_isdir, mock_listdir, mock_exists, mock_remove, mock_has_active, mock_get_config
    ):
        """Verifica se pasta de data expirada sem backups ativos é removida."""
        from app.services.cleanup import cleanup_expired_date_folders

        mock_get_config.return_value = "/app/backups"
        mock_exists.return_value = True
        mock_isdir.return_value = True

        # Estrutura: /app/backups/PRD/20261001 (data expirada)
        def listdir_side_effect(path):
            if path == "/app/backups":
                return ["PRD"]
            if path == "/app/backups/PRD":
                return ["20261001"]
            return []
        mock_listdir.side_effect = listdir_side_effect

        mock_has_active.return_value = False
        mock_remove.return_value = True

        removed = cleanup_expired_date_folders(retention_days=7)
        self.assertGreaterEqual(removed, 1)

    @patch('app.services.cleanup.get_config_service')
    @patch('app.services.cleanup._has_active_backups_in_dir')
    @patch('app.services.cleanup._safe_remove_dir')
    @patch('os.path.exists')
    @patch('os.listdir')
    @patch('os.path.isdir')
    def test_cleanup_expired_date_folders_preserves_folder_with_active_backups(
        self, mock_isdir, mock_listdir, mock_exists, mock_remove, mock_has_active, mock_get_config
    ):
        """Verifica se pasta de data com backups ativos no banco NUNCA é removida."""
        from app.services.cleanup import cleanup_expired_date_folders

        mock_get_config.return_value = "/app/backups"
        mock_exists.return_value = True
        mock_isdir.return_value = True

        mock_listdir.side_effect = lambda path: ["PRD"] if path == "/app/backups" else ["20261001"]
        # Indica que existem backups ativos nesta pasta
        mock_has_active.return_value = True

        removed = cleanup_expired_date_folders(retention_days=7)
        self.assertEqual(removed, 0)
        mock_remove.assert_not_called()

    @patch('app.services.cleanup.get_config_service')
    @patch('app.services.cleanup.get_local_datetime')
    @patch('app.services.cleanup._safe_remove_dir')
    @patch('os.path.exists')
    @patch('os.listdir')
    @patch('os.path.isdir')
    def test_cleanup_expired_date_folders_never_removes_today_folder(
        self, mock_isdir, mock_listdir, mock_exists, mock_remove, mock_get_local_dt, mock_get_config
    ):
        """Invariante: Pastas com data de hoje ou futura NUNCA podem ser removidas."""
        from app.services.cleanup import cleanup_expired_date_folders

        mock_get_config.return_value = "/app/backups"
        mock_exists.return_value = True
        mock_isdir.return_value = True

        # Hoje é 2026-11-06
        today_date = datetime.date(2026, 11, 6)
        today_mock = MagicMock()
        today_mock.date.return_value = today_date
        mock_get_local_dt.return_value = today_mock

        mock_listdir.side_effect = lambda path: ["PRD"] if path == "/app/backups" else ["20261106"]

        removed = cleanup_expired_date_folders(retention_days=7)
        self.assertEqual(removed, 0)
        mock_remove.assert_not_called()

if __name__ == '__main__':
    unittest.main()
