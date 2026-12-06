"""sesión de mensajería como entidad propia: canal_sesion, canal_sesion_secreto y la membresía en sistema

Ver `whatsapp/openwa-sesion-entidad-plan.md` («Migración 0019»). La sesión OpenWA propia de cada sistema (hoy solo la
de fiscalst) pasa a una fila de `canal_sesion` con id nuevo (`fiscalst` → `principal`, otros `<id>-wa`) que conserva
`/canal/<dueño>/webhook` como ruta heredada; sus secretos `owa_*` se re-cifran con el AAD nuevo y las claves operativas
del canal (entradas de `canal_mensajes`, cupos de `contadores_uso`, `canal_eventos`, firmas) se trasladan al id nuevo.

No importa nada de la app: un cambio futuro de los modelos o de `cifrado.py` no debe cambiar lo que hace. Lee
`ASISTENTE_CLAVES_MAESTRAS` (formato `kid:base64,…`, la primera cifra) solo si hay secretos `owa_*` que mover.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-05 18:00:00.000000
"""
import base64
import hashlib
import json
import os

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = '0019'
down_revision = '0018'
branch_labels = None
depends_on = None

OWA = ("owa_api_key", "owa_webhook_secret")
CLAVES_CUPO = ("entrada", "vincular")  # los cupos que se cuentan con la clave de la sesión (`_cupo` en canal_flujo)
POR = "migracion 0019"
_CM = "config->'canal_mensajeria'"

# Comprobaciones previas: las mismas consultas que el bloque `psql` del despliegue (semántica de null de JSON:
# `->>'campo' IS NOT NULL`). Todas sobre TODAS las filas, deshabilitadas incluidas.
COMPROBACIONES = {
    "OpenWA sin prefijo o con uno fuera de ^[A-Z]{2,8}$": f"""
        SELECT id FROM sistema WHERE {_CM}->>'proveedor' = 'openwa'
          AND ({_CM}->>'prefijo' IS NULL OR {_CM}->>'prefijo' !~ '^[A-Z]{{2,8}}$') ORDER BY id""",
    "prefijo repetido": f"""
        SELECT string_agg(id, '/' ORDER BY id) FROM sistema
         WHERE {_CM}->>'proveedor' = 'openwa' AND {_CM}->>'prefijo' IS NOT NULL
         GROUP BY {_CM}->>'prefijo' HAVING count(*) > 1 ORDER BY 1""",
    "OpenWA con base_url y sesion_de a la vez, o sin ninguno": f"""
        SELECT id FROM sistema WHERE {_CM}->>'proveedor' = 'openwa'
          AND ({_CM}->>'base_url' IS NOT NULL) = ({_CM}->>'sesion_de' IS NOT NULL) ORDER BY id""",
    "sesion_de a un sistema inexistente, a sí mismo, a otro invitado o a uno sin base_url": f"""
        SELECT s.id FROM sistema s LEFT JOIN sistema d ON d.id = s.{_CM}->>'sesion_de'
         WHERE s.{_CM}->>'proveedor' = 'openwa' AND s.{_CM}->>'sesion_de' IS NOT NULL
           AND (d.id IS NULL OR d.id = s.id OR d.{_CM}->>'proveedor' IS DISTINCT FROM 'openwa'
                OR d.{_CM}->>'base_url' IS NULL OR d.{_CM}->>'sesion_de' IS NOT NULL)
         ORDER BY s.id""",
    "dueño OpenWA (base_url) con session_id ausente o fuera de ^[A-Za-z0-9_-]{1,64}$": f"""
        SELECT id FROM sistema WHERE {_CM}->>'proveedor' = 'openwa' AND {_CM}->>'base_url' IS NOT NULL
          AND ({_CM}->>'session_id' IS NULL OR {_CM}->>'session_id' !~ '^[A-Za-z0-9_-]{{1,64}}$') ORDER BY id""",
    "ya existe un sistema con el id de la sesión nueva": f"""
        SELECT d.id FROM sistema d
         WHERE d.{_CM}->>'proveedor' = 'openwa' AND d.{_CM}->>'base_url' IS NOT NULL
           AND EXISTS (SELECT 1 FROM sistema x WHERE x.id =
                       CASE WHEN d.id = 'fiscalst' THEN 'principal' ELSE left(d.id, 61) || '-wa' END)
         ORDER BY d.id""",
}


def _json(v):
    return json.loads(v) if isinstance(v, str) else v


def id_sesion(dueno: str) -> str:
    return "principal" if dueno == "fiscalst" else dueno[:61] + "-wa"


def _ref(sesion: str, contacto: str) -> str:
    """La misma fórmula que `canal_flujo._cupo` (copiada a propósito: esta migración no importa la app)."""
    return hashlib.sha256(f"{sesion}:{contacto}".encode()).hexdigest()[:32]


