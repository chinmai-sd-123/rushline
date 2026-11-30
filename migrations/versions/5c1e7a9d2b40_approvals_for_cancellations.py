"""approvals for cancellations

Revision ID: 5c1e7a9d2b40
Revises: 32f890fe4dc3
Create Date: 2026-11-30 15:00:00.000000

ADR 004, extended: an agent can't cancel a booking either, only ask. Found in a manual
chat: the agent cancelled a paid booking and mentioned "no refund" only afterwards.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5c1e7a9d2b40"
down_revision: str | Sequence[str] | None = "32f890fe4dc3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE approvals
            ADD COLUMN action text NOT NULL DEFAULT 'pay' CHECK (action IN ('pay', 'cancel')),
            ADD COLUMN booking_id bigint REFERENCES bookings (id),
            ALTER COLUMN hold_id DROP NOT NULL,
            -- each action has exactly its own target
            ADD CONSTRAINT approvals_target CHECK (
                (action = 'pay' AND hold_id IS NOT NULL AND booking_id IS NULL)
                OR (action = 'cancel' AND booking_id IS NOT NULL AND hold_id IS NULL)
            ),
            -- only an approved payment carries a payment token
            DROP CONSTRAINT approvals_check,
            ADD CONSTRAINT approvals_payment_token CHECK (
                (payment_token IS NOT NULL) = (action = 'pay' AND status = 'approved')
            )
    """)
    op.execute("""
        CREATE UNIQUE INDEX approvals_one_live_per_booking
        ON approvals (booking_id) WHERE status IN ('pending', 'approved')
    """)


def downgrade() -> None:
    op.execute("DROP INDEX approvals_one_live_per_booking")
    op.execute("DELETE FROM approvals WHERE action = 'cancel'")
    op.execute("""
        ALTER TABLE approvals
            DROP CONSTRAINT approvals_payment_token,
            ADD CONSTRAINT approvals_check
                CHECK ((payment_token IS NOT NULL) = (status = 'approved')),
            DROP CONSTRAINT approvals_target,
            ALTER COLUMN hold_id SET NOT NULL,
            DROP COLUMN booking_id,
            DROP COLUMN action
    """)
