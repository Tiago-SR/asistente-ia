"""sesión OpenWA compartida: sistema activo de cada número (elegido_en) e índice por contacto

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-05 12:00:00.000000
"""
import sqlalchemy as sa
from alembic import op

revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Sin default: no reescribe la tabla. NULL = nunca elegido (el desempate cae en ultimo_uso).
    op.add_column("canal_vinculos", sa.Column("elegido_en", sa.DateTime(timezone=True), nullable=True))
    # La PK (sistema_id, contacto) no sirve para buscar los vínculos de un número entre los sistemas de la sesión.
    op.create_index("ix_canal_vinculos_contacto", "canal_vinculos", ["contacto"])


def downgrade() -> None:
    op.drop_index("ix_canal_vinculos_contacto", table_name="canal_vinculos")
    op.drop_column("canal_vinculos", "elegido_en")
