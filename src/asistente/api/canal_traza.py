"""Traza de un mensaje entrante del canal para el registro operativo (panel → Mensajería).

Un objeto por mensaje, guardado en una contextvar mientras se procesa: el flujo solo anota (`destino`, `descartar`,
`error`, `nota`, `dato`) y `trazar` escribe la fila una vez al empezar (`recibido`) y otra al terminar, en un
`finally`. Si nada marcó el desenlace y no salió ningún mensaje, queda `sin_respuesta / desconocido`: así un `return`
silencioso sin instrumentar se ve en el panel en lugar de esconderse.

Nunca rompe el flujo: un fallo al escribir solo se loguea. Nunca guarda contenido ni el código de VINCULAR."""

import contextlib
import contextvars
import logging
from collections.abc import AsyncIterator
from enum import StrEnum

from asistente.core.canales.base import Entrante

log = logging.getLogger(__name__)


class Motivo(StrEnum):
    """Única fuente de los motivos del registro. Uno desconocido se guarda como `otro`."""

    # entrada descartada o sin respuesta
    SIN_VINCULO = "sin_vinculo"
    PREFIJO_DESCONOCIDO = "prefijo_desconocido"
    CUPO_ENTRADA = "cupo_entrada"
    CUPO_VINCULAR = "cupo_vincular"
    CODIGO_INVALIDO = "codigo_invalido"  # el sistema respondió 404 al VINCULAR
    SISTEMA_NO_DISPONIBLE = "sistema_no_disponible"  # VINCULAR sin respuesta válida del sistema
    TOKEN_404 = "token_404"  # el sistema ya no reconoce el vínculo (se desactiva)
    TOKEN_403 = "token_403"
    TOKEN_TIMEOUT = "token_timeout"
    TOKEN_ERROR = "token_error"  # conexión, otro HTTP o respuesta inválida
    TOKEN_INVALIDO = "token_invalido"  # el JWT emitido no validó
    SIN_TOKEN_CANAL = "sin_token_canal"
    SISTEMA_AJENO = "sistema_ajeno"
    BOTON_INVALIDO = "boton_invalido"
    SIN_SISTEMA = "sin_sistema"
    # entrada respondida con un aviso, o turno fallido
    MEDIO_NO_SOPORTADO = "medio_no_soportado"
    MENSAJE_LARGO = "mensaje_largo"
    SIN_IMAGENES = "sin_imagenes"
    MEDIO_INVALIDO = "medio_invalido"
    LLM_NO_CONFIGURADO = "llm_no_configurado"
    CUOTA = "cuota"
    TURNO_INCOMPLETO = "turno_incompleto"
    PROPUESTA_VENCIDA = "propuesta_vencida"
    NO_CONFIRMADA = "no_confirmada"
    ACCION_FALLIDA = "accion_fallida"
    ARCHIVO_NO_DISPONIBLE = "archivo_no_disponible"
    DOCUMENTO_SIN_CONFIRMAR = "documento_sin_confirmar"
    ERROR_ENVIO = "error_envio"
    ERROR_INESPERADO = "error_inesperado"
    # aviso rechazado al recibirlo (POST /sistemas/{id}/avisos): el código de error del contrato
    DESTINATARIO_INVALIDO = "destinatario_invalido"
    DEMASIADOS_PENDIENTES = "demasiados_pendientes"
    ID_EVENTO_CONFLICTO = "id_evento_conflicto"
    TIPO_NO_PERMITIDO = "tipo_no_permitido"
    TEXTO_DEMASIADO_LARGO = "texto_demasiado_largo"
    ADJUNTO_NO_SOPORTADO = "adjunto_no_soportado"
    SOLICITUD_INVALIDA = "solicitud_invalida"
    CUERPO_DEMASIADO_GRANDE = "cuerpo_demasiado_grande"
    DESCONOCIDO = "desconocido"
    OTRO = "otro"


_MOTIVOS = frozenset(m.value for m in Motivo)


def motivo_valido(motivo: str | None) -> str | None:
    return None if motivo is None else motivo if motivo in _MOTIVOS else Motivo.OTRO.value


