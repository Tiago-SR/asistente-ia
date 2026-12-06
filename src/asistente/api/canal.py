"""Webhook de los canales de mensajería. Sin sesión ni CSRF: la autenticidad la decide el proveedor (firma). Una ruta
por sistema (Meta) o por sesión de mensajería (OpenWA, `/canal/sesion/{id}/webhook`); todo fallo es la misma 403,
para no enumerar sistemas ni sesiones.

`/canal/{id}/webhook` sirve a un sistema Meta y, si no lo es, a la sesión cuya `ruta_heredada` es `id` (la sesión
migrada de fiscalst conserva `/canal/fiscalst/webhook` hasta que se reconfigure OpenWA). Ver
`whatsapp/openwa-sesion-entidad-plan.md`.

El POST responde 200 enseguida (el proveedor reintenta si tarda) y el trabajo sigue en segundo plano."""

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import PlainTextResponse

from asistente.api.canal_flujo import enrutar, procesar
from asistente.api.deps import servicios
from asistente.api.errores import ErrorApi
from asistente.core import canales
from asistente.core.canales.base import MOTIVOS_FALLO as MOTIVOS
from asistente.core.canales.base import Canal
from asistente.core.canales.config import CanalOpenWAConfig
from asistente.core.canales.openwa import CanalOpenWA
from asistente.servicios import Servicios

log = logging.getLogger(__name__)
router = APIRouter()
UMBRAL_FALLIDOS = 5  # envíos fallidos en una hora que se registran como error


def canal_de(svc: Servicios, sistema_id: str, *, habilitado: bool = True) -> Canal | None:
    """El canal con el que el sistema envía: el propio (Meta) o el de su sesión (OpenWA), si el sistema no tiene
    advertencia y la sesión está habilitada, sin error y con secretos."""
    s = svc.registro.obtener(sistema_id)
    if s is None or (habilitado and not s.habilitado):
        return None
    cm = s.canal_mensajeria
    if isinstance(cm, CanalOpenWAConfig):
        ses = svc.registro.sesion(cm.sesion)
        if sistema_id in svc.registro.advertencias or ses is None or not ses.utilizable:
            return None
        return canal_de_sesion(svc, cm.sesion)
    return canales.para(cm, lambda c: svc.registro.secreto(sistema_id, c), svc.http)


def canal_de_sesion(svc: Servicios, sesion_id: str) -> CanalOpenWA | None:
    """El canal de la sesión con su config y sus secretos (habilitada o no), o None si no existe, está en error o le
    faltan secretos. Lo usan el webhook, `probar` y `canal_de`."""
    ses = svc.registro.sesion(sesion_id)
    if ses is None or ses.config is None:
        return None
    return CanalOpenWA.crear(ses.config, lambda c: svc.registro.secreto_sesion(sesion_id, c), svc.http)


def _canal_sesion(svc: Servicios, sesion_id: str | None) -> Canal:
    """La sesión acepta el webhook si existe, está habilitada, sin error, con secretos y con al menos un miembro
    habilitado."""
    ses = svc.registro.sesion(sesion_id) if sesion_id else None
    canal = canal_de_sesion(svc, ses.id) if ses is not None and ses.utilizable and svc.registro.miembros(ses.id) else None
    if canal is None:
        raise ErrorApi(403, "no_autorizado")
    return canal


def _ruta(svc: Servicios, ruta_id: str) -> tuple[Canal, str | None]:
    """`/canal/{id}/webhook`: (canal, None) si `id` es un sistema Meta habilitado; (canal, sesión) si es la ruta
    heredada de una sesión; si no, 403."""
    s = svc.registro.obtener(ruta_id)
    if s is not None and not isinstance(s.canal_mensajeria, CanalOpenWAConfig):
        canal = canal_de(svc, ruta_id)  # Meta (un sistema OpenWA nunca tiene ruta propia)
        if canal is not None:
            return canal, None
    sesion = svc.registro.sesion_por_ruta(ruta_id)
    return _canal_sesion(svc, sesion), sesion


