"""Qué hace el asistente con un mensaje entrante de un canal de mensajería: vincular el número o correr un turno.

La identidad la decide el sistema anfitrión (`contrato/CANAL_WHATSAPP.md`): el asistente le pide un token por mensaje
con el token de canal y valida ese JWT como cualquier otro. Sin vínculo, o ante cualquier rechazo del sistema, el
número recibe silencio. Única excepción: un vínculo que estaba activo y el sistema deja de reconocer (404) recibe
un solo aviso para volver a vincular."""

import asyncio
import contextlib
import hashlib
import hmac
import logging
import random
import re
import uuid
import weakref
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from asistente.api.canal_traza import Motivo, Traza, actual, registrar_salida, trazar
from asistente.api.chat import armar_turno
from asistente.api.confirmaciones import cancelar_pendiente, ejecutar_confirmada
from asistente.api.deps import Sesion
from asistente.core import adjuntos as adj
from asistente.core import events, medios
from asistente.core import memoria as memorias
from asistente.core import zona as zona_h
from asistente.core.agent import reservar_cuota, run_turn
from asistente.core.canales.base import Canal, Entrante, ErrorCanal
from asistente.core.formato_whatsapp import a_whatsapp
from asistente.core.llm.base import ToolDef, Uso
from asistente.core.ports import LimiteExcedido
from asistente.servicios import LLMNoConfigurado, Servicios
from asistente.sistemas.auth import SCOPE_ESCRITURA, SCOPE_LECTURA, TokenInvalido, Usuario

log = logging.getLogger(__name__)

ACUSES = ("Recibí tu solicitud, la estoy procesando.", "Ya lo miro.", "Dame un momento, lo reviso.",
          "Enseguida te respondo.", "Un segundo, lo estoy viendo.", "Entendido, lo busco.")
PAUSA_SALUDO = timedelta(hours=4)  # sin hablar más que esto, el acuse empieza con un saludo
PAUSA_ACUSE = timedelta(minutes=15)  # conversación activa: sin acuse, solo una espera extra
SOLO_TEXTO = "Por ahora solo puedo leer mensajes de texto, fotos y PDF."
SIN_IMAGENES = "Por ahora no puedo leer imágenes ni PDF. Escribime lo que necesites."
MEDIO_FALLO = "No pude leer ese archivo. Probá con una foto JPEG o PNG, o un PDF sin clave."
FALLO = "No pude responder ahora. Probá de nuevo en un momento."
MAX_RESPUESTA = 4096  # tope de un mensaje de texto de WhatsApp
_VINCULAR = re.compile(r"^\s*vincular\s+([A-Za-z0-9-]{4,40})\s*$", re.IGNORECASE)
_BOTON = re.compile(r"^(ok|no):([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):([0-9a-f]{16})$")
_OPCION = re.compile(r"^\s*([12])\s*$")  # 1 = confirmar, 2 = cancelar (canales sin botones)
_CAMBIAR = re.compile(r"^\s*cambiar(?:\s+([A-Za-z]{2,8}))?\s*$", re.IGNORECASE)  # sesión con 2+ vínculos
SIN_ACCESO = ("Tu vínculo con {} ya no está activo. Para seguir usándolo, generá un código nuevo desde el sistema "
              "y envialo acá como te lo indica la pantalla.")
VENCIDA = "Esa propuesta ya no está vigente. Pedímela de nuevo si todavía la querés."
NO_CONFIRMADA = "No pude confirmar la acción. No se guardó nada."
_NS = uuid.UUID("6f1f5f0e-7d52-4d0e-9c4f-2a1f0a7c9b11")
# shortcut: locks en memoria de un solo proceso; con varias réplicas dos turnos del mismo número podrían cruzarse.
_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()


class _SistemaRechaza(Exception):
    """El sistema no emite token para este número (sin vínculo, caducado, revocado) o no se pudo hablar con él."""

    def __init__(self, definitivo: bool, codigo: str) -> None:
        self.definitivo, self.codigo = definitivo, codigo  # codigo: "404", "403", "timeout", "conexion", …


async def _pedir(svc: Servicios, sistema_id: str, ruta: str, cuerpo: dict) -> dict:
    s = svc.registro.obtener(sistema_id)
    token = svc.registro.secreto(sistema_id, "token_canal")
    if s is None or not token or svc.http is None:
        if s is not None and not token:
            log.warning("canal %s: falta el secreto token_canal", sistema_id)
        raise _SistemaRechaza(False, "sin_token_canal" if s is not None and not token else "sin_sistema")
    try:
        r = await svc.http.post(
            s.base_url.rstrip("/") + ruta, json={"canal": "whatsapp", **cuerpo}, timeout=10.0,
            headers={"Authorization": f"Bearer {token}", "X-Asistente-Contrato": "1"}, follow_redirects=False)
    except httpx.HTTPError as e:
        log.warning("canal %s: no se pudo contactar al sistema (%s)", sistema_id, type(e).__name__)
        raise _SistemaRechaza(False, "timeout" if isinstance(e, httpx.TimeoutException) else "conexion") from e
    if r.status_code == 200:
        try:
            return r.json()
        except ValueError:
            pass
    log.warning("canal %s: %s respondió HTTP %s", sistema_id, ruta, r.status_code)
    raise _SistemaRechaza(r.status_code == 404, str(r.status_code) if r.status_code != 200 else "respuesta_invalida")