class Traza:
    def __init__(self, sesion: str, m: Entrante) -> None:
        self.sesion, self.mensaje_id, self.contacto = sesion, m.id, m.contacto
        self.tipo = "boton" if m.tipo == "boton" else "mensaje"
        self.medio = m.tipo
        self.sistema_id: str | None = None
        self.resultado: str | None = None
        self.motivo: str | None = None
        self.codigo: str | None = None
        self.request_id: str | None = None
        self.detalle: dict = {"largo": len(m.texto)} if m.texto else {}
        self.salidas = 0
        self.evento_id: int | None = None

    def destino(self, sistema_id: str | None) -> None:
        self.sistema_id = sistema_id

    def descartar(self, motivo: Motivo, codigo: str | None = None) -> None:
        self.resultado, self.motivo, self.codigo = "descartado", motivo, codigo

    def error(self, motivo: Motivo, codigo: str | None = None) -> None:
        self.resultado, self.motivo, self.codigo = "error", motivo, codigo

    def nota(self, motivo: Motivo, codigo: str | None = None) -> None:
        """Un motivo informativo que no cambia el resultado (p. ej. respondido con «solo texto»)."""
        self.motivo, self.codigo = motivo, codigo

    def dato(self, **valores) -> None:
        self.detalle.update({k: v for k, v in valores.items() if v is not None})

    def final(self) -> tuple[str, str | None]:
        if self.resultado is not None:
            return self.resultado, self.motivo
        if self.salidas:
            return "procesado", self.motivo
        return "sin_respuesta", self.motivo or Motivo.DESCONOCIDO


_actual: contextvars.ContextVar[Traza | None] = contextvars.ContextVar("canal_traza", default=None)


def actual() -> Traza | None:
    return _actual.get()


@contextlib.asynccontextmanager
async def trazar(svc, sesion: str, m: Entrante) -> AsyncIterator[Traza | None]:
    """La traza de `m`. Si ya hay una activa (p. ej. `procesar` llamado desde `enrutar`), es la misma."""
    if (t := _actual.get()) is not None:
        yield t
        return
    registro = getattr(svc, "canal_eventos", None)
    t = Traza(sesion, m)
    if registro is not None:
        try:
            t.evento_id = await registro.abrir_entrada(sesion, m.id, m.contacto, t.tipo, t.medio,
                                                       detalle=t.detalle or None)
        except Exception:
            log.exception("canal %s: no se pudo registrar la entrada", sesion)
    token = _actual.set(t)
    try:
        yield t
    except BaseException:
        if t.resultado is None:
            t.error(Motivo.ERROR_INESPERADO)
        raise
    finally:
        _actual.reset(token)
        if registro is not None and t.evento_id is not None:
            resultado, motivo = t.final()
            try:
                await registro.cerrar_entrada(
                    t.evento_id, sistema_id=t.sistema_id, tipo=t.tipo, resultado=resultado,
                    motivo=motivo_valido(motivo), codigo=(t.codigo or None) and str(t.codigo)[:32],
                    request_id=t.request_id, detalle=t.detalle or None)
            except Exception:
                log.exception("canal %s: no se pudo cerrar la entrada", sesion)


async def registrar_salida(svc, *, sesion: str, sistema_id: str | None, contacto: str | None, tipo: str,
                           resultado: str, motivo: str | None = None, codigo: str | None = None,
                           mensaje_id: str | None = None, aviso_id: int | None = None,
                           detalle: dict | None = None) -> None:
    """Un mensaje que el asistente intentó enviar. Con una traza activa, se ata a la entrada que lo originó."""
    t = _actual.get()
    if t is not None and resultado == "enviado":
        t.salidas += 1
    registro = getattr(svc, "canal_eventos", None)
    if registro is None:
        return
    try:
        await registro.salida(
            sesion_id=sesion, sistema_id=sistema_id, contacto=contacto, tipo=tipo, resultado=resultado,
            motivo=motivo_valido(motivo), codigo=None if codigo is None else str(codigo)[:32],
            mensaje_id=mensaje_id and mensaje_id[:128], respuesta_a=t.mensaje_id[:128] if t else None,
            aviso_id=aviso_id, request_id=t.request_id if t else None, detalle=detalle)
    except Exception:
        log.exception("canal %s: no se pudo registrar la salida", sesion)
