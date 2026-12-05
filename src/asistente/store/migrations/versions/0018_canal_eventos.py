"""registro operativo del canal (canal_eventos), firmas inválidas por hora y motivo de espera de los avisos

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-05 16:00:00.000000
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = '0018'
down_revision = '0017'
branch_labels = None
depends_on = None

_ahora = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "canal_eventos",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("creado_en", sa.DateTime(timezone=True), server_default=_ahora, nullable=False),
        sa.Column("actualizado_en", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sesion_id", sa.String(64), nullable=False),
        sa.Column("sistema_id", sa.String(64), nullable=True),
        sa.Column("contacto_hmac", sa.String(64), nullable=True),
        sa.Column("contacto_ult4", sa.String(4), nullable=True),
        sa.Column("direccion", sa.String(8), nullable=False),
        sa.Column("tipo", sa.String(24), nullable=False),
        sa.Column("medio", sa.String(16), nullable=True),
        sa.Column("resultado", sa.String(16), nullable=False),
        sa.Column("motivo", sa.String(32), nullable=True),
        sa.Column("codigo", sa.String(32), nullable=True),
        sa.Column("mensaje_id", sa.String(128), nullable=True),
        sa.Column("respuesta_a", sa.String(128), nullable=True),
        sa.Column("aviso_id", sa.BigInteger(), nullable=True),
        sa.Column("request_id", sa.String(32), nullable=True),
        sa.Column("reenvios", sa.Integer(), server_default="0", nullable=False),
        sa.Column("detalle", JSONB(), nullable=True),
        sa.CheckConstraint("direccion IN ('entrada', 'salida')", name="ck_canal_eventos_direccion"),
        sa.CheckConstraint("resultado IN ('recibido', 'procesado', 'descartado', 'error', 'sin_respuesta', "
                           "'enviado', 'fallido', 'incierto', 'rechazado')", name="ck_canal_eventos_resultado"),
    )
    op.create_index("ix_canal_eventos_sesion", "canal_eventos", ["sesion_id", "id"])
    op.create_index("ix_canal_eventos_sistema", "canal_eventos", ["sistema_id", "id"])
    op.create_index("ix_canal_eventos_contacto", "canal_eventos", ["contacto_hmac"])
    op.create_index("ix_canal_eventos_creado_brin", "canal_eventos", ["creado_en"], postgresql_using="brin")
    op.create_index("ux_canal_eventos_entrada", "canal_eventos", ["sesion_id", "mensaje_id"], unique=True,
                    postgresql_where=sa.text("direccion = 'entrada'"))
    op.create_table(
        "canal_firmas_invalidas",
        sa.Column("sistema_id", sa.String(64), primary_key=True),
        sa.Column("hora", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("n", sa.Integer(), server_default="0", nullable=False),
    )
    # Sin default: no reescribe la tabla.
    op.add_column("avisos", sa.Column("motivo_espera", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("avisos", "motivo_espera")
    op.drop_table("canal_firmas_invalidas")
    op.drop_table("canal_eventos")