def _motivo_token(e: _SistemaRechaza) -> Motivo:
    return {"404": Motivo.TOKEN_404, "403": Motivo.TOKEN_403, "timeout": Motivo.TOKEN_TIMEOUT,
            "sin_token_canal": Motivo.SIN_TOKEN_CANAL, "sin_sistema": Motivo.SIN_SISTEMA}.get(e.codigo, Motivo.TOKEN_ERROR)


def _traza() -> Traza:
    """La traza activa, o una descartable (p. ej. en el worker de avisos no hay entrada que registrar)."""
    return actual() or _SIN_TRAZA


class _Nada(Traza):
    def __init__(self) -> None:  # sin estado: cada anotación se descarta
        pass

    def __setattr__(self, nombre, valor) -> None:
        pass

    def destino(self, *a) -> None: ...
    def descartar(self, *a, **k) -> None: ...
    def error(self, *a, **k) -> None: ...
    def nota(self, *a, **k) -> None: ...
    def dato(self, **k) -> None: ...


_SIN_TRAZA = _Nada()


async def procesar(svc: Servicios, sistema_id: str, canal: Canal, m: Entrante, *, sesion: str | None = None) -> None:
    """Un mensaje para `sistema_id`. Desde el webhook, solo para Meta (un sistema, una ruta). Con `sesion` lo llama
    `enrutar` (sesión de mensajería): la entrada ya se contó con la clave de la sesión y el candado del número ya está
    tomado; el cupo de vincular también es de la sesión, así que alternar prefijos no multiplica los intentos."""
    if svc.canal_vinculos is None:
        return
    async with trazar(svc, sesion or sistema_id, m) as t:
        t.destino(sistema_id)
        await _procesar(svc, sistema_id, canal, m, sesion, t)


async def _procesar(svc: Servicios, sistema_id: str, canal: Canal, m: Entrante, sesion: str | None, t: Traza) -> None:
    if sesion is None and not await _cupo(svc, sistema_id, m.contacto, "entrada", 20, 300, 600, 10000):
        t.descartar(Motivo.CUPO_ENTRADA)
        return
    canal = _Registrando(canal, svc, sistema_id)
    try:
        cod = _VINCULAR.match(m.texto or "") if m.tipo == "texto" else None
        if cod:
            t.tipo = "vincular"
            if not await _cupo(svc, sesion or sistema_id, m.contacto, "vincular", 3, 10, 30, 200):
                t.descartar(Motivo.CUPO_VINCULAR)
                return  # silencio, igual que con un código inválido
            await _vincular(svc, sistema_id, canal, m, cod.group(1))
        elif await svc.canal_vinculos.activo(sistema_id, m.contacto):
            async with contextlib.nullcontext() if sesion else candado(sistema_id, m.contacto):
                if m.tipo == "boton":
                    await _boton(svc, sistema_id, canal, m)
                elif not (not canal.tiene_botones and m.tipo == "texto" and (c := _OPCION.match(m.texto or ""))
                          and await _opcion_texto(svc, sistema_id, canal, m, c[1])):  # con una propuesta pendiente no llega al LLM
                    await _turno(svc, sistema_id, canal, m)
        else:  # sin vínculo y sin código, silencio
            t.descartar(Motivo.SIN_VINCULO)
    except ErrorCanal as e:
        log.warning("canal %s: no se pudo enviar (%s)", sistema_id, e.codigo)
        t.error(Motivo.ERROR_ENVIO, str(e.estado or e.codigo or "") or None)
    except Exception:
        log.exception("canal %s: error procesando %s", sistema_id, m.id)
        t.error(Motivo.ERROR_INESPERADO)


def prefijo_de(sistema) -> str | None:
    """Prefijo de vinculación del sistema en su sesión de mensajería."""
    return getattr(sistema.canal_mensajeria, "prefijo", None) if sistema is not None else None


async def enrutar(svc: Servicios, sesion: str, canal: Canal, m: Entrante) -> None:
    """Entrada de una sesión de mensajería (OpenWA), con uno o varios miembros (`whatsapp/openwa-sesion-entidad-plan.md`).
    Con el id de la sesión se cuentan la entrada y el cupo de vincular, y se toma el candado del número (el mismo que
    los avisos). Decide UN destino por mensaje, entre los miembros habilitados:
    - `VINCULAR <PREFIJO>-…` con el prefijo de un sistema va solo a ese sistema, y solo si es miembro de ESTA sesión;
      sin prefijo, o con uno que no es de ningún sistema, va al único miembro si hay uno solo; si no, silencio y
      ninguna llamada (el código nunca se reparte: revelaría el número a un sistema ajeno y multiplicaría la fuerza
      bruta);
    - lo demás va al sistema activo del número (último elegido); con 2+ vínculos, `CAMBIAR <PREFIJO>` lo cambia y cada
      respuesta lleva el nombre del sistema."""
    if svc.canal_vinculos is None:
        return
    async with trazar(svc, sesion, m) as t:
        await _enrutar(svc, sesion, canal, m, t)


