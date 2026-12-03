"""wiki: история правок и мягкое удаление страниц

wiki_page_revision — прежние версии страницы (заголовок, текст, видимость),
сохраняются перед каждой правкой. wiki_page.deleted_at/deleted_by_id —
удалённая из интерфейса страница остаётся в базе и восстанавливается.

Revision ID: c4e8a2f6d1b9
Revises: a9d4e7c2f5b8
Create Date: 2026-12-03 17:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c4e8a2f6d1b9'
down_revision: Union[str, Sequence[str], None] = 'a9d4e7c2f5b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('wiki_page', schema=None) as batch_op:
        batch_op.add_column(sa.Column('deleted_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('deleted_by_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_wiki_page_deleted_at'), ['deleted_at'], unique=False)
        batch_op.create_index(batch_op.f('ix_wiki_page_deleted_by_id'), ['deleted_by_id'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_wiki_page_deleted_by_id_user'),
                                    'user', ['deleted_by_id'], ['id'], ondelete='SET NULL')

    op.create_table(
        'wiki_page_revision',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('page_id', sa.Integer(), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('is_internal', sa.Boolean(), nullable=False),
        sa.Column('edited_at', sa.DateTime(), nullable=True),
        sa.Column('edited_by_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('created_by_id', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['page_id'], ['wiki_page.id'], name=op.f('fk_wiki_page_revision_page_id_wiki_page'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['edited_by_id'], ['user.id'], name=op.f('fk_wiki_page_revision_edited_by_id_user'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['created_by_id'], ['user.id'], name=op.f('fk_wiki_page_revision_created_by_id_user'), ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_wiki_page_revision')),
    )
    with op.batch_alter_table('wiki_page_revision', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_wiki_page_revision_page_id'), ['page_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_wiki_page_revision_edited_by_id'), ['edited_by_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_wiki_page_revision_created_by_id'), ['created_by_id'], unique=False)


def downgrade() -> None:
    op.drop_table('wiki_page_revision')
    with op.batch_alter_table('wiki_page', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_wiki_page_deleted_by_id_user'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_wiki_page_deleted_by_id'))
        batch_op.drop_index(batch_op.f('ix_wiki_page_deleted_at'))
        batch_op.drop_column('deleted_by_id')
        batch_op.drop_column('deleted_at')
