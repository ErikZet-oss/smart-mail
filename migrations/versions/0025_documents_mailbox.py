"""D36 (Erik 2026-12-01): Doklady per mailbox — a supplier document belongs to the mailbox it arrived in (or the one
open when it was uploaded); a branch sees only its own documents.

Backfill: mail documents → the mailbox of their message; the rest (uploads, deleted messages) → the mailbox of their
branch; whatever stays NULL is visible to admins only.

Revision ID: 0025
Revises: 0024
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("mailbox_id", sa.Uuid(), sa.ForeignKey("mailboxes.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_documents_mailbox_id", "documents", ["mailbox_id"])
    op.execute(
        "UPDATE documents d SET mailbox_id = m.mailbox_id FROM messages m "
        "WHERE d.message_id = m.id AND d.mailbox_id IS NULL"
    )
    op.execute(
        "UPDATE documents d SET mailbox_id = b.mailbox_id FROM branches b "
        "WHERE d.branch_id = b.id AND d.mailbox_id IS NULL AND b.mailbox_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_index("ix_documents_mailbox_id", table_name="documents")
    op.drop_column("documents", "mailbox_id")