def _destino_vincular(svc: Servicios, miembros: dict, codigo: str) -> str | None:
    prefijo = codigo.split("-", 1)[0].upper() if "-" in codigo else ""
    dueno = svc.registro.sistema_por_prefijo(prefijo) if prefijo else None
    if dueno is not None:  # el prefijo es de un sistema: solo él, y solo si es miembro habilitado de esta sesión
        return dueno if dueno in miembros else None
    return next(iter(miembros)) if len(miembros) == 1 else None


async def _enrutar(svc: Servicios, sesion: str, canal: Canal, m: Entrante, t: Traza) -> None:
    miembros = {s.id: s for s in svc.registro.miembros(sesion)}
    if len(miembros) == 1:  # los descartes quedan con el sistema (registro por sistema), como sin sesión compartida
        t.destino(next(iter(miembros)))
    if not await _cupo(svc, sesion, m.contacto, "entrada", 20, 300, 600, 10000):
        t.descartar(Motivo.CUPO_ENTRADA)
        return
    try:
        async with candado(sesion, m.contacto):
            cod = _VINCULAR.match(m.texto or "") if m.tipo == "texto" else None
            if cod:
                t.tipo = "vincular"
                destino = _destino_vincular(svc, miembros, cod.group(1))
                if destino is not None:
                    await procesar(svc, destino, canal, m, sesion=sesion)
                else:  # el código nunca se guarda, tampoco su prefijo
                    t.descartar(Motivo.PREFIJO_DESCONOCIDO)
                return
            activos = await svc.canal_vinculos.activos_de(m.contacto, list(miembros))
            if not activos:
                t.descartar(Motivo.SIN_VINCULO)
                return  # sin vínculo en ningún sistema de la sesión: silencio
            if len(activos) > 1 and m.tipo == "texto" and (c := _CAMBIAR.match(m.texto or "")):
                t.tipo = "cambiar"
                await _cambiar(svc, sesion, canal, m, [miembros[v.sistema_id] for v in activos], c[1])
                return
            destino = miembros[activos[0].sistema_id]
            salida = ConNombre(canal, destino.nombre) if len(activos) > 1 else canal
            await procesar(svc, destino.id, salida, m, sesion=sesion)
    except ErrorCanal as e:
        log.warning("canal %s: no se pudo enviar (%s)", sesion, e.codigo)
        t.error(Motivo.ERROR_ENVIO, str(e.estado or e.codigo or "") or None)
    except Exception:
        log.exception("canal %s: error enrutando %s", sesion, m.id)
        t.error(Motivo.ERROR_INESPERADO)


async def _cambiar(svc: Servicios, sesion: str, canal: Canal, m: Entrante, sistemas: list, pedido: str | None) -> None:
    """`CAMBIAR [PREFIJO]` con el número vinculado a 2+ sistemas. Solo nombra sistemas de ESTE número."""
    canal = _Registrando(canal, svc, sesion, clase="cambiar", de_sesion=True)
    elegido = next((s for s in sistemas if pedido and prefijo_de(s) == pedido.upper()), None)
    if elegido is not None:
        await svc.canal_vinculos.elegir(elegido.id, m.contacto)
        await canal.enviar_texto(m.contacto, f"Listo, ahora hablás con *{elegido.nombre}*.")
        return
    actual, otros = sistemas[0], sistemas[1:]
    lineas = [f"Ahora hablás con *{actual.nombre}*.", "Para hablar con otro, escribí:",
              *(f"CAMBIAR {prefijo_de(s)} ({s.nombre})" for s in otros)]
    await canal.enviar_texto(m.contacto, "\n".join(lineas)[:MAX_RESPUESTA])


def _como(canal: Canal, clase: str) -> Canal:
    """El canal anotando lo que sale como `clase` en el registro (acuse, respuesta, …)."""
    return canal.como(clase) if isinstance(canal, _Registrando) else canal


class ConNombre:
    """Con el número vinculado a 2+ sistemas de la sesión, cada texto dice de qué sistema es."""

    def __init__(self, canal: Canal, nombre: str) -> None:
        self._canal, self._nombre = canal, nombre

    async def enviar_texto(self, contacto: str, texto: str) -> str:
        return await self._canal.enviar_texto(contacto, f"*[{self._nombre}]*\n{texto}"[:MAX_RESPUESTA])

    def __getattr__(self, nombre: str):
        return getattr(self._canal, nombre)


