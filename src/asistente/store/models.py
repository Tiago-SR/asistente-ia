"""Modelos de persistencia.

Todo cuelga de `(sistema_id, usuario_ref)`; `usuario_ref` es el `sub` opaco del sistema.
Las consultas del repositorio deben filtrar siempre por ambos.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _ahora():
    return DateTime(timezone=True)


class Conversacion(Base):
    __tablename__ = "conversaciones"
    __table_args__ = (
        Index("ix_conv_sistema_usuario", "sistema_id", "usuario_ref", "actualizada"),
        Index("ix_conv_sistema_actualizada", "sistema_id", "actualizada"),  # purga por retención
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sistema_id: Mapped[str] = mapped_column(String(64))
    usuario_ref: Mapped[str] = mapped_column(String(256))
    titulo: Mapped[str | None] = mapped_column(String(200))
    creada: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizada: Mapped[datetime] = mapped_column(
        _ahora(), server_default=func.now(), onupdate=func.now()
    )

    mensajes: Mapped[list["Mensaje"]] = relationship(
        back_populates="conversacion",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Mensaje.id",
    )


class Mensaje(Base):
    __tablename__ = "mensajes"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    conversacion_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversaciones.id", ondelete="CASCADE"), index=True
    )
    rol: Mapped[str] = mapped_column(String(16))  # user | assistant
    contenido: Mapped[list | dict] = mapped_column(JSONB)  # bloques de contenido neutros
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    modelo: Mapped[str | None] = mapped_column(String(200))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    creado: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())

    conversacion: Mapped[Conversacion] = relationship(back_populates="mensajes")


class LlamadaTool(Base):
    """Auditoría de cada tool ejecutada. Sin resultados completos, solo metadatos. Se purga con la
    retención del sistema; `parametros` alimenta `consultas_recientes`."""

    __tablename__ = "llamadas_tool"
    __table_args__ = (
        Index("ix_llamada_sistema_usuario", "sistema_id", "usuario_ref", "creada"),
        Index("ix_llamada_sistema_creada", "sistema_id", "creada"),  # métricas por rango
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Sin FK: la auditoría puede sobrevivir al borrado de la conversación.
    conversacion_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    sistema_id: Mapped[str] = mapped_column(String(64))
    usuario_ref: Mapped[str] = mapped_column(String(256))
    jti: Mapped[str] = mapped_column(String(128))
    tool: Mapped[str] = mapped_column(String(128))
    parametros: Mapped[dict | None] = mapped_column(JSONB)
    ok: Mapped[bool] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(String(500))
    status_http: Mapped[int | None] = mapped_column(Integer)
    duracion_ms: Mapped[int | None] = mapped_column(Integer)
    bytes_respuesta: Mapped[int | None] = mapped_column(Integer)
    # Zona del usuario cuando hizo la consulta (IANA): permite decir «ayer» aunque cambie de zona.
    zona_horaria: Mapped[str | None] = mapped_column(String(64))
    creada: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())


class Archivo(Base):
    """Archivo generado por el asistente (el Excel), con vida corta: vencido deja de ser descargable (`expira_en`)."""

    __tablename__ = "archivo"
    __table_args__ = (
        Index("ix_archivo_sistema_usuario", "sistema_id", "usuario_ref", "creado"),  # cuota diaria
        Index("ix_archivo_expira", "expira_en"),  # purga
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sistema_id: Mapped[str] = mapped_column(String(64))
    usuario_ref: Mapped[str] = mapped_column(String(256))
    # Sin FK: el archivo se crea durante el turno y la conversación recién existe al guardarlo (ver `Repo.borrar`).
    conversacion_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    origen: Mapped[str] = mapped_column(String(16), server_default="generado")  # generado | adjunto (futuro)
    nombre: Mapped[str] = mapped_column(String(120))
    tipo_mime: Mapped[str] = mapped_column(String(100))
    bytes: Mapped[int] = mapped_column(Integer)
    datos: Mapped[bytes] = mapped_column(LargeBinary)
    creado: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    expira_en: Mapped[datetime] = mapped_column(_ahora())


class ContadorUso(Base):
    """Contadores por ventana para rate limit y cuotas. `usuario_ref` vacío = total del sistema."""

    __tablename__ = "contadores_uso"
    __table_args__ = (
        UniqueConstraint("sistema_id", "usuario_ref", "ventana", "inicio"),
        Index("ix_contador_ventana_inicio", "ventana", "inicio"),  # purga diaria
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sistema_id: Mapped[str] = mapped_column(String(64))
    usuario_ref: Mapped[str] = mapped_column(String(256), default="")
    ventana: Mapped[str] = mapped_column(String(8))  # min | dia | mes
    inicio: Mapped[datetime] = mapped_column(_ahora())
    mensajes: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)


class UsoModelo(Base):
    """Consumo por sistema, mes y modelo, con la caché de entrada aparte (cuesta distinto).

    Es la base del informe de costo (`GET /admin/api/uso`). No se purga con la retención de las
    conversaciones: son pocas filas y sirven para facturar meses atrás.
    """

    __tablename__ = "uso_modelo"
    __table_args__ = (UniqueConstraint("sistema_id", "mes", "modelo"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sistema_id: Mapped[str] = mapped_column(String(64))
    mes: Mapped[datetime] = mapped_column(_ahora())  # primer instante del mes (UTC)
    modelo: Mapped[str] = mapped_column(String(200))
    llamadas: Mapped[int] = mapped_column(Integer, default=0)  # llamadas al LLM, no mensajes
    tokens_in: Mapped[int] = mapped_column(BigInteger, default=0)
    tokens_in_cache: Mapped[int] = mapped_column(BigInteger, default=0)  # parte de tokens_in
    tokens_out: Mapped[int] = mapped_column(BigInteger, default=0)


class UsoVoz(Base):
    """Caracteres sintetizados por sistema, mes y motor de voz del servidor (ElevenLabs u otro).

    Base del costo de TTS en `GET /admin/api/uso`: lo que se factura es por carácter, no por token.
    Solo cuenta la voz del servidor (la del navegador no cuesta). Como `uso_modelo`, no se purga.
    """

    __tablename__ = "uso_voz"
    __table_args__ = (UniqueConstraint("sistema_id", "mes", "proveedor", "modelo"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sistema_id: Mapped[str] = mapped_column(String(64))
    mes: Mapped[datetime] = mapped_column(_ahora())  # primer instante del mes (UTC)
    proveedor: Mapped[str] = mapped_column(String(64))
    modelo: Mapped[str] = mapped_column(String(200))
    llamadas: Mapped[int] = mapped_column(Integer, default=0)  # síntesis pedidas (una por frase)
    caracteres: Mapped[int] = mapped_column(BigInteger, default=0)


class EventoUso(Base):
    """Un hecho de uso (turno de chat, síntesis o dictado) para las métricas del panel. Se escribe en lote y
    puede perder filas: la contabilidad que factura es `uso_modelo`/`uso_voz`. Sin texto ni parámetros.
    Se purga a `min(90, retencion_dias del sistema)`; antes, `uso_diario` conserva el resumen sin usuario."""

    __tablename__ = "evento_uso"
    __table_args__ = (
        CheckConstraint("tipo IN ('llm', 'tts', 'stt')", name="ck_evento_uso_tipo"),
        CheckConstraint("resultado IN ('ok', 'error', 'limite')", name="ck_evento_uso_resultado"),
        Index("ix_evento_uso_sistema_creada", "sistema_id", "creada"),
        Index("ix_evento_uso_creada_brin", "creada", postgresql_using="brin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    creada: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    sistema_id: Mapped[str] = mapped_column(String(64))
    usuario_ref: Mapped[str] = mapped_column(String(256), default="")
    tipo: Mapped[str] = mapped_column(String(8))
    resultado: Mapped[str] = mapped_column(String(8))
    motivo: Mapped[str] = mapped_column(String(32), default="")
    modelo: Mapped[str] = mapped_column(String(200), default="")
    canal: Mapped[str] = mapped_column(String(16), default="texto")
    n: Mapped[int] = mapped_column(Integer, default=1)
    tokens_in: Mapped[int] = mapped_column(BigInteger, default=0)
    tokens_in_cache: Mapped[int] = mapped_column(BigInteger, default=0)
    tokens_out: Mapped[int] = mapped_column(BigInteger, default=0)
    unidades: Mapped[int] = mapped_column(BigInteger, default=0)
    llamadas_llm: Mapped[int] = mapped_column(Integer, default=0)
    latencia_llm_ms: Mapped[int | None] = mapped_column(Integer)
    ttft_ms: Mapped[int | None] = mapped_column(Integer)
    duracion_ms: Mapped[int | None] = mapped_column(Integer)
    costo_valle_usd: Mapped[float | None] = mapped_column(Float)
    costo_pico_usd: Mapped[float | None] = mapped_column(Float)
    imagenes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # adjuntas en el turno
    imagen_max_kb: Mapped[int | None] = mapped_column(Integer)  # la mayor del turno


class UsoDiario(Base):
    """Resumen por día (UTC) de `evento_uso` y de `llamadas_tool`, sin usuario. Se recalcula de forma
    idempotente (sobrescribe) y se conserva: son las series largas del panel. Para las tools, `tipo='tool'`
    y el nombre de la tool va en `modelo`."""

    __tablename__ = "uso_diario"

    dia: Mapped[datetime] = mapped_column(Date, primary_key=True)
    sistema_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tipo: Mapped[str] = mapped_column(String(8), primary_key=True)
    modelo: Mapped[str] = mapped_column(String(200), primary_key=True, default="")
    resultado: Mapped[str] = mapped_column(String(8), primary_key=True)
    motivo: Mapped[str] = mapped_column(String(32), primary_key=True, default="")
    canal: Mapped[str] = mapped_column(String(16), primary_key=True, default="")
    n: Mapped[int] = mapped_column(BigInteger, default=0)
    usuarios: Mapped[int] = mapped_column(Integer, default=0)  # distintos en el día
    tokens_in: Mapped[int] = mapped_column(BigInteger, default=0)
    tokens_in_cache: Mapped[int] = mapped_column(BigInteger, default=0)
    tokens_out: Mapped[int] = mapped_column(BigInteger, default=0)
    unidades: Mapped[int] = mapped_column(BigInteger, default=0)
    costo_valle_usd: Mapped[float | None] = mapped_column(Float)
    costo_pico_usd: Mapped[float | None] = mapped_column(Float)
    # Eventos (no rechazos) sin tarifa: el costo suma solo el resto y no debe leerse como completo.
    n_sin_tarifa: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    latencia_sum_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    latencia_max_ms: Mapped[int | None] = mapped_column(Integer)
    p50_ms: Mapped[int | None] = mapped_column(Integer)
    p95_ms: Mapped[int | None] = mapped_column(Integer)
    imagenes: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    imagenes_max_turno: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    imagen_max_kb: Mapped[int | None] = mapped_column(Integer)


class Accion(Base):
    """Propuesta de una escritura y su ciclo de vida (Fase 5). El `id` es aleatorio de 128 bits y
    no adivinable; la fila es la autoridad del estado: pendiente → confirmada → ejecutada | fallida,
    o cancelada | expirada | reemplazada. Toda consulta filtra por `(sistema_id, usuario_ref)`."""

    __tablename__ = "acciones"
    __table_args__ = (Index("ix_accion_sistema_usuario", "sistema_id", "usuario_ref", "creada"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sistema_id: Mapped[str] = mapped_column(String(64))
    usuario_ref: Mapped[str] = mapped_column(String(256))
    conversacion_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    tool: Mapped[str] = mapped_column(String(64))
    parametros: Mapped[dict] = mapped_column(JSONB)
    huella: Mapped[str] = mapped_column(String(128))
    resumen: Mapped[str] = mapped_column(Text)
    lineas: Mapped[list] = mapped_column(JSONB, default=list)
    estado: Mapped[str] = mapped_column(String(16), default="pendiente")
    creada: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    expira: Mapped[datetime] = mapped_column(_ahora())
    decidida: Mapped[datetime | None] = mapped_column(_ahora())
    jti_confirmacion: Mapped[str | None] = mapped_column(String(128))
    ok: Mapped[bool | None] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(String(500))
    status_http: Mapped[int | None] = mapped_column(Integer)
    destructiva: Mapped[bool] = mapped_column(Boolean, server_default="false")


class MemoriaUsuario(Base):
    """Lo que el usuario pidió recordar (Fase 1 de memoria): preferencias, alias y consultas guardadas.
    Clave de aislamiento `(sistema_id, usuario_ref)`. Un recuerdo vence cuando pasan
    `ASISTENTE_MEMORIA_DIAS_SIN_USO` días desde `ultimo_uso`, que se renueva al usarlo."""

    __tablename__ = "memoria_usuario"
    __table_args__ = (
        UniqueConstraint("sistema_id", "usuario_ref", "tipo", "clave", name="uq_memoria_clave"),
        CheckConstraint("tipo in ('preferencia', 'alias', 'consulta_guardada')", name="ck_memoria_tipo"),
        Index("ix_memoria_sistema_usuario", "sistema_id", "usuario_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    sistema_id: Mapped[str] = mapped_column(String(64))
    usuario_ref: Mapped[str] = mapped_column(String(256))
    tipo: Mapped[str] = mapped_column(String(24))
    clave: Mapped[str] = mapped_column(String(64))
    valor: Mapped[dict | list | str | int] = mapped_column(JSONB)
    creada: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizada: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    ultimo_uso: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())


class CanalSesion(Base):
    """Sesión de mensajería (hoy solo OpenWA) a la que se unen los sistemas, cada uno con su prefijo
    (`whatsapp/openwa-sesion-entidad-plan.md`). `config` = `SesionOpenWAConfig`; los secretos `owa_*` van cifrados
    en `CanalSesionSecreto`. El id es inmutable y no puede coincidir con el de un sistema."""

    __tablename__ = "canal_sesion"
    __table_args__ = (CheckConstraint("proveedor = 'openwa'", name="ck_canal_sesion_proveedor"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    nombre: Mapped[str] = mapped_column(String(200))
    proveedor: Mapped[str] = mapped_column(String(16))
    habilitada: Mapped[bool] = mapped_column(Boolean, server_default="true")
    config: Mapped[dict] = mapped_column(JSONB)
    # `/canal/<ruta_heredada>/webhook` también llega aquí (la sesión migrada de fiscalst). Solo la escribe la migración.
    ruta_heredada: Mapped[str | None] = mapped_column(String(64), unique=True)
    version: Mapped[int] = mapped_column(Integer, server_default="1")
    actualizado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizado_por: Mapped[str | None] = mapped_column(String(200))


class CanalSesionSecreto(Base):
    """Un secreto cifrado de una sesión (AES-256-GCM, AAD `sesion:<sesion_id>:<campo>`), como `SistemaSecreto`."""

    __tablename__ = "canal_sesion_secreto"

    sesion_id: Mapped[str] = mapped_column(ForeignKey("canal_sesion.id", ondelete="CASCADE"), primary_key=True)
    campo: Mapped[str] = mapped_column(String(64), primary_key=True)  # owa_api_key | owa_webhook_secret
    kid: Mapped[str] = mapped_column(String(32))
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    cifrado: Mapped[bytes] = mapped_column(LargeBinary)
    huella: Mapped[str] = mapped_column(String(8))
    actualizado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizado_por: Mapped[str | None] = mapped_column(String(200))


class SistemaRegistro(Base):
    """Fuente de verdad del registro de sistemas (empresa = sistema). `config` es todo lo no secreto y se valida
    con el modelo `Sistema` al cargarlo; los secretos van cifrados en `SistemaSecreto`.

    La membresía en una sesión de mensajería (`canal_sesion_id`, `canal_prefijo`) tiene columnas propias: la BD
    garantiza que la sesión existe, que no se borra con miembros, que todo sistema OpenWA tiene sesión y prefijo y que
    el prefijo no se repite entre sistemas."""

    __tablename__ = "sistema"
    __table_args__ = (
        CheckConstraint("canal_prefijo ~ '^[A-Z]{2,8}$'", name="ck_sistema_canal_prefijo"),
        CheckConstraint("(canal_sesion_id IS NULL) = (canal_prefijo IS NULL)", name="ck_sistema_canal_ambos"),
        CheckConstraint("(canal_sesion_id IS NOT NULL) = "
                        "coalesce(config->'canal_mensajeria'->>'proveedor' = 'openwa', false)",
                        name="ck_sistema_canal_openwa"),
        Index("ux_sistema_canal_prefijo", "canal_prefijo", unique=True,
              postgresql_where=text("canal_prefijo IS NOT NULL")),
        Index("ix_sistema_canal_sesion", "canal_sesion_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # = `iss` de los tokens
    nombre: Mapped[str] = mapped_column(String(200))
    habilitado: Mapped[bool] = mapped_column(Boolean, server_default="true")
    config: Mapped[dict] = mapped_column(JSONB)
    version: Mapped[int] = mapped_column(Integer, server_default="1")  # concurrencia optimista
    actualizado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizado_por: Mapped[str | None] = mapped_column(String(200))
    canal_sesion_id: Mapped[str | None] = mapped_column(
        ForeignKey("canal_sesion.id", ondelete="RESTRICT", name="fk_sistema_canal_sesion"))
    canal_prefijo: Mapped[str | None] = mapped_column(String(8))


class SistemaSecreto(Base):
    """Un secreto cifrado (AES-256-GCM, AAD `sistema_id:campo`). Se escribe, nunca se devuelve en claro."""

    __tablename__ = "sistema_secreto"

    sistema_id: Mapped[str] = mapped_column(
        ForeignKey("sistema.id", ondelete="CASCADE"), primary_key=True
    )
    campo: Mapped[str] = mapped_column(String(64), primary_key=True)  # auth_hs256, token_manifiesto, llm_api_key…
    kid: Mapped[str] = mapped_column(String(32))
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    cifrado: Mapped[bytes] = mapped_column(LargeBinary)
    huella: Mapped[str] = mapped_column(String(8))  # 4 caracteres de SHA-256, para reconocerlo sin exponerlo
    actualizado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizado_por: Mapped[str | None] = mapped_column(String(200))


class CanalMensaje(Base):
    """Un mensaje de un canal de mensajería; `(sistema_id, id)` deduplica los reenvíos del proveedor. Sin contenido."""

    __tablename__ = "canal_mensajes"
    __table_args__ = (Index("ix_canal_mensajes_creado", "creado_en"),)  # purga

    sistema_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    contacto: Mapped[str] = mapped_column(String(32))
    direccion: Mapped[str] = mapped_column(String(8))  # entrada | salida
    tipo: Mapped[str] = mapped_column(String(24))
    estado: Mapped[str] = mapped_column(String(24), server_default="recibido")
    error: Mapped[str | None] = mapped_column(String(200))
    creado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())


class CanalEvento(Base):
    """Registro operativo del canal (panel → Mensajería): una fila por mensaje, sin contenido (opción A+D).

    - Entrada: se crea al empezar a procesar (`recibido`) y se cierra con su desenlace, el sistema al que se enrutó y
      el motivo. Una que queda en `recibido` es la señal de que algo se cortó a mitad.
    - Salida: un mensaje que el asistente intentó enviar (acuse, respuesta, confirmación, aviso, …) con su resultado.
    El teléfono va como HMAC (clave derivada de las claves maestras) más los últimos 4 dígitos; nunca el código de
    VINCULAR. `sistema_id` NULL = de la sesión (prefijo desconocido, sin vínculo, CAMBIAR). `detalle` lleva solo
    descriptores generados por el servidor (largo, imágenes, duración, tool propuesta). Se purga a 14 días."""

    __tablename__ = "canal_eventos"
    __table_args__ = (
        CheckConstraint("direccion IN ('entrada', 'salida')", name="ck_canal_eventos_direccion"),
        CheckConstraint("resultado IN ('recibido', 'procesado', 'descartado', 'error', 'sin_respuesta', "
                        "'enviado', 'fallido', 'incierto', 'rechazado')", name="ck_canal_eventos_resultado"),
        Index("ix_canal_eventos_sesion", "sesion_id", "id"),
        Index("ix_canal_eventos_sistema", "sistema_id", "id"),
        Index("ix_canal_eventos_contacto", "contacto_hmac"),
        Index("ix_canal_eventos_creado_brin", "creado_en", postgresql_using="brin"),
        # Un reenvío del proveedor no agrega filas (suma `reenvios`).
        Index("ux_canal_eventos_entrada", "sesion_id", "mensaje_id", unique=True,
              postgresql_where="direccion = 'entrada'"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    creado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizado_en: Mapped[datetime | None] = mapped_column(_ahora())
    sesion_id: Mapped[str] = mapped_column(String(64))  # dueño de la sesión o el propio sistema; se fija al escribir
    sistema_id: Mapped[str | None] = mapped_column(String(64))
    contacto_hmac: Mapped[str | None] = mapped_column(String(64))
    contacto_ult4: Mapped[str | None] = mapped_column(String(4))
    direccion: Mapped[str] = mapped_column(String(8))
    tipo: Mapped[str] = mapped_column(String(24))
    medio: Mapped[str | None] = mapped_column(String(16))
    resultado: Mapped[str] = mapped_column(String(16))
    motivo: Mapped[str | None] = mapped_column(String(32))
    codigo: Mapped[str | None] = mapped_column(String(32))
    mensaje_id: Mapped[str | None] = mapped_column(String(128))
    respuesta_a: Mapped[str | None] = mapped_column(String(128))  # mensaje_id de la entrada que la originó
    aviso_id: Mapped[int | None] = mapped_column(BigInteger)
    request_id: Mapped[str | None] = mapped_column(String(32))
    reenvios: Mapped[int] = mapped_column(Integer, server_default="0")
    detalle: Mapped[dict | None] = mapped_column(JSONB)


class CanalFirmaInvalida(Base):
    """Webhooks rechazados por firma, por sistema y hora: un secreto mal cargado tira todo en silencio."""

    __tablename__ = "canal_firmas_invalidas"

    sistema_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    hora: Mapped[datetime] = mapped_column(_ahora(), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, server_default="0")


class CanalVinculo(Base):
    """Contacto vinculado en un sistema; la identidad del usuario la resuelve el sistema anfitrión."""

    __tablename__ = "canal_vinculos"
    __table_args__ = (Index("ix_canal_vinculos_contacto", "contacto"),)  # vínculos de un número en la sesión

    sistema_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    contacto: Mapped[str] = mapped_column(String(32), primary_key=True)  # sin «+»
    activo: Mapped[bool] = mapped_column(Boolean, server_default="true")
    # Quién es según el sistema anfitrión: se aprende en el primer token emitido (no es autoritativo); sirve para
    # comprobar a quién va dirigido un aviso. NULL = aún no identificado (o re-vinculado).
    usuario_ref: Mapped[str | None] = mapped_column(String(256))
    creado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    ultimo_uso: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    # Sesión OpenWA compartida: cuándo el número eligió este sistema (vincular, CAMBIAR o un aviso enviado). El activo
    # es el de valor más alto. Aparte de `ultimo_uso` para que un aviso no alargue la vigencia del vínculo (AVI-16).
    elegido_en: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Aviso(Base):
    """Aviso saliente iniciado por el sistema anfitrión (`contrato/AVISOS.md`). `(sistema_id, id_evento)` lo hace
    idempotente; `texto` se borra al terminar el envío (es dato de negocio ajeno al asistente)."""

    __tablename__ = "avisos"
    __table_args__ = (
        UniqueConstraint("sistema_id", "id_evento"),
        Index("ix_aviso_cola", "estado", "proximo_intento"),  # reclamo del worker
        Index("ix_aviso_numero", "sistema_id", "wa_id", "enviado_en"),  # topes diarios y pendientes por número
        Index("ix_aviso_creado", "creado_en"),  # purga
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sistema_id: Mapped[str] = mapped_column(String(64))
    id_evento: Mapped[str] = mapped_column(String(128))
    hash: Mapped[str] = mapped_column(String(64))  # sha256 del payload canónico
    wa_id: Mapped[str] = mapped_column(String(32))
    usuario_ref: Mapped[str] = mapped_column(String(256))
    tipo: Mapped[str] = mapped_column(String(64))
    ref: Mapped[str | None] = mapped_column(String(40))  # el único dato del contexto que llega al historial
    texto: Mapped[str | None] = mapped_column(Text)
    estado: Mapped[str] = mapped_column(String(16), server_default="pendiente")
    intentos: Mapped[int] = mapped_column(Integer, server_default="0")
    proximo_intento: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    lease_hasta: Mapped[datetime | None] = mapped_column(_ahora())
    caduca_en: Mapped[datetime] = mapped_column(_ahora())
    error: Mapped[str | None] = mapped_column(String(200))
    # Por qué se pospuso por última vez (`diferir`): tope_numero, tope_sistema, tope_sesion o conversando. Solo vale
    # mientras `proximo_intento` está en el futuro; vencido, el aviso está «en cola».
    motivo_espera: Mapped[str | None] = mapped_column(String(32))
    mensaje_id: Mapped[str | None] = mapped_column(String(128))
    enviado_en: Mapped[datetime | None] = mapped_column(_ahora())
    creado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())


class ToolEstado(Base):
    """Solo excepciones al valor por defecto (lectura sí, escritura no): una tool nueva del manifiesto no se
    enciende sola."""

    __tablename__ = "tool_estado"

    sistema_id: Mapped[str] = mapped_column(
        ForeignKey("sistema.id", ondelete="CASCADE"), primary_key=True
    )
    tool: Mapped[str] = mapped_column(String(128), primary_key=True)
    habilitada: Mapped[bool] = mapped_column(Boolean)
    # Solo destructivas: huella de la definición que aprobó un admin del panel (nunca viene del YAML).
    aprobada_huella: Mapped[str | None] = mapped_column(String(64))
    actualizado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    actualizado_por: Mapped[str | None] = mapped_column(String(200))


class RegistroVersion(Base):
    """Una sola fila. Cada cambio al registro la incrementa en la misma transacción; las réplicas la sondean."""

    __tablename__ = "registro_version"
    __table_args__ = (CheckConstraint("id = 1", name="ck_registro_version_unica"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    version: Mapped[int] = mapped_column(BigInteger, server_default="0")


class AdminUsuario(Base):
    """Usuario del panel de administración (no confundir con los usuarios finales, que llegan en el JWT)."""

    __tablename__ = "admin_usuario"
    __table_args__ = (CheckConstraint("rol IN ('admin', 'operador')", name="ck_admin_usuario_rol"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True)  # siempre en minúsculas
    hash: Mapped[str] = mapped_column(String(200))  # argon2id
    rol: Mapped[str] = mapped_column(String(16))
    activo: Mapped[bool] = mapped_column(Boolean, server_default="true")
    fallos: Mapped[int] = mapped_column(Integer, server_default="0")
    bloqueado_hasta: Mapped[datetime | None] = mapped_column(_ahora())
    ultimo_login: Mapped[datetime | None] = mapped_column(_ahora())
    creado_en: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())


class AdminSesion(Base):
    """Sesión del panel. Solo se guarda el SHA-256 del token (el valor en claro vive en la cookie)."""

    __tablename__ = "admin_sesion"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    usuario_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("admin_usuario.id", ondelete="CASCADE"), index=True
    )
    csrf: Mapped[str] = mapped_column(String(64))
    creada: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())
    expira: Mapped[datetime] = mapped_column(_ahora())  # tope absoluto
    ultimo_uso: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now())


class AdminAuditoria(Base):
    """Quién cambió qué en el panel. `antes`/`despues` nunca llevan secretos."""

    __tablename__ = "admin_auditoria"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    fecha: Mapped[datetime] = mapped_column(_ahora(), server_default=func.now(), index=True)
    actor: Mapped[str] = mapped_column(String(320))  # email, o `token` para la automatización
    accion: Mapped[str] = mapped_column(String(64))
    objetivo: Mapped[str | None] = mapped_column(String(200))
    antes: Mapped[dict | None] = mapped_column(JSONB)
    despues: Mapped[dict | None] = mapped_column(JSONB)
    ip: Mapped[str | None] = mapped_column(String(64))