class _Cifrador:
    """AES-256-GCM como `sistemas/cifrado.py`, reimplementado aquí para que su significado no cambie con la app."""

    def __init__(self) -> None:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        claves = []
        for parte in (os.environ.get("ASISTENTE_CLAVES_MAESTRAS") or "").split(","):
            if parte.strip():
                kid, _, b64 = parte.strip().partition(":")
                claves.append((kid, AESGCM(base64.b64decode(b64, validate=True))))
        if not claves:
            raise RuntimeError("0019: hay secretos owa_* que re-cifrar y falta ASISTENTE_CLAVES_MAESTRAS")
        self._claves, self.kid = dict(claves), claves[0][0]

    def descifrar(self, kid: str, nonce: bytes, cifrado: bytes, aad: str) -> str:
        if kid not in self._claves:
            raise RuntimeError(f"0019: falta la clave maestra {kid!r}")
        try:
            return self._claves[kid].decrypt(nonce, cifrado, aad.encode()).decode()
        except Exception as e:
            raise RuntimeError(f"0019: no se pudo descifrar un secreto ({aad.rsplit(':', 1)[-1]})") from e

    def cifrar(self, valor: str, aad: str) -> tuple[str, bytes, bytes]:
        nonce = os.urandom(12)
        return self.kid, nonce, self._claves[self.kid].encrypt(nonce, valor.encode(), aad.encode())


def _mover_secretos(c, cifrador: list, origen: tuple[str, str], destino: tuple[str, str], aad_de, aad_a) -> None:
    """Re-cifra los `owa_*` de la tabla/clave `origen` a `destino` y borra los de origen. `cifrador` es perezoso."""
    tabla_o, clave_o = origen
    tabla_d, clave_d = destino
    col_o = "sesion_id" if tabla_o == "canal_sesion_secreto" else "sistema_id"
    col_d = "sesion_id" if tabla_d == "canal_sesion_secreto" else "sistema_id"
    filas = c.execute(sa.text(
        f"SELECT campo, kid, nonce, cifrado, huella, actualizado_en, actualizado_por FROM {tabla_o} "
        f"WHERE {col_o} = :k AND campo IN ('owa_api_key', 'owa_webhook_secret') ORDER BY campo"),
        {"k": clave_o}).all()
    for f in filas:
        if not cifrador:
            cifrador.append(_Cifrador())
        valor = cifrador[0].descifrar(f.kid, f.nonce, f.cifrado, aad_de(f.campo))
        kid, nonce, cifrado = cifrador[0].cifrar(valor, aad_a(f.campo))
        c.execute(sa.text(
            f"INSERT INTO {tabla_d} ({col_d}, campo, kid, nonce, cifrado, huella, actualizado_en, actualizado_por) "
            "VALUES (:k, :campo, :kid, :nonce, :cifrado, :huella, :en, :por)"),
            {"k": clave_d, "campo": f.campo, "kid": kid, "nonce": nonce, "cifrado": cifrado, "huella": f.huella,
             "en": f.actualizado_en, "por": f.actualizado_por})
    c.execute(sa.text(f"DELETE FROM {tabla_o} WHERE {col_o} = :k AND campo IN ('owa_api_key', 'owa_webhook_secret')"),
              {"k": clave_o})


def _trasladar_claves(c, de: str, a: str) -> None:
    """Las claves operativas del canal de la sesión `de` pasan a `a`, en este orden: cupos (con los números de las
    entradas, que `canal_mensajes` guarda 8 días: cubre las ventanas de minuto y día), entradas, eventos y firmas.
    Las salidas de `canal_mensajes` quedan con el sistema real; los contadores web y de tokens no se tocan."""
    numeros = c.execute(sa.text(
        "SELECT DISTINCT contacto FROM canal_mensajes WHERE sistema_id = :de AND direccion = 'entrada'"),
        {"de": de}).scalars().all()
    mapa = {_ref(de, n): _ref(a, n) for n in numeros}
    filas = c.execute(sa.text(
        "SELECT id, usuario_ref FROM contadores_uso WHERE sistema_id = :de "
        "AND (left(usuario_ref, 8) = :e OR left(usuario_ref, 9) = :v)"),
        {"de": de, "e": "entrada\x1f", "v": "vincular\x1f"}).all()
    for f in filas:
        clave, _, ref = f.usuario_ref.partition("\x1f")
        if ref == "*":
            c.execute(sa.text("UPDATE contadores_uso SET sistema_id = :a WHERE id = :id"), {"a": a, "id": f.id})
        elif ref in mapa:
            c.execute(sa.text("UPDATE contadores_uso SET sistema_id = :a, usuario_ref = :u WHERE id = :id"),
                      {"a": a, "u": f"{clave}\x1f{mapa[ref]}", "id": f.id})
        else:  # sin actividad en la ventana: no hay número con el que recalcularlo
            c.execute(sa.text("DELETE FROM contadores_uso WHERE id = :id"), {"id": f.id})
    c.execute(sa.text("UPDATE canal_mensajes SET sistema_id = :a WHERE sistema_id = :de AND direccion = 'entrada'"),
              {"a": a, "de": de})
    c.execute(sa.text("UPDATE canal_eventos SET sesion_id = :a WHERE sesion_id = :de"), {"a": a, "de": de})
    c.execute(sa.text("UPDATE canal_firmas_invalidas SET sistema_id = :a WHERE sistema_id = :de"), {"a": a, "de": de})