async def _cupo(svc: Servicios, sistema_id: str, contacto: str, clave: str, por_min: int, por_dia: int,
                global_min: int, global_dia: int) -> bool:
    """Tope local, contado antes de hacer nada más: por número y global del sistema (rotar números no lo evade).
    El contador guarda un hash, no el teléfono. Pasado el tope, silencio."""
    ref = hashlib.sha256(f"{sistema_id}:{contacto}".encode()).hexdigest()[:32]
    try:
        await svc.limites.reservar_web(sistema_id, ref, por_min, por_dia, clave=clave)
        await svc.limites.reservar_web(sistema_id, "*", global_min, global_dia, clave=clave)
    except LimiteExcedido:
        log.warning("canal %s: demasiados mensajes (%s)", sistema_id, clave)
        return False
    return True


class _Registrando:
    """El canal, anotando cada mensaje que sale (sin contenido): en `canal_mensajes` para seguir su estado en el
    proveedor y en el registro operativo con su clase (`como("acuse")`, …), también si el envío falla.
    `de_sesion`: lo envía la sesión, no un sistema (respuesta a CAMBIAR)."""

    def __init__(self, canal: Canal, svc: Servicios, sistema_id: str, *, clase: str | None = None,
                 aviso_id: int | None = None, de_sesion: bool = False) -> None:
        self._canal, self._svc, self._sistema_id = canal, svc, sistema_id
        self._clase, self._aviso_id, self._de_sesion = clase, aviso_id, de_sesion

    def como(self, clase: str) -> "_Registrando":
        return _Registrando(self._canal, self._svc, self._sistema_id, clase=clase, aviso_id=self._aviso_id,
                            de_sesion=self._de_sesion)

    async def _evento(self, contacto: str, tipo: str, resultado: str, mid: str | None = None,
                      codigo: str | None = None, motivo: str | None = None) -> None:
        t = actual()
        if t is None and getattr(self._svc, "canal_eventos", None) is None:
            return
        await registrar_salida(
            self._svc, sesion=t.sesion if t else (self._svc.registro.clave_sesion(self._sistema_id) or self._sistema_id),
            sistema_id=None if self._de_sesion else self._sistema_id, contacto=contacto,
            tipo=self._clase or tipo, resultado=resultado, motivo=motivo, codigo=codigo, mensaje_id=mid,
            aviso_id=self._aviso_id)

    async def _enviar(self, envio, contacto: str, tipo: str) -> str:
        try:
            mid = await envio
        except ErrorCanal as e:
            await self._evento(contacto, tipo, "fallido" if e.no_enviado else "incierto",
                               codigo=str(e.estado or e.codigo or "") or None, motivo=Motivo.ERROR_ENVIO)
            raise
        try:
            await self._svc.canal_mensajes.registrar_salida(self._sistema_id, mid, contacto, tipo)
        except Exception:
            log.exception("canal %s: no se pudo registrar el mensaje saliente", self._sistema_id)
        await self._evento(contacto, tipo, "enviado", mid)
        return mid

    async def enviar_texto(self, contacto: str, texto: str) -> str:
        return await self._enviar(self._canal.enviar_texto(contacto, texto), contacto, "texto")

    async def enviar_botones(self, contacto: str, cuerpo: str, botones: list[tuple[str, str]]) -> str:
        return await self._enviar(self._canal.enviar_botones(contacto, cuerpo, botones), contacto, "botones")

    async def enviar_documento(self, contacto: str, contenido: bytes, nombre: str, mime: str) -> str:
        return await self._enviar(self._canal.enviar_documento(contacto, contenido, nombre, mime), contacto, "documento")

    def __getattr__(self, nombre: str):
        return getattr(self._canal, nombre)


async def _vincular(svc: Servicios, sistema_id: str, canal: Canal, m: Entrante, codigo: str) -> None:
    try:
        r = await _pedir(svc, sistema_id, "/asistente/canal/vincular", {"wa_id": m.contacto, "codigo": codigo})
    except _SistemaRechaza as e:  # código inválido (404) o sistema sin canal: silencio, sin distinguir
        _traza().descartar(Motivo.CODIGO_INVALIDO if e.definitivo else Motivo.SISTEMA_NO_DISPONIBLE, e.codigo)
        return
    await svc.canal_vinculos.guardar(sistema_id, m.contacto)
    await _identificar(svc, sistema_id, m.contacto)  # aprende el usuario del vínculo: sin él no se aceptan avisos
    nombre = r.get("nombre")
    await _como(canal, "vinculado").enviar_texto(m.contacto, f"Listo{', ' + nombre if isinstance(nombre, str) and nombre else ''}: "
                                         "tu número quedó vinculado. Escribime lo que necesites.")


