"""Add ephemeral container fields to Restore model

Revision ID: 001_add_ephemeral_fields
Revises: 
Create Date: 2024-01-01 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '001_add_ephemeral_fields'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    # Adicionar colunas à tabela restores
    op.add_column('restores', sa.Column('ephemeral_container_id', sa.String(100), nullable=True))
    op.add_column('restores', sa.Column('ephemeral_host', sa.String(100), nullable=True))
    op.add_column('restores', sa.Column('ephemeral_port', sa.Integer(), nullable=True))
    op.add_column('restores', sa.Column('ephemeral_user', sa.String(100), nullable=True))
    op.add_column('restores', sa.Column('ephemeral_password', sa.String(100), nullable=True))


def downgrade():
    # Remover as colunas em caso de rollback
    op.drop_column('restores', 'ephemeral_password')
    op.drop_column('restores', 'ephemeral_user')
    op.drop_column('restores', 'ephemeral_port')
    op.drop_column('restores', 'ephemeral_host')
    op.drop_column('restores', 'ephemeral_container_id')
