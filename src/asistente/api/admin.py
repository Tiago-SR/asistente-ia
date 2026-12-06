"""Endpoints de operación del panel.

Dos formas de entrar: el token estático `ASISTENTE_ADMIN_TOKEN` (automatización: sin cookie, no sufre CSRF) o la
sesión de un usuario admin (cookie HttpOnly + Origin propio + cabecera `X-CSRF` en lo que no sea GET).
/admin y /panel no se exponen en el proxy (túnel ssh, deploy/VPS.md) y `api/acceso_admin.py` lo refuerza; el
login se suma a eso, no lo reemplaza.
"""

import asyncio
import hmac
import ipaddress
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import DBAPIError

from asistente import precios
from asistente.api.canal import canal_de, canal_de_sesion
from asistente.api.deps import servicios
from asistente.api.errores import ErrorApi
from asistente.core.canales.base import MOTIVOS_FALLO, ErrorCanal
from asistente.core.red import resolver_dns
from asistente.servicios import Servicios, reglas_red
from asistente.sistemas import escritura, escritura_sesion
from asistente.sistemas.escritura import ErrorEscritura
from asistente.sistemas.manifiesto import NOMBRE_DESTRUCTIVO_RE, ManifiestoInvalido
from asistente.sistemas.permisos import tool_permitida
from asistente.store.admin import DURACION_MAX, AdminSql, ErrorAdmin, SesionAdmin
from asistente.store.lectura_metricas import (
    ORDENES,
    RANGO_CRUDOS_MAX_DIAS,
    MetricasLectura,
)
from asistente.store.uso import consumo_del_mes, consumo_voz_del_mes

router = APIRouter(prefix="/admin/api")

_LECTURA = {"GET", "HEAD", "OPTIONS"}
_VENTANA_IP_S = 900.0
_FALLOS_IP_MAX = 10


@dataclass(frozen=True)
class Actor:
    nombre: str  # email, o `token`
    rol: str
    csrf: str | None = None


def _store(svc: Servicios) -> AdminSql:
    if svc.sesiones is None:
        raise ErrorApi(503, "sin_base_de_datos")
    return svc.admin or AdminSql(svc.sesiones)


def _nombre_cookie(svc: Servicios) -> str:
    return "__Host-admin" if svc.settings.admin_cookie_secure else "admin"


def _origen_propio(request: Request, svc: Servicios) -> bool:
    origen = request.headers.get("origin")
    if not origen:
        return False
    extra = {o.strip() for o in svc.settings.admin_origenes.split(",") if o.strip()}
    return origen in extra or urlsplit(origen).netloc == request.headers.get("host")


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _actor(request: Request, svc: Servicios) -> Actor:
    esquema, _, token = request.headers.get("authorization", "").partition(" ")
    if esquema.lower() == "bearer":
        esperado = svc.settings.admin_token
        if not esperado:
            raise ErrorApi(503, "admin_deshabilitado")
        if not hmac.compare_digest(token.encode(), esperado.encode()):
            raise ErrorApi(401, "no_autorizado", {"WWW-Authenticate": "Bearer"})
        return Actor("token", "admin")
    cookie = request.cookies.get(_nombre_cookie(svc))
    if cookie and svc.sesiones is not None:
        ses = await _store(svc).sesion(cookie)
        if ses is not None:
            if request.method not in _LECTURA:
                enviado = request.headers.get("x-csrf", "")
                if not _origen_propio(request, svc) or not hmac.compare_digest(
                        enviado.encode(), ses.csrf.encode()):
                    raise ErrorApi(403, "csrf")
            return Actor(ses.email, ses.rol, ses.csrf)
    if not cookie and not svc.settings.admin_token:
        raise ErrorApi(503, "admin_deshabilitado")
    raise ErrorApi(401, "no_autorizado")


async def actor(request: Request, svc: Servicios = Depends(servicios)) -> Actor:
    a = await _actor(request, svc)
    request.state.actor = a
    return a


async def admin(request: Request, svc: Servicios = Depends(servicios)) -> Servicios:
    await actor(request, svc)
    return svc


# Permisos por rol. Las escrituras exigen una sesión de usuario (el token estático es solo automatización:
# recargar y leer). Abrir algo al operador es cambiar esta tabla, no cada endpoint.
PERMISOS: dict[str, frozenset[str]] = {
    "admin": frozenset({"sistemas.escribir", "sistemas.leer", "usuarios.gestionar", "auditoria.leer", "metricas.leer",
                        "canal.leer"}),
    "operador": frozenset({"metricas.leer"}),
}


def requiere(permiso: str, token_ok: bool = False):
    async def dependencia(request: Request, svc: Servicios = Depends(servicios)) -> Servicios:
        a = await actor(request, svc)
        if a.nombre == "token":
            if not token_ok:
                raise ErrorApi(403, "permiso_insuficiente")
        elif permiso not in PERMISOS.get(a.rol, frozenset()):
            raise ErrorApi(403, "permiso_insuficiente")
        if svc.sesiones is None:
            raise ErrorApi(503, "sin_base_de_datos")
        return svc
    return dependencia


def _solo_admin_o_token(a: Actor) -> None:
    """Recargar manifiestos: admin o el token de automatización; el operador no."""
    if a.nombre != "token" and a.rol != "admin":
        raise ErrorApi(403, "permiso_insuficiente")


async def _tras_escribir(svc: Servicios, respuesta: dict) -> dict:
    """La réplica que escribe recarga al momento; las otras lo ven con el sondeo (hasta 5 s)."""
    try:
        await svc.registro.recargar_async()
    except Exception:  # noqa: BLE001 el commit ya ocurrió: se informa y el sondeo lo corrige
        respuesta = {**respuesta, "aviso": "recarga_pendiente"}
    return respuesta


def _fallo(e: ErrorEscritura) -> ErrorApi:
    return ErrorApi(e.estado, e.codigo, datos=e.datos)


_ESCRIBIR = Depends(requiere("sistemas.escribir"))
_LEER = Depends(requiere("sistemas.leer", token_ok=True))  # el token de automatización puede leer, no escribir
_ESPERA_MANIFIESTO_S = 3.0  # tope por sistema al listar
_USUARIOS = Depends(requiere("usuarios.gestionar"))
_AUDITORIA = Depends(requiere("auditoria.leer"))
_METRICAS = Depends(requiere("metricas.leer"))
_CANAL = Depends(requiere("canal.leer"))  # el registro fila por fila (quién escribe, cuándo, a qué sistema): solo admin
_CANAL_RESUMEN = Depends(requiere("metricas.leer", token_ok=True))  # conteos e indicadores: también operador y token


