import unittest
from unittest.mock import patch
import datetime
from datetime import timezone

from app import create_app
from app.models import db, Server, Backup, User
from app.services.backup_report_service import (
    get_backup_report_data,
    generate_backup_report_pdf,
    normalize_backup_type,
    normalize_status
)


class TestBackupReports(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def test_normalize_backup_type_and_status(self):
        # Cria mock de backup
        class MockServer:
            db_type = 'sqlserver'

        class MockBackup:
            backup_type = 'log'
            mode = 'logical'
            server = MockServer()

        self.assertEqual(normalize_backup_type(MockBackup()), 'LOG')
        self.assertEqual(normalize_status('Success'), 'OK')
        self.assertEqual(normalize_status('Completed'), 'OK')
        self.assertEqual(normalize_status('Failed'), 'FALHA')
        self.assertEqual(normalize_status('Running'), 'EM ANDAMENTO')

    def test_generate_backup_report_pdf_structure(self):
        # Simula estrutura de dados de relatório idêntica à retornada pelo service
        sample_report_data = {
            'period': {
                'target_date': '2026-11-29',
                'start_date': '2026-11-29',
                'end_date': '2026-11-29',
                'display_period': '29/11/2026',
                'is_d1': True
            },
            'metrics': {
                'total_backups': 18,
                'total_ok': 18,
                'total_failed': 0,
                'total_in_progress': 0,
                'success_rate': 100.0,
                'total_bytes': 10737418240, # 10 GB
                'total_size_formatted': '10.00 GB',
                'total_servers': 1,
                'total_databases': 6
            },
            'servers': [
                {
                    'server_id': 'srv-test-1',
                    'server_name': 'SQLPRDRPBR14',
                    'host': '10.0.0.14',
                    'db_type': 'sqlserver',
                    'environment': 'PRD',
                    'summary_list': [
                        {'tipo': 'FULL', 'status': 'OK', 'quantidade': 6},
                        {'tipo': 'DIFF', 'status': 'OK', 'quantidade': 6},
                        {'tipo': 'LOG', 'status': 'OK', 'quantidade': 6}
                    ],
                    'db_matrix': [
                        {
                            'database_name': '_ToolsSql',
                            'state_desc': 'ONLINE',
                            'recovery_model_desc': 'SIMPLE',
                            'backup_full_status': 'OK',
                            'backup_diff_status': 'OK',
                            'backup_log_status': 'OK'
                        },
                        {
                            'database_name': 'master',
                            'state_desc': 'ONLINE',
                            'recovery_model_desc': 'SIMPLE',
                            'backup_full_status': 'OK',
                            'backup_diff_status': 'OK',
                            'backup_log_status': 'OK'
                        },
                        {
                            'database_name': 'PRD_BR_VIAVAREJO_INT',
                            'state_desc': 'ONLINE',
                            'recovery_model_desc': 'SIMPLE',
                            'backup_full_status': 'OK',
                            'backup_diff_status': 'OK',
                            'backup_log_status': 'OK'
                        }
                    ],
                    'executions': [
                        {
                            'id': 1,
                            'time': '02:00:00',
                            'database_name': '_ToolsSql',
                            'backup_type': 'FULL',
                            'mode': 'logical',
                            'filename': 'SQLPRDRPBR14__ToolsSql_FULL.bak',
                            'size_formatted': '500.00 MB',
                            'duration': '0:02:15',
                            'status': 'OK',
                            'error_details': ''
                        }
                    ],
                    'total': 18,
                    'ok': 18,
                    'failed': 0,
                    'total_size_formatted': '10.00 GB',
                    'success_rate': 100.0
                }
            ],
            'generated_at': '30/11/2026 10:00:00'
        }

        # Gera o PDF
        pdf_buffer = generate_backup_report_pdf(sample_report_data)
        pdf_bytes = pdf_buffer.getvalue()

        # Verifica se gerou conteúdo válido com cabeçalho de PDF
        self.assertGreater(len(pdf_bytes), 1000)
        self.assertTrue(pdf_bytes.startswith(b'%PDF-'))

    def test_api_backup_report_endpoint(self):
        with patch('app.routes.is_configured', return_value=True):
            with self.app.app_context():
                client = self.app.test_client()

                # 1. API JSON do relatório
                res = client.get('/api/backups/report?api_key=sJl3s3CnHuces&date=2026-11-29')
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertIn('period', data)
                self.assertIn('metrics', data)
                self.assertIn('servers', data)
                self.assertEqual(data['period']['target_date'], '2026-11-29')

                # 2. Endpoint de download de PDF
                res_pdf = client.get('/backups/report/pdf?api_key=sJl3s3CnHuces&date=2026-11-29')
                self.assertEqual(res_pdf.status_code, 200)
                self.assertEqual(res_pdf.content_type, 'application/pdf')
                self.assertTrue(res_pdf.data.startswith(b'%PDF-'))


if __name__ == '__main__':
    unittest.main()