async def _identificar(svc: Servicios, sistema_id: str, contacto: str, extra: dict | None = None,
                       scope: str = SCOPE_LECTURA, *, avisar: Canal | None = None) -> Usuario | None:
    """El usuario del vínculo según el sistema anfitrión (token por mensaje), o None si no hay que seguir.
    Con `avisar`, el 404 que desactiva el vínculo se le cuenta al número (una vez: ya inactivo, silencio)."""
    try:
        t = await _pedir(svc, sistema_id, "/asistente/canal/token", {"wa_id": contacto, **(extra or {})})
        u = await svc.autenticador.validar(t["token"], scope, canal="whatsapp")
    except _SistemaRechaza as e:
        motivo = _motivo_token(e)
        (_traza().descartar if e.definitivo else _traza().error)(motivo, e.codigo)
        if e.definitivo:
            log.warning("canal %s: vínculo …%s desactivado (el sistema respondió 404)", sistema_id, contacto[-4:])
            desactivado = await svc.canal_vinculos.desactivar(sistema_id, contacto)
            sistema = svc.registro.obtener(sistema_id)
            if desactivado and avisar is not None and sistema is not None:
                await _como(avisar, "info").enviar_texto(contacto, SIN_ACCESO.format(sistema.nombre))
        return None
    except (TokenInvalido, KeyError, TypeError) as e:
        log.warning("canal %s: token de canal inválido (%s)", sistema_id, type(e).__name__)
        _traza().error(Motivo.TOKEN_INVALIDO, type(e).__name__)
        return None
    if u.sistema_id != sistema_id:  # el sistema emisor debe ser el de la ruta
        _traza().error(Motivo.SISTEMA_AJENO)
        return None
    await svc.canal_vinculos.identificar(sistema_id, contacto, u.usuario_ref)  # a quién van los avisos
    return u


def _mac(clave: str, decision: str, accion_id: str, contacto: str) -> str:
    return hmac.new(clave.encode(), f"{decision}|{accion_id}|{contacto}".encode(), hashlib.sha256).hexdigest()[:16]


def _boton_id(clave: str, decision: str, accion_id: str, contacto: str) -> str:
    """El id del botón ata la decisión a la acción y al número: solo Meta, con la firma del webhook, lo entrega."""
    return f"{decision}:{accion_id}:{_mac(clave, decision, accion_id, contacto)}"


def _clave(svc: Servicios, sistema_id: str) -> str | None:
    """Con qué se firman las confirmaciones: el secreto de la App (Meta) o el del webhook de la sesión (OpenWA; solo
    habilita `escribe`: el `1`/`2` no lleva firma)."""
    sesion = svc.registro.clave_sesion(sistema_id)
    if sesion is not None:
        return svc.registro.secreto_sesion(sesion, "owa_webhook_secret")
    return svc.registro.secreto(sistema_id, "wa_app_secret")


def conv_id_de(sistema_id: str, usuario_ref: str, contacto: str) -> uuid.UUID:
    """Una conversación por número (y usuario): el id es determinista y guardar_turno la crea la primera vez. Varias personas pueden estar
    vinculadas bajo el mismo `usuario_ref` (una cuenta compartida): con una sola conversación se mezclarían sus historiales y el turno de una
    reemplazaría la acción pendiente de otra. Las conversaciones anteriores (sin contacto en el id) quedan huérfanas: no se migran."""
    return uuid.uuid5(_NS, f"{sistema_id}:{usuario_ref}:{contacto}")


def _conv_id(sistema_id: str, u: Usuario, contacto: str) -> uuid.UUID:
    return conv_id_de(sistema_id, u.usuario_ref, contacto)


def candado(sistema_id: str, contacto: str) -> asyncio.Lock:
    """El lock por número de los turnos: un aviso no se intercala con la respuesta que se está enviando."""
    return _locks.get((sistema_id, contacto)) or _locks.setdefault((sistema_id, contacto), asyncio.Lock())


class _ConectorCanal:
    """Por WhatsApp solo se ofrecen las escrituras que el operador encendió para el canal (nunca una destructiva) y
    las lecturas que no bloqueó."""

    def __init__(self, base, permitidas: frozenset[str], bloqueadas: frozenset[str] = frozenset()) -> None:
        self._base, self._permitidas, self._bloqueadas = base, permitidas, bloqueadas

    async def tools(self) -> list[ToolDef]:
        return [t for t in await self._base.tools()
                if (t.nombre in self._permitidas and not t.destructiva if t.escritura else t.nombre not in self._bloqueadas)]

    def __getattr__(self, nombre: str):
        return getattr(self._base, nombre)


async def _ofrecer(svc: Servicios, sistema_id: str, canal: Canal, u: Usuario, contacto: str, clave: str,
                   tarjetas: list[dict]) -> None:
    """Una propuesta por vez: la primera sale con botones (o con «1 / 2» si el canal no los tiene), las demás se cancelan."""
    elegida = None
    for t in tarjetas:
        if elegida is None and not t.get("destructiva") and not t.get("local"):
            elegida = t
        else:
            await svc.acciones.cancelar(sistema_id, u.usuario_ref, uuid.UUID(t["id"]))
    if elegida is None:
        return
    _traza().dato(propuesta=str(elegida.get("tool") or "")[:64] or None)
    canal = _como(canal, "confirmacion")
    cuerpo = "\n".join(["¿Confirmás esta acción?", str(elegida["resumen"]), *map(str, elegida["lineas"])])
    try:
        if canal.tiene_botones:
            await canal.enviar_botones(contacto, cuerpo, [
                (_boton_id(clave, "ok", elegida["id"], contacto), "Confirmar"),
                (_boton_id(clave, "no", elegida["id"], contacto), "Cancelar")])
        else:
            await canal.enviar_texto(contacto, f"{cuerpo}\n\nPresioná 1 para confirmar.\nPresioná 2 para cancelar.\nVence en pocos minutos.")
    except ErrorCanal:
        await svc.acciones.cancelar(sistema_id, u.usuario_ref, uuid.UUID(elegida["id"]))  # sin botones nadie la confirma
        raise


