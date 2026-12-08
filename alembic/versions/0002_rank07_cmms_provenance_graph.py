"""Rank 07 CMMS-ProvGraph: container provenance graph tables.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08

Creates the four CMMS-ProvGraph tables (TRD § 4):
  cmms_provenance_runs, cmms_container_fingerprints,
  cmms_contradiction_findings, cmms_signature_packs.

Target dialect is PostgreSQL; UUID/JSONB types carry sqlite variants so the
same revision applies to the in-memory SQLite test default.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import JSON
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Native UUID / JSONB on PostgreSQL, plain equivalents elsewhere.
UUID = postgresql.UUID(as_uuid=True).with_variant(sa.UUID(), "sqlite")
JSONB = postgresql.JSONB().with_variant(JSON(), "sqlite")


def _ts() -> sa.Column:
    return sa.Column(
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
    )


def upgrade() -> None:
    # -- cmms_provenance_runs -------------------------------------------------
    op.create_table(
        "cmms_provenance_runs",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("evidence_id", UUID, nullable=False, comment="evidence_objects.id"),
        sa.Column("case_id", UUID, nullable=False, comment="case_investigations.case_id"),
        sa.Column("analysis_run_id", sa.String(128), nullable=False),
        sa.Column("container", sa.String(32), nullable=False),
        sa.Column("verdict", sa.String(64), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("signature_pack_id", sa.String(128), nullable=False),
        sa.Column("signature_pack_version", sa.String(64), nullable=False),
        sa.Column("atom_tree_sha256", sa.String(64), nullable=False),
        sa.Column("payload", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        _ts(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_cmms_provenance_runs_evidence_id", "cmms_provenance_runs", ["evidence_id"])
    op.create_index("ix_cmms_provenance_runs_verdict", "cmms_provenance_runs", ["verdict"])

    # -- cmms_container_fingerprints ------------------------------------------
    op.create_table(
        "cmms_container_fingerprints",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("run_id", UUID, sa.ForeignKey("cmms_provenance_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("box_type", sa.String(64), nullable=False),
        sa.Column("offset", sa.BigInteger(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("header_size", sa.Integer(), nullable=False),
        sa.Column("is_container", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("handler_name", sa.String(128)),
        sa.Column("brand_tags", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("slack_bytes", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        _ts(),
    )
    op.create_index(
        "ix_cmms_container_fingerprints_run_id", "cmms_container_fingerprints", ["run_id"]
    )
    op.create_index(
        "ix_cmms_container_fingerprints_box_type",
        "cmms_container_fingerprints",
        ["box_type"],
    )

    # -- cmms_contradiction_findings ------------------------------------------
    op.create_table(
        "cmms_contradiction_findings",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("run_id", UUID, sa.ForeignKey("cmms_provenance_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rule_id", sa.String(64), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("claimed_field", sa.String(256)),
        sa.Column("observed_binary_fact", sa.String(512)),
        sa.Column("explanation", sa.Text()),
        _ts(),
    )
    op.create_index(
        "ix_cmms_contradiction_findings_run_id", "cmms_contradiction_findings", ["run_id"]
    )
    op.create_index(
        "ix_cmms_contradiction_findings_rule_id", "cmms_contradiction_findings", ["rule_id"]
    )
    op.create_index(
        "ix_cmms_contradiction_findings_severity",
        "cmms_contradiction_findings",
        ["severity"],
    )

    # -- cmms_signature_packs -------------------------------------------------
    op.create_table(
        "cmms_signature_packs",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("pack_id", sa.String(128), nullable=False, unique=True),
        sa.Column("pack_version", sa.String(64), nullable=False),
        sa.Column("pack_sha256", sa.String(64), nullable=False),
        sa.Column("sealed_by", sa.String(128)),
        sa.Column("effective_from", sa.DateTime(timezone=True)),
        sa.Column("node_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("pack_payload", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        _ts(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("cmms_signature_packs")
    op.drop_table("cmms_contradiction_findings")
    op.drop_table("cmms_container_fingerprints")
    op.drop_table("cmms_provenance_runs")
