import os
import pytest
from app import create_app, db
from app.config import Config

class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    # A valid 32-byte urlsafe base64 key for cryptography Fernet:
    ENCRYPTION_KEY = b'vJL3s3CnHuces7vJL3s3CnHuces7vJL3s3CnHuces78='
    SECRET_KEY = 'test-secret-key'

@pytest.fixture(scope='session')
def app():
    # Force test configuration
    os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
    os.environ['ENCRYPTION_KEY'] = 'vJL3s3CnHuces7vJL3s3CnHuces78='
    
    app = create_app(TestConfig)
    
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()

@pytest.fixture(scope='function')
def client(app):
    return app.test_client()

@pytest.fixture(scope='function')
def session(app):
    with app.app_context():
        yield db.session
        db.session.rollback()