def _version_registro(c) -> None:
    c.execute(sa.text("INSERT INTO registro_version (id, version) VALUES (1, 1) "
                      "ON CONFLICT (id) DO UPDATE SET version = registro_version.version + 1"))


def comprobar(c) -> list[str]:
    """Los problemas que impiden migrar (vacío = se puede). La usa también el harness de pruebas."""
    problemas = []
    for titulo, consulta in COMPROBACIONES.items():
        ids = c.execute(sa.text(consulta)).scalars().all()
        if ids:
            problemas.append(f"{titulo}: {', '.join(ids)}")
    return problemas


def upgrade() -> None:
    c = op.get_bind()
    # 1. Comprobaciones: abortan con los ids, sin tocar nada.
    if problemas := comprobar(c):
        raise RuntimeError("0019: no se puede migrar. Corregir desde el panel con la versión anterior:\n- "
                           + "\n- ".join(problemas))

    # 2. Tablas nuevas y columnas de sistema, sin restricciones todavía.
    op.create_table(
        "canal_sesion",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("nombre", sa.String(200), nullable=False),
        sa.Column("proveedor", sa.String(16), nullable=False),
        sa.Column("habilitada", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("config", JSONB(), nullable=False),
        sa.Column("ruta_heredada", sa.String(64), nullable=True, unique=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("actualizado_en", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("actualizado_por", sa.String(200), nullable=True),
        sa.CheckConstraint("proveedor = 'openwa'", name="ck_canal_sesion_proveedor"),
    )
    op.create_table(
        "canal_sesion_secreto",
        sa.Column("sesion_id", sa.String(64), sa.ForeignKey("canal_sesion.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("campo", sa.String(64), primary_key=True),
        sa.Column("kid", sa.String(32), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("cifrado", sa.LargeBinary(), nullable=False),
        sa.Column("huella", sa.String(8), nullable=False),
        sa.Column("actualizado_en", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("actualizado_por", sa.String(200), nullable=True),
    )
    op.add_column("sistema", sa.Column("canal_sesion_id", sa.String(64), nullable=True))
    op.add_column("sistema", sa.Column("canal_prefijo", sa.String(8), nullable=True))

    # 3. Una sesión por cada sistema con OpenWA propio (`base_url`).
    duenos = c.execute(sa.text(
        f"SELECT id, nombre, {_CM} AS cm FROM sistema "
        f"WHERE {_CM}->>'proveedor' = 'openwa' AND {_CM}->>'base_url' IS NOT NULL ORDER BY id")).all()
    cifrador: list = []
    sesion_de: dict[str, str] = {}
    for d in duenos:
        cm = _json(d.cm)
        sid = id_sesion(d.id)
        sesion_de[d.id] = sid
        cfg = {"proveedor": "openwa", "base_url": cm["base_url"], "session_id": cm.get("session_id")}
        if cm.get("tope_avisos_sesion") is not None:
            cfg["tope_avisos_sesion"] = cm["tope_avisos_sesion"]
        nombre = "WhatsApp principal" if d.id == "fiscalst" else ("WhatsApp de " + d.nombre)[:200]
        c.execute(sa.text(
            "INSERT INTO canal_sesion (id, nombre, proveedor, habilitada, config, ruta_heredada, actualizado_por) "
            "VALUES (:id, :nombre, 'openwa', true, CAST(:cfg AS jsonb), :ruta, :por)"),
            {"id": sid, "nombre": nombre, "cfg": json.dumps(cfg), "ruta": d.id, "por": POR})
        _mover_secretos(c, cifrador, ("sistema_secreto", d.id), ("canal_sesion_secreto", sid),
                        lambda campo, d=d: f"{d.id}:{campo}", lambda campo, sid=sid: f"sesion:{sid}:{campo}")
        _trasladar_claves(c, d.id, sid)

    # 4. Membresía en columnas; el JSONB queda sin lo que ahora es de la sesión.
    for f in c.execute(sa.text(f"SELECT id, {_CM} AS cm FROM sistema WHERE {_CM}->>'proveedor' = 'openwa'")).all():
        cm = _json(f.cm)
        dueno = f.id if cm.get("base_url") is not None else cm["sesion_de"]
        c.execute(sa.text(
            "UPDATE sistema SET canal_sesion_id = :sesion, canal_prefijo = :prefijo, version = version + 1, "
            "config = jsonb_set(config, '{canal_mensajeria}', (config->'canal_mensajeria') "
            "- 'base_url' - 'session_id' - 'sesion_de' - 'tope_avisos_sesion' - 'prefijo') WHERE id = :id"),
            {"sesion": sesion_de[dueno], "prefijo": cm["prefijo"], "id": f.id})

    # 5. Restricciones: validan los datos ya movidos.
    op.create_foreign_key("fk_sistema_canal_sesion", "sistema", "canal_sesion", ["canal_sesion_id"], ["id"],
                          ondelete="RESTRICT")
    op.create_check_constraint("ck_sistema_canal_prefijo", "sistema", "canal_prefijo ~ '^[A-Z]{2,8}$'")
    op.create_check_constraint("ck_sistema_canal_ambos", "sistema", "(canal_sesion_id IS NULL) = (canal_prefijo IS NULL)")
    op.create_check_constraint(
        "ck_sistema_canal_openwa", "sistema",
        "(canal_sesion_id IS NOT NULL) = coalesce(config->'canal_mensajeria'->>'proveedor' = 'openwa', false)")
    op.create_index("ux_sistema_canal_prefijo", "sistema", ["canal_prefijo"], unique=True,
                    postgresql_where=sa.text("canal_prefijo IS NOT NULL"))
    op.create_index("ix_sistema_canal_sesion", "sistema", ["canal_sesion_id"])

    # 6. Las réplicas recargan el registro.
    _version_registro(c)


def downgrade() -> None:
    c = op.get_bind()
    sesiones = c.execute(sa.text("SELECT id, habilitada, config, ruta_heredada FROM canal_sesion ORDER BY id")).all()
    miembros: dict[str, list] = {}
    for f in c.execute(sa.text(
            "SELECT id, canal_sesion_id, canal_prefijo FROM sistema WHERE canal_sesion_id IS NOT NULL ORDER BY id")).all():
        miembros.setdefault(f.canal_sesion_id, []).append(f)
    problemas = []
    for s in sesiones:
        ids = [m.id for m in miembros.get(s.id, [])]
        if not ids:
            problemas.append(f"{s.id}: sin miembros")
        elif s.ruta_heredada is None or s.ruta_heredada not in ids:
            problemas.append(f"{s.id}: sin un dueño (la ruta heredada no es un miembro)")
        if not s.habilitada:
            problemas.append(f"{s.id}: deshabilitada")
    if problemas:
        raise RuntimeError("0019: el modelo anterior no puede representar estas sesiones (arreglar hacia adelante):\n- "
                           + "\n- ".join(problemas))

    cifrador: list = []
    for s in sesiones:
        dueno = s.ruta_heredada
        cfg = _json(s.config)
        for m in miembros[s.id]:
            if m.id == dueno:
                extra = {"base_url": cfg.get("base_url"), "session_id": cfg.get("session_id"), "prefijo": m.canal_prefijo}
                if cfg.get("tope_avisos_sesion") is not None:
                    extra["tope_avisos_sesion"] = cfg["tope_avisos_sesion"]
            else:
                extra = {"sesion_de": dueno, "prefijo": m.canal_prefijo}
            c.execute(sa.text(
                "UPDATE sistema SET version = version + 1, "
                "config = jsonb_set(config, '{canal_mensajeria}', (config->'canal_mensajeria') || CAST(:extra AS jsonb)) "
                "WHERE id = :id"), {"extra": json.dumps(extra), "id": m.id})
        _mover_secretos(c, cifrador, ("canal_sesion_secreto", s.id), ("sistema_secreto", dueno),
                        lambda campo, sid=s.id: f"sesion:{sid}:{campo}", lambda campo, d=dueno: f"{d}:{campo}")
        _trasladar_claves(c, s.id, dueno)

    op.drop_index("ix_sistema_canal_sesion", table_name="sistema")
    op.drop_index("ux_sistema_canal_prefijo", table_name="sistema")
    for ck in ("ck_sistema_canal_openwa", "ck_sistema_canal_ambos", "ck_sistema_canal_prefijo"):
        op.drop_constraint(ck, "sistema", type_="check")
    op.drop_constraint("fk_sistema_canal_sesion", "sistema", type_="foreignkey")
    op.drop_column("sistema", "canal_prefijo")
    op.drop_column("sistema", "canal_sesion_id")
    op.drop_table("canal_sesion_secreto")
    op.drop_table("canal_sesion")
    _version_registro(c)