@router.get("/canal/{sistema_id}/webhook")
async def verificar(sistema_id: str, request: Request, svc: Servicios = Depends(servicios)) -> PlainTextResponse:
    return _desafio(_ruta(svc, sistema_id)[0], request)


@router.get("/canal/sesion/{sesion_id}/webhook")
async def verificar_sesion(sesion_id: str, request: Request, svc: Servicios = Depends(servicios)) -> PlainTextResponse:
    return _desafio(_canal_sesion(svc, sesion_id), request)


def _desafio(canal: Canal, request: Request) -> PlainTextResponse:
    desafio = canal.verificar_suscripcion(dict(request.query_params))
    if desafio is None:
        raise ErrorApi(403, "no_autorizado")
    return PlainTextResponse(desafio)


@router.post("/canal/{sistema_id}/webhook")
async def recibir(sistema_id: str, request: Request, tareas: BackgroundTasks,
                  svc: Servicios = Depends(servicios)) -> dict:
    canal, sesion = _ruta(svc, sistema_id)
    return await _recibir(svc, canal, sesion or sistema_id, sesion is not None, request, tareas)


@router.post("/canal/sesion/{sesion_id}/webhook")
async def recibir_sesion(sesion_id: str, request: Request, tareas: BackgroundTasks,
                         svc: Servicios = Depends(servicios)) -> dict:
    return await _recibir(svc, _canal_sesion(svc, sesion_id), sesion_id, True, request, tareas)


async def _recibir(svc: Servicios, canal: Canal, clave: str, es_sesion: bool, request: Request,
                   tareas: BackgroundTasks) -> dict:
    """`clave`: el sistema (Meta) o la sesión. Con ella se cuentan las firmas inválidas, se deduplica y se registra."""
    cuerpo = await request.body()  # TopeCuerpo ya cortó lo desmesurado
    if not canal.autenticar(str(request.url), cuerpo, dict(request.headers)):
        if svc.canal_eventos is not None:  # un secreto mal cargado tira todo en silencio: se cuenta por hora
            try:
                await svc.canal_eventos.firma_invalida(clave)
            except Exception:
                log.exception("canal %s: no se pudo contar la firma inválida", clave)
        raise ErrorApi(403, "no_autorizado")
    entrantes, estados = canal.parsear(cuerpo)
    log.info("canal %s: webhook firmado con %d mensajes y %d estados", clave, len(entrantes), len(estados))
    for e in estados:
        if e.estado == "fallido":
            log.warning("canal %s: envío fallido id=%s codigo=%s (%s)", clave, e.id, e.codigo_error,
                        MOTIVOS.get(e.codigo_error, "otro"))
        await svc.canal_mensajes.actualizar_estado(
            clave, e.id, e.estado, str(e.codigo_error) if e.codigo_error is not None else None)
        if e.estado == "fallido":
            n = len(await svc.canal_mensajes.fallidos(clave, datetime.now(UTC) - timedelta(hours=1), UMBRAL_FALLIDOS))
            if n >= UMBRAL_FALLIDOS:
                log.error("canal %s: %d envíos fallidos en la última hora", clave, n)
    for m in entrantes:
        # Solo metadatos, nunca contenido. Un reenvío (mismo id) no se procesa de nuevo.
        if await svc.canal_mensajes.registrar_entrada(clave, m.id, m.contacto, m.tipo):
            # Un solo camino de entrada por sesión: `enrutar` decide el sistema (con uno o varios miembros).
            tareas.add_task(enrutar if es_sesion else procesar, svc, clave, canal, m)
        elif svc.canal_eventos is not None:
            try:
                await svc.canal_eventos.reenvio(clave, m.id)
            except Exception:
                log.exception("canal %s: no se pudo contar el reenvío", clave)
    return {"ok": True}
