import unittest
from unittest.mock import patch
from app import create_app
from app.models import db, Backup


class TestBackupFilters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def test_backup_filters_communication(self):
        with patch('app.routes.is_configured', return_value=True):
            with self.app.app_context():
                client = self.app.test_client()

                # 1. Requisição geral
                res = client.get('/api/data/backups?api_key=sJl3s3CnHuces')
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertIn('backups', data)

                # 2. Filtro por modo: logical
                res_log = client.get('/api/data/backups?api_key=sJl3s3CnHuces&mode=logical')
                self.assertEqual(res_log.status_code, 200)
                data_log = res_log.get_json()
                self.assertTrue(all(b['mode'] == 'logical' for b in data_log['backups']))

                # 3. Filtro por modo: physical
                res_phys = client.get('/api/data/backups?api_key=sJl3s3CnHuces&mode=physical')
                self.assertEqual(res_phys.status_code, 200)
                data_phys = res_phys.get_json()
                self.assertTrue(all(b['mode'] == 'physical' for b in data_phys['backups']))

                # 4. Filtro por modo: wal
                res_wal = client.get('/api/data/backups?api_key=sJl3s3CnHuces&mode=wal')
                self.assertEqual(res_wal.status_code, 200)
                data_wal = res_wal.get_json()
                self.assertTrue(all(b['mode'] == 'wal' for b in data_wal['backups']))

                # 5. Filtro por status: pending
                res_pend = client.get('/api/data/backups?api_key=sJl3s3CnHuces&status=pending')
                self.assertEqual(res_pend.status_code, 200)
                data_pend = res_pend.get_json()
                self.assertTrue(all(b['status'].lower() in ['pending', 'queued'] for b in data_pend['backups']))

                # 6. Filtros consolidados: mode=physical e status=failed
                res_comb = client.get('/api/data/backups?api_key=sJl3s3CnHuces&mode=physical&status=failed')
                self.assertEqual(res_comb.status_code, 200)
                data_comb = res_comb.get_json()
                self.assertTrue(all(b['mode'] == 'physical' and b['status'].lower() == 'failed' for b in data_comb['backups']))


if __name__ == '__main__':
    unittest.main()
