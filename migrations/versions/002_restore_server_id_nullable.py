"""Torna server_id nullable na tabela restores (suporte a modo container local)

Revision ID: 002_restore_server_id_nullable
Revises: 001_add_ephemeral_fields
Create Date: 2026-07-13 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = '002_restore_server_id_nullable'
down_revision = '001_add_ephemeral_fields'
branch_labels = None
depends_on = None


def upgrade():
    # Remove a constraint NOT NULL de server_id na tabela restores.
    # No PostgreSQL, ALTER COLUMN ... DROP NOT NULL não remove a FK, apenas a restrição de nulidade.
    with op.batch_alter_table('restores') as batch_op:
        batch_op.alter_column(
            'server_id',
            existing_type=sa.String(36),
            nullable=True
        )


def downgrade():
    # Atenção: só é possível reverter se não houver registros com server_id NULL.
    with op.batch_alter_table('restores') as batch_op:
        batch_op.alter_column(
            'server_id',
            existing_type=sa.String(36),
            nullable=False
        )
