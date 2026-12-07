"""backup_records：备份记录（每次导出/备份一条，含口令密文与查看限速状态）

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-07 12:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'a7b8c9d0e1f2'
down_revision = 'f6a7b8c9d0e1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if 'backup_records' in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        'backup_records',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('filename', sa.String(length=200), nullable=False),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('storage', sa.String(length=16), nullable=False),
        sa.Column('location', sa.String(length=500), nullable=False),
        sa.Column('storage_ref', sa.Integer(), nullable=True),
        sa.Column('tiers', sa.String(length=64), nullable=False),
        sa.Column('include_secrets', sa.Boolean(), nullable=False),
        sa.Column('summary_json', sa.JSON(), nullable=False),
        sa.Column('passphrase_ciphertext', sa.Text(), nullable=True),
        sa.Column('passphrase_viewed_at', sa.DateTime(), nullable=True),
        sa.Column('reveal_failures', sa.Integer(), nullable=False),
        sa.Column('reveal_locked_until', sa.DateTime(), nullable=True),
        sa.Column('download_count', sa.Integer(), nullable=False),
        sa.Column('last_downloaded_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_backup_records_account_id'), 'backup_records', ['account_id'])


def downgrade() -> None:
    if 'backup_records' in sa.inspect(op.get_bind()).get_table_names():
        op.drop_index(op.f('ix_backup_records_account_id'), table_name='backup_records')
        op.drop_table('backup_records')