async def _boton(svc: Servicios, sistema_id: str, canal: Canal, m: Entrante) -> None:
    """Respuesta a la tarjeta de una propuesta. El id del botón lleva una firma: sin ella o con otra, silencio."""
    clave = _clave(svc, sistema_id)
    f = _BOTON.match(m.boton_id or "")
    if not (clave and f and svc.acciones is not None
            and hmac.compare_digest(_mac(clave, f[1], f[2], m.contacto), f[3])):
        _traza().descartar(Motivo.BOTON_INVALIDO)
        return
    sistema = svc.registro.obtener(sistema_id)
    u = await _identificar(svc, sistema_id, m.contacto, avisar=canal)
    if sistema is None or u is None:
        return
    await svc.canal_vinculos.tocar(sistema_id, m.contacto)  # el sistema lo cuenta como uso: el vínculo local también
    await _resolver(svc, sistema_id, sistema, canal, m, u, f[1], uuid.UUID(f[2]))


async def _opcion_texto(svc: Servicios, sistema_id: str, canal: Canal, m: Entrante, opcion: str) -> bool:
    """`1` (confirmar) o `2` (cancelar) donde no hay botones. Vale solo para la última propuesta pendiente de este número;
    si no hay ninguna devuelve False y el mensaje sigue su curso normal (puede ser la respuesta a otra pregunta)."""
    if svc.acciones is None or not await _cupo(svc, sistema_id, m.contacto, "opcion", 10, 60, 200, 2000):
        return False
    sistema = svc.registro.obtener(sistema_id)
    u = await _identificar(svc, sistema_id, m.contacto, avisar=canal)
    if sistema is None or u is None:
        return False
    pendientes = await svc.acciones.pendientes_de(sistema_id, u.usuario_ref, _conv_id(sistema_id, u, m.contacto))
    if not pendientes:
        return False
    _traza().tipo = "opcion"
    await svc.canal_vinculos.tocar(sistema_id, m.contacto)  # el sistema lo cuenta como uso: el vínculo local también
    await _resolver(svc, sistema_id, sistema, canal, m, u, "ok" if opcion == "1" else "no", pendientes[-1].id)
    return True


async def _resolver(svc: Servicios, sistema_id: str, sistema, canal: Canal, m: Entrante, u: Usuario,
                    decision: str, accion_id: uuid.UUID) -> None:
    """Confirma o cancela una propuesta ya autenticada (botón firmado o código)."""
    traza = _traza()
    canal = _como(canal, "resultado_accion")
    accion = await svc.acciones.obtener(sistema_id, u.usuario_ref, accion_id)
    if accion is None or accion.estado != "pendiente":
        traza.nota(Motivo.PROPUESTA_VENCIDA)
        await canal.enviar_texto(m.contacto, VENCIDA)
        return
    traza.dato(propuesta=accion.tool[:64], decision="confirmar" if decision == "ok" else "cancelar")
    if decision == "no":
        cancelada = await cancelar_pendiente(svc, Sesion(u, sistema), accion)
        if not cancelada:
            traza.nota(Motivo.PROPUESTA_VENCIDA)
        await canal.enviar_texto(m.contacto, "Listo, cancelado. No se guardó nada." if cancelada else VENCIDA)
        return
    if accion.destructiva or accion.tool in memorias.NOMBRES:  # no se ofrecen por este canal; por si acaso
        return
    # Token de escritura justo ahora, atado a esta acción: el sistema comprueba que la propuesta fue de este canal.
    t = await _identificar(svc, sistema_id, m.contacto,
                           {"confirmacion": str(accion.id), "huella": accion.huella}, SCOPE_ESCRITURA)
    c = t.accion if t else None
    if (t is None or t.usuario_ref != u.usuario_ref or c is None
            or (c.cid, c.act, c.ph) != (str(accion.id), accion.tool, accion.huella)):
        traza.error(Motivo.NO_CONFIRMADA)
        await canal.enviar_texto(m.contacto, NO_CONFIRMADA)
        return
    r = await ejecutar_confirmada(svc, Sesion(t, sistema), accion_id)
    if r.get("ok"):
        texto = r["mensaje"]
    elif r.get("error") == "accion_no_pendiente":
        traza.nota(Motivo.PROPUESTA_VENCIDA)
        texto = VENCIDA
    else:
        traza.error(Motivo.ACCION_FALLIDA, str(r.get("error") or "")[:32] or None)
        texto = f"No se pudo realizar la acción: {r.get('detalle') or r.get('error')}. No se guardó nada."
    await canal.enviar_texto(m.contacto, a_whatsapp(texto)[:MAX_RESPUESTA])


