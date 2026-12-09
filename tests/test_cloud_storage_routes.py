import os
import unittest
from flask_login import login_user

from app import create_app, db
from app.config import Config
from app.models import User, Role, Permission, CloudStorage, Backup, Schedule, Server


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    SQLALCHEMY_ENGINE_OPTIONS = {'pool_pre_ping': True}
    ENCRYPTION_KEY = b'vJL3s3CnHuces7vJL3s3CnHuces7vJL3s3CnHuces78='
    SECRET_KEY = 'test-secret-key'
    WTF_CSRF_ENABLED = False


class CloudStorageRoutesTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
        os.environ['ENCRYPTION_KEY'] = 'vJL3s3CnHuces7vJL3s3CnHuces78='
        cls.app = create_app(TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        db.create_all()

        # Configura role e usuário admin
        admin_role = Role(name='Administrator', permissions=Permission.ADMIN)
        db.session.add(admin_role)
        db.session.commit()

        cls.admin_user = User(username='admin_test')
        cls.admin_user.set_password('admin123')
        cls.admin_user.roles.append(admin_role)
        db.session.add(cls.admin_user)
        db.session.commit()

        # Cria CloudStorage de teste
        cls.storage = CloudStorage(
            name='Test Storage',
            provider='AWS',
            bucket_name='test-bucket',
            region='us-east-1'
        )
        cls.storage.set_secret_key('test_secret')
        db.session.add(cls.storage)
        db.session.commit()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.app_context.pop()

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess['_user_id'] = str(self.admin_user.id)
            sess['_fresh'] = True

    def test_cloud_storage_details_route(self):
        """Verifica se /cloud_storage/<id> responde 200 OK com os detalhes do storage."""
        response = self.client.get(f'/cloud_storage/{self.storage.id}')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Test Storage', response.data)
        self.assertIn(b'test-bucket', response.data)

    def test_cloud_storage_details_404_when_not_found(self):
        """Verifica se ID inexistente retorna 404."""
        response = self.client.get('/cloud_storage/99999')
        self.assertEqual(response.status_code, 404)

    def test_edit_cloud_storage_get_and_post(self):
        """Verifica carregamento e atualização via /cloud_storage/edit/<id>."""
        # GET
        res_get = self.client.get(f'/cloud_storage/edit/{self.storage.id}')
        self.assertEqual(res_get.status_code, 200)
        self.assertIn(b'Editar Armazenamento em Nuvem', res_get.data)

        # POST
        res_post = self.client.post(f'/cloud_storage/edit/{self.storage.id}', data={
            'name': 'Updated Storage',
            'provider': 'AWS',
            'bucket_name': 'updated-bucket',
            'region': 'sa-east-1',
            'endpoint_url': '',
            'access_key': 'new_key',
            'secret_key': ''
        }, follow_redirects=True)
        self.assertEqual(res_post.status_code, 200)

        updated = CloudStorage.query.get(self.storage.id)
        self.assertEqual(updated.name, 'Updated Storage')
        self.assertEqual(updated.bucket_name, 'updated-bucket')

    def test_add_cloud_storage_api(self):
        """Verifica adição via POST /add_cloud_storage."""
        response = self.client.post('/add_cloud_storage', data={
            'name': 'New S3 Storage',
            'provider': 'MINIO',
            'bucket_name': 'my-minio-bucket',
            'endpoint_url': 'https://minio.local:9000',
            'region': '',
            'access_key': 'minio_user',
            'secret_key': 'minio_pass'
        })
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data.get('status'), 'success')
        self.assertIn('storage', data)

    def test_migrate_cloud_storage_schedules(self):
        """Verifica migração de agendamentos entre storages."""
        dest_storage = CloudStorage(name='Dest Storage', provider='AWS', bucket_name='dest-bucket')
        db.session.add(dest_storage)
        db.session.commit()

        response = self.client.post('/migrate_cloud_storage_schedules', data={
            'source_id': str(self.storage.id),
            'target_id': str(dest_storage.id)
        })
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data.get('status'), 'success')


if __name__ == '__main__':
    unittest.main()