class _Secretos(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    token_manifiesto: str | None = Field(default=None, max_length=4096, repr=False)
    llm_api_key: str | None = Field(default=None, max_length=4096, repr=False)
    auth_hs256: str | None = Field(default=None, max_length=4096, repr=False)
    token_canal: str | None = Field(default=None, max_length=4096, repr=False)
    token_avisos: str | None = Field(default=None, max_length=4096, repr=False)
    token_avisos_anterior: str | None = Field(default=None, max_length=4096, repr=False)


class _Crear(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: dict


class _Actualizar(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    config: dict
    secretos: _Secretos = Field(default_factory=_Secretos, repr=False)
    confirmar: bool = False  # cambio de número: desactiva los vínculos del sistema (409 `cambio_de_sesion` sin él)


class _SecretosSesion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    owa_api_key: str | None = Field(default=None, max_length=4096, repr=False)
    owa_webhook_secret: str | None = Field(default=None, max_length=4096, repr=False)


class _CrearSesion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(max_length=64)
    nombre: str = Field(max_length=200)
    habilitada: bool = True
    config: dict
    secretos: _SecretosSesion = Field(default_factory=_SecretosSesion, repr=False)


class _ActualizarSesion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    nombre: str | None = Field(default=None, max_length=200)
    habilitada: bool | None = None
    config: dict | None = None
    ruta_heredada: None = Field(default=None)  # solo para quitarla (`null`); ver `escritura_sesion`
    confirmar: bool = False
    secretos: _SecretosSesion = Field(default_factory=_SecretosSesion, repr=False)


class _Secreto(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    valor: str = Field(max_length=4096, repr=False)


class _EstadoTool(BaseModel):
    model_config = ConfigDict(extra="forbid")
    habilitada: bool
    confirmo_nombre: str | None = Field(default=None, max_length=128)  # obligatorio para encender una destructiva


class _UsuarioNuevo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=320)
    clave: str = Field(max_length=200, repr=False)
    rol: str = Field(max_length=16)


class _UsuarioCambio(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rol: str | None = Field(default=None, max_length=16)
    activo: bool | None = None


class _Clave(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clave: str = Field(max_length=200, repr=False)


class _ClavePropia(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actual: str = Field(max_length=200, repr=False)
    nueva: str = Field(max_length=200, repr=False)


class _Login(BaseModel):
    email: str = Field(max_length=320)
    clave: str = Field(max_length=200)


def _ip_distinguible(ip: str | None) -> bool:
    """Una IP privada o de loopback (túnel ssh, proxy, red docker) es la de todos los operadores a la vez: contarla
    haría que los fallos de uno bloqueen a los demás. El bloqueo por cuenta sigue vigente."""
    try:
        return ip is not None and ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def _fallos_ip(request: Request) -> deque[float]:
    estado = request.app.state
    if not hasattr(estado, "admin_fallos_ip"):
        estado.admin_fallos_ip = {}
    if len(estado.admin_fallos_ip) > 1000:  # tope: se descartan las IPs cuya ventana ya venció
        corte = time.monotonic() - _VENTANA_IP_S
        estado.admin_fallos_ip = {k: d for k, d in estado.admin_fallos_ip.items() if d and d[-1] > corte}
    return estado.admin_fallos_ip.setdefault(_ip(request), deque())


@router.post("/login")
async def login(datos: _Login, request: Request, response: Response,
                svc: Servicios = Depends(servicios)) -> dict:
    if not _origen_propio(request, svc):
        raise ErrorApi(403, "csrf")
    contar_ip = _ip_distinguible(_ip(request))
    fallos = _fallos_ip(request)
    ahora = time.monotonic()
    while fallos and ahora - fallos[0] > _VENTANA_IP_S:
        fallos.popleft()
    if contar_ip and len(fallos) >= _FALLOS_IP_MAX:
        raise ErrorApi(429, "demasiados_intentos")
    store = _store(svc)
    if contar_ip:
        fallos.append(ahora)  # se cuenta antes del await: así los intentos en paralelo también suman
    res = await store.login(datos.email, datos.clave)
    if res is None:
        await store.auditar(datos.email.strip().lower()[:320], "login_fallido", ip=_ip(request))
        raise ErrorApi(401, "credenciales_invalidas")  # mismo mensaje en todos los casos
    token, ses = res
    fallos.clear()
    response.set_cookie(_nombre_cookie(svc), token, max_age=int(DURACION_MAX.total_seconds()), path="/",
                        httponly=True, secure=svc.settings.admin_cookie_secure, samesite="strict")
    await store.auditar(ses.email, "login", ip=_ip(request))
    return _publico(ses)


def _publico(ses: SesionAdmin | Actor) -> dict:
    email = ses.email if isinstance(ses, SesionAdmin) else ses.nombre
    return {"email": email, "rol": ses.rol, "csrf": ses.csrf}


@router.get("/yo")
async def yo(a: Actor = Depends(actor)) -> dict:
    return _publico(a)


@router.post("/logout")
async def logout(request: Request, response: Response, a: Actor = Depends(actor),
                 svc: Servicios = Depends(servicios)) -> dict:
    cookie = request.cookies.get(_nombre_cookie(svc))
    if cookie:
        await _store(svc).cerrar(cookie)
    response.delete_cookie(_nombre_cookie(svc), path="/")
    await _store(svc).auditar(a.nombre, "logout", ip=_ip(request))
    return {"ok": True}


@router.post("/recargar")
async def recargar(request: Request, a: Actor = Depends(actor), svc: Servicios = Depends(servicios)) -> dict:
    _solo_admin_o_token(a)
    await svc.registro.recargar_async()
    svc.manifiestos.invalidar()
    svc.autenticador.invalidar_jwks()
    if svc.sesiones is not None:
        await _store(svc).auditar(a.nombre, "recargar", ip=_ip(request))
    return {"sistemas": len(svc.registro.todos()), "errores": svc.registro.errores}


@router.get("/sistemas")
async def sistemas(svc: Servicios = _LEER) -> dict:
    """Lista del registro sin tocar la red: el estado de los manifiestos va aparte (`/manifiestos`)."""
    if svc.sesiones is None:
        return {"sistemas": [{"id": s.id, "nombre": s.nombre, "habilitado": True, "activo": True}
                             for s in svc.registro.todos()],
                "invalidos": svc.registro.errores}
    return await _sistemas_bd(svc)


async def _estado_manifiesto(svc: Servicios, sistema_id: str) -> dict:
    """Acotado: un sistema caído no debe dejar la respuesta colgada hasta su timeout."""
    try:
        m = await asyncio.wait_for(svc.manifiestos.obtener(sistema_id), _ESPERA_MANIFIESTO_S)
    except ManifiestoInvalido as e:
        return {"ok": False, "error": str(e), "tools_lectura": 0}
    except TimeoutError:
        return {"ok": False, "error": "el sistema no respondió a tiempo", "tools_lectura": 0}
    return {"ok": True, "error": None, "tools_lectura": len(m.tools_lectura())}


@router.get("/manifiestos")
async def manifiestos(svc: Servicios = _LEER) -> dict:
    """Estado del manifiesto de cada sistema activo, en paralelo: tarda lo que el más lento (con tope)."""
    ids = [s.id for s in svc.registro.todos()]
    estados = await asyncio.gather(*(_estado_manifiesto(svc, i) for i in ids))
    return {"manifiestos": dict(zip(ids, estados, strict=True))}


async def _sistemas_bd(svc: Servicios) -> dict:
    """Lista del registro en BD: incluye los deshabilitados y los inválidos, con su versión y secretos."""
    assert svc.sesiones is not None
    filas = await escritura.listar(svc.sesiones)
    estado = []
    for f in filas:
        activo = svc.registro.obtener(f["id"]) is not None
        estado.append({**f, "activo": activo,
                       "ultimo_error": None if activo else svc.registro.errores.get(f["id"]),
                       "advertencia": svc.registro.advertencias.get(f["id"])})
    return {"sistemas": estado, "invalidos": svc.registro.errores}


_DNS_TOPE_S = 3.0


def _verificar_adjuntos(config: dict, svc: Servicios) -> None:
    """Los límites de imágenes del sistema no pueden superar el techo global (env); el modelo no lo exige para que
    bajar el env no impida cargar sistemas ya guardados."""
    adj, cfg = config.get("adjuntos"), svc.settings
    if not isinstance(adj, dict):
        return
    for campo, techo in (("max_archivos", cfg.max_imagenes), ("max_kb", cfg.max_imagen_kb)):
        v = adj.get(campo)
        if isinstance(v, int) and not isinstance(v, bool) and v > techo:
            raise ErrorApi(422, f"adjuntos_{campo}_sobre_el_techo")


async def _verificar_destinos(config: dict, svc: Servicios) -> None:
    """Rechaza al guardar una URL que el servicio no podría usar (loopback, red privada o metadatos que no figuren
    en ASISTENTE_HOSTS_INTERNOS_PERMITIDOS) para dar un error claro. No es el control: ese ocurre al conectar
    (`core/red.py`), con la IP resuelta en ese momento. Un nombre que aún no resuelve se acepta."""
    reglas = reglas_red(svc.settings)
    auth, llm = config.get("auth"), config.get("llm")
    for campo, url in (("base_url", config.get("base_url")),
                       ("auth.jwks_url", auth.get("jwks_url") if isinstance(auth, dict) else None),
                       ("llm.base_url", llm.get("base_url") if isinstance(llm, dict) else None),
                       ("config.base_url", config.get("sesion_base_url"))):  # el de una sesión de mensajería
        if not isinstance(url, str) or not url:
            continue
        try:
            host = (urlsplit(url).hostname or "").rstrip(".").lower()
            puerto = urlsplit(url).port or 80
        except ValueError:
            continue  # la forma la rechaza la validación del modelo
        if not host:
            continue
        # Los Bearer (token_manifiesto, token_canal) viajan a estas URL: http solo hacia hosts internos permitidos.
        if url.lower().startswith("http://") \
                and host not in reglas.nombres:
            raise ErrorApi(422, "base_url_requiere_https", datos={"mensaje": f"{campo}: {host}"})
        try:
            ips = [ipaddress.ip_address(host)]
        except ValueError:
            try:
                ips = [ipaddress.ip_address(i.split("%", 1)[0]) for i in await asyncio.wait_for(
                    resolver_dns(host, puerto), _DNS_TOPE_S)]
            except (OSError, ValueError, TimeoutError):
                continue
        if not reglas.permite(host, ips):
            raise ErrorApi(422, "destino_no_permitido", datos={"mensaje": f"{campo}: {host}"})


@router.post("/sistemas", status_code=201)
async def crear_sistema(request: Request, datos: _Crear,
                        svc: Servicios = _ESCRIBIR) -> dict:
    """Crea el sistema DESHABILITADO: los secretos se cargan después y entonces se habilita (PUT)."""
    a = request.state.actor
    assert svc.sesiones is not None
    _verificar_adjuntos(datos.config, svc)
    await _verificar_destinos(datos.config, svc)
    try:
        r = await escritura.crear_sistema(svc.sesiones, datos.config, por=a.nombre, ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


@router.get("/sistemas/{sistema_id}")
async def sistema(sistema_id: str, svc: Servicios = _LEER) -> dict:
    if svc.sesiones is None:
        raise ErrorApi(503, "sin_base_de_datos")
    try:
        vista = await escritura.leer(svc.sesiones, sistema_id)
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return {**vista, "activo": svc.registro.obtener(sistema_id) is not None,
            "error": svc.registro.errores.get(sistema_id),
            "advertencia": svc.registro.advertencias.get(sistema_id),
            # Sesiones de mensajería a las que puede unirse (selector del canal OpenWA) y cuántos vínculos se
            # desactivarían al cambiar de número (diálogo de confirmación).
            "sesiones": [{"id": x.id, "nombre": x.nombre} for x in svc.registro.sesiones()],
            "vinculos_activos": await escritura.contar_vinculos(svc.sesiones, sistema_id)}


@router.put("/sistemas/{sistema_id}")
async def actualizar_sistema(sistema_id: str, datos: _Actualizar, request: Request,
                             svc: Servicios = _ESCRIBIR) -> dict:
    a = request.state.actor
    assert svc.sesiones is not None
    _verificar_adjuntos(datos.config, svc)
    await _verificar_destinos(datos.config, svc)
    try:
        r = await escritura.actualizar_sistema(
            svc.sesiones, svc.cifrador, sistema_id, datos.config, datos.version,
            token_manifiesto=datos.secretos.token_manifiesto, llm_api_key=datos.secretos.llm_api_key,
            auth_hs256=datos.secretos.auth_hs256, token_canal=datos.secretos.token_canal,
            token_avisos=datos.secretos.token_avisos, token_avisos_anterior=datos.secretos.token_avisos_anterior,
            confirmar=datos.confirmar, por=a.nombre, ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


@router.put("/sistemas/{sistema_id}/secretos/{campo}")
async def guardar_secreto(sistema_id: str, campo: str, datos: _Secreto, request: Request,
                          svc: Servicios = _ESCRIBIR) -> dict:
    a = request.state.actor
    assert svc.sesiones is not None
    try:
        r = await escritura.guardar_secreto(svc.sesiones, svc.cifrador, sistema_id, campo, datos.valor,
                                            datos.version, por=a.nombre, ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


@router.delete("/sistemas/{sistema_id}/secretos/{campo}")
async def borrar_secreto(sistema_id: str, campo: str, request: Request, version: int = Query(ge=1),
                         svc: Servicios = _ESCRIBIR) -> dict:
    a = request.state.actor
    assert svc.sesiones is not None
    try:
        r = await escritura.borrar_secreto(svc.sesiones, sistema_id, campo, version, por=a.nombre,
                                           ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


# --- Sesiones de mensajería (`whatsapp/openwa-sesion-entidad-plan.md`) ---

def _estado_sesion(svc: Servicios, sesion_id: str, secretos: list[str] | dict) -> str:
    """`error` (config inválida o secreto que no descifra), `incompleta` (faltan secretos) u `ok`."""
    cargada = svc.registro.sesion(sesion_id)
    if cargada is not None and cargada.error:
        return "error"
    configurados = set(secretos) if isinstance(secretos, list) else {c for c, v in secretos.items() if v["configurado"]}
    return "ok" if {"owa_api_key", "owa_webhook_secret"} <= configurados else "incompleta"


@router.get("/sesiones")
async def sesiones(svc: Servicios = _LEER) -> dict:
    assert svc.sesiones is not None
    filas = await escritura_sesion.listar(svc.sesiones)
    return {"sesiones": [{"id": f["id"], "nombre": f["nombre"], "habilitada": f["habilitada"],
                          "estado": _estado_sesion(svc, f["id"], f["secretos"]), "miembros": f["miembros"],
                          "webhook": f["webhook"], "ruta_heredada": f["ruta_heredada"],
                          "error": (c.error if (c := svc.registro.sesion(f["id"])) else None)} for f in filas]}


@router.get("/sesiones/{sesion_id}")
async def sesion(sesion_id: str, svc: Servicios = _LEER) -> dict:
    assert svc.sesiones is not None
    try:
        vista = await escritura_sesion.leer(svc.sesiones, sesion_id)
    except ErrorEscritura as e:
        raise _fallo(e) from None
    cargada = svc.registro.sesion(sesion_id)
    return {**vista, "estado": _estado_sesion(svc, sesion_id, vista["secretos"]),
            "error": cargada.error if cargada else None}


async def _destino_sesion(config: dict | None, svc: Servicios) -> None:
    if isinstance(config, dict):
        await _verificar_destinos({"sesion_base_url": config.get("base_url")}, svc)


@router.post("/sesiones", status_code=201)
async def crear_sesion(datos: _CrearSesion, request: Request, svc: Servicios = _ESCRIBIR) -> dict:
    assert svc.sesiones is not None
    await _destino_sesion(datos.config, svc)
    try:
        r = await escritura_sesion.crear_sesion(
            svc.sesiones, svc.cifrador, datos.id, datos.nombre, datos.config, habilitada=datos.habilitada,
            secretos=datos.secretos.model_dump(), por=request.state.actor.nombre, ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


@router.put("/sesiones/{sesion_id}")
async def actualizar_sesion(sesion_id: str, datos: _ActualizarSesion, request: Request,
                            svc: Servicios = _ESCRIBIR) -> dict:
    assert svc.sesiones is not None
    await _destino_sesion(datos.config, svc)
    cuerpo = datos.model_dump(include={"nombre", "habilitada", "config"}, exclude_none=True)
    if "ruta_heredada" in datos.model_fields_set:
        cuerpo["ruta_heredada"] = None
    try:
        r = await escritura_sesion.actualizar_sesion(
            svc.sesiones, svc.cifrador, sesion_id, cuerpo, datos.version, confirmar=datos.confirmar,
            secretos=datos.secretos.model_dump(), por=request.state.actor.nombre, ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


@router.put("/sesiones/{sesion_id}/secretos/{campo}")
async def guardar_secreto_sesion(sesion_id: str, campo: str, datos: _Secreto, request: Request,
                                 svc: Servicios = _ESCRIBIR) -> dict:
    assert svc.sesiones is not None
    try:
        r = await escritura_sesion.guardar_secreto_sesion(svc.sesiones, svc.cifrador, sesion_id, campo, datos.valor,
                                                          datos.version, por=request.state.actor.nombre,
                                                          ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


@router.delete("/sesiones/{sesion_id}/secretos/{campo}")
async def borrar_secreto_sesion(sesion_id: str, campo: str, request: Request, version: int = Query(ge=1),
                                confirmar: bool = False, svc: Servicios = _ESCRIBIR) -> dict:
    assert svc.sesiones is not None
    try:
        r = await escritura_sesion.borrar_secreto_sesion(svc.sesiones, sesion_id, campo, version, confirmar=confirmar,
                                                         por=request.state.actor.nombre, ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


@router.delete("/sesiones/{sesion_id}")
async def eliminar_sesion(sesion_id: str, request: Request, version: int = Query(ge=1),
                          svc: Servicios = _ESCRIBIR) -> dict:
    assert svc.sesiones is not None
    try:
        r = await escritura_sesion.eliminar_sesion(svc.sesiones, sesion_id, version, por=request.state.actor.nombre,
                                                   ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, r)


@router.post("/sesiones/{sesion_id}/probar")
async def probar_sesion(sesion_id: str, request: Request, svc: Servicios = _ESCRIBIR) -> dict:
    if svc.registro.sesion(sesion_id) is None:
        raise ErrorApi(404, "sesion_inexistente")
    canal = canal_de_sesion(svc, sesion_id)  # aunque esté deshabilitada
    if canal is None:
        raise ErrorApi(409, "canal_sin_configurar")
    try:
        r = {"ok": True, **await canal.probar()}
    except ErrorCanal as e:
        r = {"ok": False, "error": str(e)}
    await _store(svc).auditar(request.state.actor.nombre, "sesion_probar", escritura_sesion.objetivo(sesion_id),
                              despues={"ok": r["ok"]}, ip=_ip(request))
    return r


def _falla_admin(e: ErrorAdmin) -> ErrorApi:
    estado = {"usuario_inexistente": 404, "ultimo_admin": 409, "auto_cambio": 409,
              "clave_actual_incorrecta": 403}.get(e.codigo, 422)
    return ErrorApi(estado, e.codigo if e.codigo != "invalido" else "usuario_invalido",
                    datos={"mensaje": str(e)})


@router.get("/usuarios")
async def usuarios(svc: Servicios = _USUARIOS) -> dict:
    return {"usuarios": await _store(svc).listar_usuarios()}


@router.post("/usuarios", status_code=201)
async def crear_usuario(datos: _UsuarioNuevo, request: Request, svc: Servicios = _USUARIOS) -> dict:
    a = request.state.actor
    try:
        await _store(svc).crear_usuario(datos.email, datos.clave, datos.rol)
    except ErrorAdmin as e:
        raise _falla_admin(e) from None
    email = datos.email.strip().lower()
    await _store(svc).auditar(a.nombre, "usuario_crear", email, despues={"rol": datos.rol}, ip=_ip(request))
    return {"email": email, "rol": datos.rol}


@router.patch("/usuarios/{usuario_id}")
async def modificar_usuario(usuario_id: uuid.UUID, datos: _UsuarioCambio, request: Request,
                            svc: Servicios = _USUARIOS) -> dict:
    a = request.state.actor
    try:
        r = await _store(svc).modificar_usuario(usuario_id, rol=datos.rol, activo=datos.activo, actor=a.nombre)
    except ErrorAdmin as e:
        raise _falla_admin(e) from None
    await _store(svc).auditar(a.nombre, "usuario_modificar", r["email"],
                              despues={"rol": r["rol"], "activo": r["activo"]}, ip=_ip(request))
    return r


@router.post("/yo/clave")
async def cambiar_clave_propia(datos: _ClavePropia, request: Request, svc: Servicios = Depends(servicios)) -> dict:
    """Cualquier rol, solo con sesión (el token estático no es una persona). Pide la contraseña actual y deja
    abierta únicamente la sesión desde la que se cambia."""
    a = await actor(request, svc)
    token = request.cookies.get(_nombre_cookie(svc))
    if a.nombre == "token" or not token:
        raise ErrorApi(403, "permiso_insuficiente")
    store = _store(svc)
    try:
        await store.cambiar_clave_propia(a.nombre, datos.actual, datos.nueva, token)
    except ErrorAdmin as e:
        if e.codigo == "clave_actual_incorrecta":
            await store.auditar(a.nombre, "clave_propia_fallida", a.nombre, ip=_ip(request))
        raise _falla_admin(e) from None
    await store.auditar(a.nombre, "clave_propia", a.nombre, ip=_ip(request))
    return {"ok": True}


@router.post("/usuarios/{usuario_id}/clave")
async def cambiar_clave(usuario_id: uuid.UUID, datos: _Clave, request: Request,
                        svc: Servicios = _USUARIOS) -> dict:
    a = request.state.actor
    store = _store(svc)
    email = next((u["email"] for u in await store.listar_usuarios() if u["id"] == str(usuario_id)), None)
    if email is None:
        raise ErrorApi(404, "usuario_inexistente")
    try:
        await store.cambiar_clave(email, datos.clave)  # revoca sus sesiones
    except ErrorAdmin as e:
        raise _falla_admin(e) from None
    await store.auditar(a.nombre, "usuario_clave", email, ip=_ip(request))
    return {"ok": True}


@router.get("/auditoria")
async def auditoria(limite: int = Query(50, ge=1, le=200), antes_id: int | None = Query(None, ge=1),
                    actor: str | None = Query(None, max_length=320), accion: str | None = Query(None, max_length=64),
                    svc: Servicios = _AUDITORIA) -> dict:
    """Bitácora del panel, más reciente primero. `antes_id` es el cursor (`siguiente` de la página previa).
    Solo `admin` y solo con sesión; `antes`/`despues` nunca llevan secretos (se guardan ya filtrados)."""
    return await _store(svc).listar_auditoria(limite=limite, antes_id=antes_id, actor=actor, accion=accion)


def _cambios(antes, ahora) -> dict:
    """Diferencias entre dos manifiestos: tools agregadas, quitadas y con definición distinta (huella)."""
    a, b = antes.tools, ahora.tools
    return {"agregadas": sorted(b.keys() - a.keys()), "quitadas": sorted(a.keys() - b.keys()),
            "modificadas": sorted(n for n in a.keys() & b.keys() if a[n].huella != b[n].huella),
            "version": {"antes": antes.version_sistema, "ahora": ahora.version_sistema}}


def _defecto(efecto: str) -> bool:
    return efecto == "lectura"  # lectura encendida salvo excepción; escritura apagada salvo excepción


@router.get("/sistemas/{sistema_id}/tools")
async def tools(sistema_id: str, request: Request, refrescar: bool = False,
                svc: Servicios = _LEER) -> dict:
    if refrescar:
        _solo_admin_o_token(await actor(request, svc))
    """Tools del manifiesto en vivo y su estado. Los nombres y descripciones los escribe un tercero: el panel
    los muestra como texto, nunca como HTML."""
    if svc.sesiones is None:
        raise ErrorApi(503, "sin_base_de_datos")
    try:
        vista = await escritura.leer(svc.sesiones, sistema_id)
    except ErrorEscritura as e:
        raise _fallo(e) from None
    excepciones: dict[str, bool] = vista["tool_estado"]
    aprobadas = await escritura.aprobaciones(svc.sesiones, sistema_id)
    activo = svc.registro.obtener(sistema_id)
    limite = (vista["config"].get("limites") or {}).get("destructivas_por_usuario_hora", 5)
    salida: dict = {"manifiesto_ok": False, "error": None, "tools": [], "huerfanas": [], "rechazadas": [],
                    "relectura": None,
                    "destructivas_hora": {**await escritura.destructivas_hora(svc.sesiones, sistema_id),
                                          "limite": limite}}
    conocidas: set[str] = set()
    if activo is None:
        salida["error"] = svc.registro.errores.get(sistema_id) or "sistema_deshabilitado"
    else:
        activo = activo.model_copy(update={"tool_estado": excepciones, "destructivas_aprobadas": aprobadas})
        try:
            if refrescar:
                m, anterior, conservado = await svc.manifiestos.releer(sistema_id)
                salida["relectura"] = {"conservado": conservado, "primera": anterior is None,
                                       **(_cambios(anterior, m) if anterior is not None else {})}
            else:
                m = await svc.manifiestos.obtener(sistema_id)
            salida["manifiesto_ok"] = True
            salida["rechazadas"] = [{"nombre": n, "motivo": mo} for n, mo in m.rechazadas]
            for t in m.tools.values():
                conocidas.add(t.nombre)
                salida["tools"].append({
                    "nombre": t.nombre, "descripcion": t.descripcion, "efecto": t.efecto,
                    "accionable": t.efecto == "lectura" or t.accionable, "destructiva": t.destructiva,
                    "habilitada": tool_permitida(activo, t), "excepcion": excepciones.get(t.nombre),
                    # vigente: coincide con la definición actual; obsoleta: el sistema la cambió y requiere reaprobación
                    "aprobacion": None if t.nombre not in aprobadas
                    else ("vigente" if aprobadas[t.nombre] == t.huella else "obsoleta")})
        except ManifiestoInvalido as e:
            salida["error"] = str(e)
    if salida["manifiesto_ok"]:  # sin manifiesto todas parecerían huérfanas
        salida["huerfanas"] = [{"nombre": n, "habilitada": v} for n, v in excepciones.items() if n not in conocidas]
    return salida


@router.put("/sistemas/{sistema_id}/tools/{tool}")
async def fijar_tool(sistema_id: str, tool: str, datos: _EstadoTool, request: Request,
                     svc: Servicios = _ESCRIBIR) -> dict:
    a = request.state.actor
    assert svc.sesiones is not None
    defecto = False  # tool desconocida (aún no está en el manifiesto): se trata como escritura
    t = None
    if svc.registro.obtener(sistema_id) is not None:
        try:
            t = (await svc.manifiestos.obtener(sistema_id)).tools.get(tool)
        except ManifiestoInvalido:
            t = None
        if t is not None:
            if datos.habilitada and t.efecto == "escritura" and not t.accionable:
                raise ErrorApi(409, "tool_no_accionable")
            defecto = _defecto(t.efecto)
    destructiva = t.destructiva if t is not None else bool(NOMBRE_DESTRUCTIVO_RE.search(tool))
    huella = None
    if datos.habilitada and destructiva:
        # Encender una destructiva es una decisión explícita de un admin sobre la definición que ve ahora.
        if t is None:
            raise ErrorApi(409, "manifiesto_requerido")
        if a.rol != "admin":
            raise ErrorApi(403, "permiso_insuficiente")
        if datos.confirmo_nombre != tool:
            raise ErrorApi(422, "confirmacion_nombre")
        huella = t.huella
    try:
        estado = await escritura.fijar_tool(svc.sesiones, sistema_id, tool, datos.habilitada, defecto,
                                            huella=huella, por=a.nombre, ip=_ip(request))
    except ErrorEscritura as e:
        raise _fallo(e) from None
    return await _tras_escribir(svc, {"tool_estado": estado})


SERIES_MAX_DIAS = 731


def _rango(desde: date | None, hasta: date | None, max_dias: int) -> tuple[date, date]:
    """Fechas UTC, `hasta` inclusivo. Por defecto, los últimos 30 días (hoy incluido)."""
    hoy = datetime.now(UTC).date()
    h = hasta or hoy
    d = desde or h - timedelta(days=29)
    if d > h:
        raise ErrorApi(422, "rango_invalido")
    if (h - d).days + 1 > max_dias:
        raise ErrorApi(422, "rango_excedido", datos={"max_dias": max_dias})
    return d, h


def _ids_registro(svc: Servicios, sistema_id: str | None) -> list[str]:
    return [sistema_id] if sistema_id else [s.id for s in svc.registro.todos()]


async def _leer(coro):
    try:
        return await coro
    except DBAPIError as e:
        if "statement timeout" in str(e.orig).lower():
            raise ErrorApi(504, "consulta_lenta") from None
        raise


def _sobre(d: date, h: date, cuerpo: dict) -> dict:
    return {"desde": d.isoformat(), "hasta": h.isoformat(), "zona": "UTC",
            "generado": datetime.now(UTC).isoformat(), **cuerpo}


@router.get("/metricas/series")
async def metricas_series(
    sistema_id: str | None = Query(None, max_length=64), desde: date | None = None, hasta: date | None = None,
    tipo: str | None = Query(None, pattern="^(llm|tts|stt|tool)$"),
    resultado: str | None = Query(None, pattern="^(ok|error|limite)$"),
    agrupar: str = Query("detalle", pattern="^(detalle|tipo)$"), svc: Servicios = _METRICAS,
) -> dict:
    """Serie diaria (UTC) de uso: turnos de chat (`llm`), voz (`tts`/`stt`) y tools (`tool`, con el nombre en
    `modelo`). Hasta 731 días. Sale de `uso_diario` y, al vuelo, de los días aún sin resumir (`fuente: crudos`).

    `agrupar=detalle` devuelve las filas tal como se guardan (día, sistema, tipo, modelo, resultado, motivo,
    canal); `agrupar=tipo` suma por (día, sistema, tipo, resultado). `usuarios`, `p50_ms` y `p95_ms` no se
    pueden sumar: al agrupar vienen `null` salvo que el grupo sea una sola fila. Costo: `costo_valle_usd` y
    `costo_pico_usd` son las cotas inferior y superior; `null` = sin tarifa (nunca 0) y `n_sin_tarifa` cuenta los
    eventos que no entran en la suma. `cobertura` dice hasta dónde hay resumen y desde cuándo hay crudos."""
    d, h = _rango(desde, hasta, SERIES_MAX_DIAS)
    r = await _leer(MetricasLectura(svc.sesiones).series(
        _ids_registro(svc, sistema_id), d, h, filtrar=sistema_id is not None, tipo=tipo, resultado=resultado,
        agrupar=agrupar))
    return _sobre(d, h, r)


@router.get("/sistemas/{sistema_id}/uso")
async def uso_sistema(sistema_id: str, svc: Servicios = _METRICAS) -> dict:
    """Uso del mes en curso (UTC) para mostrar junto a los límites del sistema: tokens contra la cuota, imágenes
    adjuntas (total, máximo en un turno, mayor tamaño) y rechazos por motivo. Las imágenes se acumulan desde que
    se desplegó el registro: antes no hay dato (0, no «sin uso»)."""
    s = svc.registro.obtener(sistema_id)
    if s is None:
        raise ErrorApi(404, "sistema_no_encontrado")
    hoy = datetime.now(UTC).date()
    lec = MetricasLectura(svc.sesiones)
    serie = await _leer(lec.series([sistema_id], hoy.replace(day=1), hoy, filtrar=True))
    cont = await _leer(lec.contadores([], [sistema_id]))
    llm = [f for f in serie["filas"] if f["tipo"] == "llm"]
    usados = cont["mes"].get(sistema_id, 0)
    return {
        "desde": hoy.replace(day=1).isoformat(),
        "tokens_mes": {"usados": usados, "limite": s.limites.tokens_por_mes},
        "imagenes": sum(f["imagenes"] or 0 for f in llm),
        "imagenes_max_turno": max((f["imagenes_max_turno"] or 0 for f in llm), default=0),
        "imagen_max_kb": max((f["imagen_max_kb"] for f in llm if f["imagen_max_kb"] is not None), default=None),
        "rechazos": {m: sum(f["n"] for f in llm if f["resultado"] == "limite" and f["motivo"] == m)
                     for m in ("demasiadas_imagenes", "imagen_demasiado_grande")},
        "excel": sum(f["n"] for f in serie["filas"] if f["tipo"] == "tool" and f["modelo"] == "generar_excel"
                     and f["resultado"] == "ok"),
    }


@router.get("/metricas/usuarios")
async def metricas_usuarios(
    sistema_id: str | None = Query(None, max_length=64), desde: date | None = None, hasta: date | None = None,
    orden: str = Query("turnos", pattern="^(" + "|".join(ORDENES) + ")$"),
    limite: int = Query(20, ge=1, le=100), svc: Servicios = _METRICAS,
) -> dict:
    """Top de usuarios finales (con su `usuario_ref`) sobre los eventos crudos: máximo 90 días. Cada fila trae
    `cuota_dia` (`usados`, `limite`, `restante`): mensajes de hoy (UTC; se reinicia en `reinicia_dia`, no a
    medianoche local) contra el límite actual del sistema; los rechazos también cuentan. `cuota_mes` es la cuota
    de tokens del sistema, la única que puede detener a todos."""
    d, h = _rango(desde, hasta, RANGO_CRUDOS_MAX_DIAS)
    lec = MetricasLectura(svc.sesiones)
    r = await _leer(lec.usuarios([sistema_id] if sistema_id else None, d, h, orden, limite))
    registro = {s.id: s for s in svc.registro.todos()}
    ids = sorted({f["sistema_id"] for f in r["filas"]} | ({sistema_id} if sistema_id else set(registro)))
    cont = await _leer(lec.contadores([(f["sistema_id"], f["usuario_ref"]) for f in r["filas"]],
                                      [i for i in ids if i in registro]))
    for f in r["filas"]:
        s = registro.get(f["sistema_id"])
        if s is None:
            f["cuota_dia"] = None
            continue
        usados = cont["dia"].get((f["sistema_id"], f["usuario_ref"]), 0)
        lim = s.limites.mensajes_por_usuario_dia
        f["cuota_dia"] = {"usados": usados, "limite": lim, "restante": max(0, lim - usados)}
    cuota_mes = []
    for i in ids:
        if i in registro:
            usados = cont["mes"].get(i, 0)
            lim = registro[i].limites.tokens_por_mes
            cuota_mes.append({"sistema_id": i, "usados": usados, "limite": lim, "restante": max(0, lim - usados)})
    return _sobre(d, h, {**r, "cuota_mes": cuota_mes, "reinicia_dia": cont["reinicia_dia"],
                         "reinicia_mes": cont["reinicia_mes"]})


@router.get("/metricas/sistemas")
async def metricas_sistemas(svc: Servicios = _METRICAS) -> dict:
    """Solo id y nombre, para el selector de Métricas: el operador no ve la configuración de los sistemas."""
    if svc.sesiones is None:
        return {"sistemas": [{"id": s.id, "nombre": s.nombre} for s in svc.registro.todos()]}
    return {"sistemas": [{"id": f["id"], "nombre": f["nombre"]} for f in await escritura.listar(svc.sesiones)]}


@router.get("/metricas/tools")
async def metricas_tools(
    sistema_id: str | None = Query(None, max_length=64), desde: date | None = None, hasta: date | None = None,
    svc: Servicios = _METRICAS,
) -> dict:
    """Por tool: llamadas, errores y p50/p95 exactos sobre `llamadas_tool` (máximo 90 días; los datos llegan
    solo hasta `retencion_dias` del sistema: ver `cobertura.tools_desde`). La duración incluye la espera del
    semáforo del conector, así que un p95 alto puede ser cola y no lentitud del sistema externo. Para más
    de 90 días, `/metricas/series?tipo=tool` (por día, sin percentiles del rango)."""
    d, h = _rango(desde, hasta, RANGO_CRUDOS_MAX_DIAS)
    r = await _leer(MetricasLectura(svc.sesiones).tools([sistema_id] if sistema_id else None, d, h))
    return _sobre(d, h, r)


@router.get("/uso")
async def uso(
    mes: str | None = Query(default=None, description="YYYY-MM (por defecto, el mes en curso, UTC)"),
    svc: Servicios = Depends(admin),
) -> dict:
    """Consumo y costo por sistema y modelo en un mes. El costo sale de `config/precios.yaml`:
    `costo_usd` trae la cota inferior (`valle`) y la superior (`pico`) porque la tarifa depende del
    horario del proveedor; un modelo sin tarifa se informa con `costo_usd: null`. La voz del servidor (TTS)
    va aparte en `voz` (caracteres y costo por motor) y su costo se suma al total del sistema."""
    if mes is not None and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", mes):
        raise ErrorApi(422, "mes_invalido")
    if svc.sesiones is None:
        raise ErrorApi(503, "sin_base_de_datos")
    ahora = datetime.now(UTC)
    anio, num = (int(x) for x in mes.split("-")) if mes else (ahora.year, ahora.month)
    filas = await consumo_del_mes(svc.sesiones, datetime(anio, num, 1, tzinfo=UTC))
    tarifas = precios.cargar(svc.settings.precios_path)
    nombres = {s.id: s.nombre for s in svc.registro.todos()}
    sistemas: dict[str, dict] = {}

    def entrada(sistema_id: str) -> dict:
        return sistemas.setdefault(sistema_id, {"id": sistema_id, "nombre": nombres.get(sistema_id),
                                                "modelos": [], "voz": [],
                                                "costo_usd": {h: 0.0 for h in precios.HORARIOS},
                                                "sin_tarifa": []})

    for f in filas:
        tarifa = tarifas.get(f.modelo)
        costo = {h: precios.costo(f.tokens_in, f.tokens_in_cache, f.tokens_out, tarifa, h)
                 for h in precios.HORARIOS} if tarifa else None
        s = entrada(f.sistema_id)
        s["modelos"].append({"modelo": f.modelo, "llamadas": f.llamadas, "tokens_in": f.tokens_in,
                             "tokens_in_cache": f.tokens_in_cache, "tokens_out": f.tokens_out,
                             "costo_usd": costo})
        if costo:
            for h in precios.HORARIOS:
                s["costo_usd"][h] = round(s["costo_usd"][h] + costo[h], 6)
        else:
            s["sin_tarifa"].append(f.modelo)  # el total del sistema no los incluye
    for v in await consumo_voz_del_mes(svc.sesiones, datetime(anio, num, 1, tzinfo=UTC)):
        clave = precios.clave_tts(v.proveedor, v.modelo)
        costo_voz = precios.costo_tts(v.caracteres, tarifas.get(clave))
        s = entrada(v.sistema_id)
        s["voz"].append({"proveedor": v.proveedor, "modelo": v.modelo, "llamadas": v.llamadas,
                         "caracteres": v.caracteres, "costo_usd": costo_voz})
        if costo_voz is not None:
            for h in precios.HORARIOS:   # la voz no tiene valle/pico: suma lo mismo a las dos cotas
                s["costo_usd"][h] = round(s["costo_usd"][h] + costo_voz, 6)
        else:
            s["sin_tarifa"].append(clave)
    return {"mes": f"{anio:04d}-{num:02d}", "sistemas": list(sistemas.values())}



@router.post("/sistemas/{sistema_id}/canal/probar")
async def probar_canal(sistema_id: str, request: Request, svc: Servicios = _ESCRIBIR) -> dict:
    if svc.registro.obtener(sistema_id) is None:
        raise ErrorApi(404, "sistema_inexistente")
    sesion = svc.registro.clave_sesion(sistema_id)  # OpenWA: se prueba la sesión, aunque esté deshabilitada
    canal = canal_de_sesion(svc, sesion) if sesion else canal_de(svc, sistema_id, habilitado=False)
    if canal is None:
        raise ErrorApi(409, "canal_sin_configurar")
    try:
        r = {"ok": True, **await canal.probar()}
    except ErrorCanal as e:
        r = {"ok": False, "error": str(e)}
    await _store(svc).auditar(request.state.actor.nombre, "canal_probar", sistema_id, despues={"ok": r["ok"]},
                              ip=_ip(request))
    return r


def _vinculos(svc: Servicios):
    if svc.canal_vinculos is None or svc.canal_mensajes is None:
        raise ErrorApi(503, "sin_base_de_datos")
    return svc.canal_vinculos, svc.canal_mensajes


def _enmascarar(contacto: str) -> str:
    return "•••" + contacto[-4:]


@router.get("/sistemas/{sistema_id}/canal/vinculos")
async def vinculos_canal(sistema_id: str, svc: Servicios = _LEER) -> dict:
    """Números vinculados (solo los últimos 4 dígitos) y el `ref` para revocar."""
    if svc.registro.obtener(sistema_id) is None:
        raise ErrorApi(404, "sistema_inexistente")
    return {"vinculos": [{"ref": v.contacto, "numero": _enmascarar(v.contacto), "activo": v.activo,
                          "creado_en": v.creado_en.isoformat(), "ultimo_uso": v.ultimo_uso.isoformat()}
                         for v in await _vinculos(svc)[0].listar(sistema_id)]}


class _ReferenciaVinculo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str = Field(min_length=1, max_length=32)


@router.post("/sistemas/{sistema_id}/canal/vinculos/revocar")
async def revocar_vinculo(sistema_id: str, datos: _ReferenciaVinculo, request: Request, svc: Servicios = _ESCRIBIR) -> dict:
    """Corta el acceso desde el asistente. El vínculo autoritativo vive en el sistema: allí también hay que revocarlo."""
    if svc.registro.obtener(sistema_id) is None:
        raise ErrorApi(404, "sistema_inexistente")
    await _vinculos(svc)[0].desactivar(sistema_id, datos.ref)
    await _store(svc).auditar(request.state.actor.nombre, "canal_revocar", sistema_id,
                              despues={"numero": _enmascarar(datos.ref)}, ip=_ip(request))
    return {"ok": True}


@router.post("/sistemas/{sistema_id}/canal/vinculos/reactivar")
async def reactivar_vinculo(sistema_id: str, datos: _ReferenciaVinculo, request: Request,
                           svc: Servicios = _ESCRIBIR) -> dict:
    """Restablece el acceso local; el sistema anfitrión sigue autorizando cada mensaje."""
    if svc.registro.obtener(sistema_id) is None:
        raise ErrorApi(404, "sistema_inexistente")
    if not await _vinculos(svc)[0].reactivar(sistema_id, datos.ref):
        raise ErrorApi(404, "vinculo_inexistente")
    await _store(svc).auditar(request.state.actor.nombre, "canal_reactivar", sistema_id,
                              despues={"numero": _enmascarar(datos.ref)}, ip=_ip(request))
    return {"ok": True}


@router.get("/sistemas/{sistema_id}/canal/errores")
async def errores_canal(sistema_id: str, svc: Servicios = _LEER) -> dict:
    """Envíos que el proveedor reportó como fallidos en las últimas 24 h (los registros se purgan a los pocos días)."""
    if svc.registro.obtener(sistema_id) is None:
        raise ErrorApi(404, "sistema_inexistente")
    filas = await _vinculos(svc)[1].fallidos(sistema_id, datetime.now(UTC) - timedelta(hours=24))
    return {"errores": [{"numero": _enmascarar(f.contacto), "tipo": f.tipo, "codigo": f.error,
                         "motivo": MOTIVOS_FALLO.get(int(f.error)) if f.error and f.error.isdigit() else None,
                         "cuando": f.creado_en.isoformat()} for f in filas]}


# --- Registro de mensajería (panel → Mensajería) ---
# Sin contenido (opción A+D): metadatos, desenlace, motivo y descriptores generados por el servidor. Una sesión de
# mensajería se ve entera (todos sus sistemas + lo que no se pudo enrutar) o por sistema (solo sus filas).

_ID_RE = r"^[A-Za-z0-9_.-]{1,64}$"


def _registro_canal(svc: Servicios):
    if svc.canal_eventos is None or svc.avisos is None:
        raise ErrorApi(503, "sin_base_de_datos")
    return svc.canal_eventos


def _sesiones_canal(svc: Servicios) -> dict[str, dict]:
    """Las sesiones de mensajería con TODOS sus sistemas (el historial de uno deshabilitado no desaparece) y, para
    Meta, cada sistema como su propia «sesión»."""
    reg = svc.registro
    salida: dict[str, dict] = {}
    for ses in reg.sesiones():
        miembros = [reg.ficha(i) for i in reg.miembros_todos(ses.id)]
        salida[ses.id] = {"id": ses.id, "nombre": ses.nombre, "habilitado": ses.habilitada, "proveedor": "openwa",
                          "ruta_heredada": ses.ruta_heredada, "compartida": len(miembros) >= 2,
                          "miembros": [{"id": m["id"], "nombre": m["nombre"], "habilitado": m["habilitado"]}
                                       for m in miembros]}
    for s in reg.todos():
        if s.canal_mensajeria is not None and s.canal_mensajeria.proveedor == "meta":
            salida[s.id] = {"id": s.id, "nombre": s.nombre, "habilitado": True, "proveedor": "meta",
                            "ruta_heredada": None, "compartida": False, "miembros": [{"id": s.id, "nombre": s.nombre, "habilitado": True}]}
    return dict(sorted(salida.items()))


def _alcance(svc: Servicios, sesion: str | None, sistema: str | None) -> tuple[str, str | None, list[str]]:
    """(sesión, sistema o None, sistemas cuyos avisos entran). Con solo `sistema`, la sesión es la suya. Una sesión
    pedida por su ruta heredada (un marcador viejo `#/mensajeria/fiscalst`) es la sesión de esa ruta."""
    if not sesion and not sistema:
        raise ErrorApi(422, "falta_sesion_o_sistema")
    if sesion:
        sesion = svc.registro.sesion_por_ruta(sesion) or sesion
    ses = sesion or svc.registro.clave_sesion(sistema) or sistema
    if sistema:
        return ses, sistema, [sistema]
    info = _sesiones_canal(svc).get(ses)
    return ses, None, sorted({m["id"] for m in info["miembros"]} if info else {ses})


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


@router.get("/canal/sesiones")
async def sesiones_canal(svc: Servicios = _CANAL_RESUMEN) -> dict:
    """Sesiones de mensajería y sus sistemas (id y nombre, sin configuración), para el selector."""
    return {"sesiones": list(_sesiones_canal(svc).values())}


@router.get("/canal/resumen")
async def resumen_canal(sesion: str | None = Query(None, pattern=_ID_RE), sistema: str | None = Query(None, pattern=_ID_RE),
                        svc: Servicios = _CANAL_RESUMEN) -> dict:
    """Indicadores rápidos (24 h): salidas fallidas o inciertas, entradas con error o descartadas, entradas que
    quedaron a mitad, avisos pendientes y el más viejo, última entrada de la sesión y firmas inválidas."""
    registro = _registro_canal(svc)
    ses, sis, sistemas = _alcance(svc, sesion, sistema)
    ev = await registro.resumen(sesion=ses, sistema=sis)
    av = await svc.avisos.resumen_panel(sistemas)
    return {"sesion": ses, "sistema": sis,
            "salidas_fallidas": ev["salidas_fallidas"], "salidas_inciertas": ev["salidas_inciertas"],
            "avisos_rechazados": ev["avisos_rechazados"], "entradas": ev["entradas"],
            "entradas_error": ev["entradas_error"], "entradas_descartadas": ev["entradas_descartadas"],
            "atascadas": ev["atascadas"], "avisos_fallidos": av["fallidos"], "avisos_inciertos": av["inciertos"],
            "avisos_pendientes": av["pendientes"], "pendiente_mas_viejo": _iso(av["pendiente_mas_viejo"]),
            "ultima_entrada": _iso(ev["ultima_entrada"]), "ultima_salida": _iso(ev["ultima_salida"]),
            "silencio": ev["silencio"], "firmas_invalidas": ev["firmas_invalidas"]}


def _nombre(svc: Servicios, sistema_id: str | None) -> str | None:
    s = svc.registro.obtener(sistema_id) if sistema_id else None
    return s.nombre if s else None


@router.get("/canal/registro")
async def registro_canal(
        sesion: str | None = Query(None, pattern=_ID_RE), sistema: str | None = Query(None, pattern=_ID_RE),
        numero: str | None = Query(None, pattern=r"^[0-9]{4}$|^[0-9]{8,15}$"),
        direccion: str | None = Query(None, pattern=r"^(entrada|salida)$"),
        tipo: str | None = Query(None, pattern=r"^[a-z_]{1,24}$"), resultado: str | None = Query(None, pattern=r"^[a-z_]{1,16}$"),
        desde: datetime | None = None, hasta: datetime | None = None,
        antes_id: int | None = Query(None, ge=1), limite: int = Query(50, ge=1, le=200),
        svc: Servicios = _CANAL) -> dict:
    """Mensajes entrantes y salientes, más nuevo primero (cursor `antes_id`). El número se busca por sus últimos 4
    dígitos o completo (se compara su HMAC: no se guarda)."""
    registro = _registro_canal(svc)
    ses, sis, _ = _alcance(svc, sesion, sistema)
    r = await registro.listar(sesion=ses, sistema=sis, numero=numero, direccion=direccion, tipo=tipo,
                              resultado=resultado, desde=desde, hasta=hasta, antes_id=antes_id, limite=limite)
    return {"siguiente": r["siguiente"], "eventos": [{
        "id": e.id, "cuando": e.creado_en.isoformat(), "actualizado": _iso(e.actualizado_en), "sesion": e.sesion_id,
        "sistema": e.sistema_id, "sistema_nombre": _nombre(svc, e.sistema_id),
        "numero": "•••" + e.contacto_ult4 if e.contacto_ult4 else None, "direccion": e.direccion, "tipo": e.tipo,
        "medio": e.medio, "resultado": e.resultado, "motivo": e.motivo, "codigo": e.codigo,
        "mensaje_id": e.mensaje_id, "respuesta_a": e.respuesta_a, "aviso_id": e.aviso_id,
        "request_id": e.request_id, "reenvios": e.reenvios, "detalle": e.detalle} for e in r["eventos"]]}


def _espera(a, ahora: datetime) -> dict | None:
    """Por qué no salió todavía un pendiente: hasta cuándo y el motivo (tope, conversando, reintento) o «en cola»."""
    if a.estado != "pendiente":
        return None
    if a.proximo_intento > ahora:
        return {"estado": "en_espera", "hasta": a.proximo_intento.isoformat(), "motivo": a.motivo_espera}
    return {"estado": "en_cola", "hasta": None, "motivo": None}  # espaciado o detrás de otro aviso del sistema


@router.get("/canal/avisos")
async def avisos_canal(sesion: str | None = Query(None, pattern=_ID_RE), sistema: str | None = Query(None, pattern=_ID_RE),
                       estado: str | None = Query(None, pattern=r"^(pendiente|enviando|enviado|fallido|incierto)$"),
                       numero: str | None = Query(None, pattern=r"^[0-9]{4}$"),
                       antes_id: int | None = Query(None, ge=1), limite: int = Query(50, ge=1, le=200),
                       svc: Servicios = _CANAL) -> dict:
    """Cola e historial de avisos (sin el texto, que además se borra al terminar el envío)."""
    _registro_canal(svc)
    _, _, sistemas = _alcance(svc, sesion, sistema)
    r = await svc.avisos.listar_panel(sistemas, estado=estado, ult4=numero, antes_id=antes_id, limite=limite)
    ahora = datetime.now(UTC)
    return {"siguiente": r["siguiente"], "avisos": [{
        "id": a.id, "sistema": a.sistema_id, "sistema_nombre": _nombre(svc, a.sistema_id), "id_evento": a.id_evento,
        "tipo": a.tipo, "ref": a.ref, "numero": _enmascarar(a.wa_id), "estado": a.estado, "intentos": a.intentos,
        "error": a.error, "espera": _espera(a, ahora), "creado_en": a.creado_en.isoformat(),
        "actualizado_en": a.actualizado_en.isoformat(), "enviado_en": _iso(a.enviado_en),
        "caduca_en": a.caduca_en.isoformat()} for a in r["avisos"]]}