def _acuse(nombre: str | None, zona: str | None, saludar: bool) -> str:
    """Aviso de «ya lo estoy procesando»: una frase al azar, con saludo si hace horas que no se habla."""
    frase = random.choice(ACUSES)
    if not saludar:
        return frase
    hora = datetime.now(ZoneInfo(zona_h.resolver(zona))).hour
    saludo = "Buen día" if 6 <= hora < 12 else "Buenas tardes" if 12 <= hora < 20 else "Buenas noches"
    # Algunos sistemas ponen el correo en el claim `nombre`: «Buenas tardes, ana@x.com» suena a robot. Sin nombre, mejor.
    primero = [p for p in (nombre or "").split()[:1] if "@" not in p]
    return f"{saludo}{', ' + primero[0] if primero else ''}. {frase}"


async def _turno(svc: Servicios, sistema_id: str, canal: Canal, m: Entrante) -> None:
    t = _traza()
    sistema = svc.registro.obtener(sistema_id)
    if sistema is None:
        t.descartar(Motivo.SIN_SISTEMA)
        return
    info, fallo = _como(canal, "info"), _como(canal, "fallo")
    es_medio = m.tipo in ("imagen", "documento") and bool(m.medio_ref)
    if not es_medio and (m.tipo != "texto" or not m.texto):
        t.nota(Motivo.MEDIO_NO_SOPORTADO)
        await info.enviar_texto(m.contacto, SOLO_TEXTO)
        return
    texto = (m.texto or "").strip() or ("Te envío este archivo." if es_medio else "")
    if len(texto) > svc.settings.max_mensaje_chars:
        t.nota(Motivo.MENSAJE_LARGO)
        await info.enviar_texto(m.contacto, "El mensaje es demasiado largo.")
        return
    u = await _identificar(svc, sistema_id, m.contacto, avisar=canal)
    if u is None:
        return
    previo = await svc.canal_vinculos.tocar(sistema_id, m.contacto)
    # Un aviso que el asistente le mandó también es conversación: contestarlo no empieza de cero (ni saluda como si fuera la primera vez).
    ultimo = previo
    if (avisos := getattr(svc, "avisos", None)) is not None:
        aviso = await avisos.ultimo_envio_a(sistema_id, m.contacto)
        if aviso is not None and (ultimo is None or aviso > ultimo):
            ultimo = aviso
    inactivo = None if ultimo is None else datetime.now(UTC) - ultimo.astimezone(UTC)
    saludar = inactivo is None or inactivo > PAUSA_SALUDO
    activo = inactivo is not None and inactivo < PAUSA_ACUSE

    request_id = uuid.uuid4().hex
    t.request_id = request_id
    try:
        llm, modelo = svc.llm_para(sistema)
    except LLMNoConfigurado:
        t.error(Motivo.LLM_NO_CONFIGURADO)
        await fallo.enviar_texto(m.contacto, FALLO)
        return
    if es_medio and not (llm.capacidades.soporta_imagenes and sistema.adjuntos.habilitado):
        t.nota(Motivo.SIN_IMAGENES)
        await info.enviar_texto(m.contacto, SIN_IMAGENES)
        return
    ctx, config, _, web, excel, version = await armar_turno(
        svc, sistema, u, modelo, request_id, canal="whatsapp",
        entrega_excel=getattr(canal, "tiene_documentos", False))
    # La cuota se reserva antes de descargar y leer el medio: es lo caro, y un medio inválido también cuenta.
    if await reservar_cuota(ctx, svc.limites, svc.metricas):
        t.error(Motivo.CUOTA)
        await fallo.enviar_texto(m.contacto, FALLO)
        return

    await asyncio.sleep(random.uniform(1, 5))
    if activo:
        await asyncio.sleep(random.uniform(3, 5))
    else:
        await _como(canal, "acuse").enviar_texto(m.contacto, _acuse(u.nombre, sistema.zona_horaria, saludar))

    adjuntos: tuple = ()
    if es_medio:
        cfg = svc.settings
        tope = min(sistema.adjuntos.max_kb or cfg.max_imagen_kb, cfg.max_imagen_kb) * 1024
        n = min(sistema.adjuntos.max_archivos or cfg.max_imagenes, cfg.max_imagenes)
        try:
            datos, _ = await canal.descargar_medio(m.medio_ref, medios.MAX_MEDIO_BYTES)
            adjuntos = adj.decodificar(await medios.a_imagenes(datos, max_bytes=tope, max_imagenes=n),
                                       max_imagenes=n, max_bytes=tope)
        except (ErrorCanal, medios.MedioInvalido, adj.AdjuntoInvalido) as e:
            log.info("[%s] medio rechazado (%s)", request_id, type(e).__name__)
            t.nota(Motivo.MEDIO_INVALIDO, type(e).__name__)
            await info.enviar_texto(m.contacto, MEDIO_FALLO)
            return
        t.dato(imagenes=len(adjuntos))
    conv_id = _conv_id(sistema_id, u, m.contacto)
    historial = await svc.repo.historial(sistema_id, u.usuario_ref, conv_id, svc.settings.max_turnos_historial)
    error: list[str] = []

    tarjetas: list[dict] = []
    generados: dict[str, dict] = {}

    async def emit(evento: str, datos) -> None:
        if evento == events.ERROR:
            error.append(str(datos))
        elif evento == events.CONFIRMACION:
            tarjetas.append(datos)
        elif evento == events.UI and excel:
            for a in datos:
                if a.get("tipo") == "descarga":
                    generados.setdefault(a["id"], {"id": a["id"], "nombre": a["nombre"]})

    lectura = (asyncio.create_task(adj.leer(llm, modelo, adjuntos, svc.settings.max_output_tokens))
               if adjuntos and sistema.leer_imagenes else None)
    # Escritura por el canal: opt-in del operador (`canal_mensajeria.acciones`) y solo si hay con qué firmar los botones o el código.
    permitidas = frozenset(sistema.canal_mensajeria.acciones) if sistema.canal_mensajeria else frozenset()
    clave = _clave(svc, sistema_id)
    escribe = bool(permitidas and clave and svc.acciones is not None)
    bloqueadas = frozenset(sistema.canal_mensajeria.lecturas_bloqueadas) if sistema.canal_mensajeria else frozenset()
    conector = _ConectorCanal(svc.conector.para(u, request_id), permitidas if escribe else frozenset(), bloqueadas)
    # `memoria=None`: recordar/olvidar se confirman en el widget, no hay cómo por aquí.
    res = await run_turn(ctx, llm, conector, svc.auditoria, svc.limites, historial,
                         texto, emit, conv_id, config, acciones=svc.acciones if escribe else None, adjuntos=adjuntos,
                         recientes=svc.recientes if sistema.consultas_recientes else None,
                         memoria=None, web=web, metricas=svc.metricas,
                         excel=svc.archivos if excel else None, reservar=False)
    t.dato(duracion_ms=getattr(res, "tiempos", {}).get("total"), llamadas_llm=getattr(res, "llamadas_llm", 0) or None,
           tools=sorted({ll.nombre[:64] for x in res.nuevos for ll in getattr(x, "llamadas", ())})[:8] or None)
    if not res.completo:
        if lectura:
            lectura.cancel()
        log.info("[%s] turno de canal sin completar (%s %s)", request_id, res.motivo, error)
        t.error(Motivo.TURNO_INCOMPLETO, res.motivo)
        await fallo.enviar_texto(m.contacto, FALLO)
        return
    leidos, uso_lectura = await lectura if lectura else ([], Uso())
    nuevos = [await adj.para_guardar(x, svc.adjuntos, sistema_id, u.usuario_ref, leidos) for x in res.nuevos]
    await asyncio.shield(svc.repo.guardar_turno(sistema_id, u.usuario_ref, conv_id, "WhatsApp", nuevos,
                                                res.uso + uso_lectura, modelo, version, list(generados.values())))
    # El turno ya está persistido: un fallo externo nunca vuelve a ejecutar el modelo.
    await _entregar_archivos(svc, sistema_id, u, canal, m.contacto, list(generados))
    if not res.texto:
        t.error(Motivo.TURNO_INCOMPLETO, "sin_texto")
    await _como(canal, "respuesta" if res.texto else "fallo").enviar_texto(
        m.contacto, a_whatsapp(res.texto or FALLO)[:MAX_RESPUESTA])
    if escribe:
        await _ofrecer(svc, sistema_id, canal, u, m.contacto, clave, tarjetas)


