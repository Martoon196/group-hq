"""Named staff CRM access (docs/staff-crm.md). Additive: two columns on users and one table.

users.role is 'admin' (every existing login, unchanged) or 'staff'. A staff login reaches only the sales desk and its
own password page. staff_brand_access mirrors the per-brand sales memberships granted in Relaunch72, which remains
the authority: Relaunch72 checks the person's active membership on every CRM read and write, whatever this table says.
A revoked row is kept (revoked_at set), so who had access, when and who changed it stays on record.

Revision ID: 0018_staff_crm
Revises: 0017_operator_oauth
Create Date: 2026-12-02
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018_staff_crm"
down_revision = "0017_operator_oauth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("role", sa.String(10), nullable=False, server_default="admin"))
    op.add_column("users", sa.Column("display_name", sa.String(120)))
    op.create_check_constraint("ck_users_role", "users", "role IN ('admin', 'staff')")
    op.create_table(
        "staff_brand_access",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("brand", sa.String(12), nullable=False),
        sa.Column("rl72_user_id", sa.String(36)),
        sa.Column("granted_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("granted_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_by_id", sa.Integer(), sa.ForeignKey("users.id")),
        sa.Column("revoked_at", sa.DateTime()),
        sa.UniqueConstraint("user_id", "brand", name="uq_staff_brand_access"),
        sa.CheckConstraint("brand ~ '^[a-z]{2,12}$'", name="ck_staff_brand_access_brand"),
        sa.CheckConstraint("rl72_user_id IS NULL OR rl72_user_id ~ '^[0-9a-f-]{36}$'", name="ck_staff_brand_access_rl72"),
        sa.CheckConstraint("(revoked_at IS NULL) = (revoked_by_id IS NULL)", name="ck_staff_brand_access_revoked"),
    )


def downgrade() -> None:
    op.drop_table("staff_brand_access")
    op.drop_constraint("ck_users_role", "users")
    op.drop_column("users", "display_name")
    op.drop_column("users", "role")