async def _entregar_archivos(svc: Servicios, sistema_id: str, u: Usuario, canal: Canal,
                            contacto: str, ids: list[str]) -> None:
    t, info = _traza(), _como(canal, "info")
    if ids:
        t.dato(documentos=len(dict.fromkeys(ids)))
    for id_ in dict.fromkeys(ids):
        try:
            archivo = await svc.archivos.obtener(sistema_id, u.usuario_ref, uuid.UUID(id_))
        except ValueError:
            archivo = None
        if archivo is None:
            log.warning("canal %s: archivo %s no disponible, ajeno o vencido", sistema_id, id_)
            t.nota(Motivo.ARCHIVO_NO_DISPONIBLE)
            await info.enviar_texto(contacto, "No pude adjuntar uno de los archivos: no está disponible o venció.")
            continue
        try:
            await canal.enviar_documento(contacto, archivo.datos, archivo.nombre, archivo.tipo_mime)
        except ErrorCanal as e:
            # Un timeout puede ocultar una aceptación: una sola solicitud, sin reintentos.
            log.warning("canal %s: envío de documento sin confirmar (código %s)", sistema_id, e.codigo)
            t.nota(Motivo.DOCUMENTO_SIN_CONFIRMAR, str(e.estado or e.codigo or "") or None)
            await info.enviar_texto(
                contacto, f"No pude confirmar el envío de {archivo.nombre}. No lo reintenté automáticamente.")
