# ruff: noqa: F811  (se reutilizan fixtures de test_api.py por importación)
"""Sesión OpenWA compartida (`whatsapp/openwa-sesion-compartida-plan.md`): `mock-a` es el dueño de la sesión (como
fiscalst) y `mock-b` un invitado (como patrinal)."""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, update

from asistente.api import canal_flujo
from asistente.api.admin import _verificar_sesion
from asistente.api.avisos_flujo import procesar_uno
from asistente.api.canal_flujo import _clave, enrutar
from asistente.api.errores import ErrorApi
from asistente.core.canales.base import Entrante
from asistente.core.canales.config import CanalOpenWAConfig
from asistente.core.llm.falso import texto
from asistente.sistemas.registro import (
    EntradaRegistro,
    RegistroSistemas,
    desde_yaml,
    secretos_canal,
)
from asistente.store.avisos import AvisosSql
from asistente.store.canal import MensajesCanal, VinculosCanal
from asistente.store.models import Aviso, CanalVinculo
from conftest import entorno, entrada_sistema, firmar
from test_api import construir_app, llm, sesiones  # noqa: F401  (fixtures por importación)

WS = "webhook-secret"
SESION = {"proveedor": "openwa", "base_url": "http://openwa:2785", "session_id": "s1"}
CODIGOS = {"mock-a": "FST-AAAA2222", "mock-b": "PAT-BBBB3333"}
TA = "token-avisos-de-mock-b"


def _canal(dueno: str = "mock-a", prefijo: str | None = "PAT", **extra) -> dict:
    return {"proveedor": "openwa", "sesion_de": dueno, **({"prefijo": prefijo} if prefijo else {}), **extra}


def _entrada(sid: str, canal: dict | None, *, habilitado: bool = True, avisos: dict | None = None) -> EntradaRegistro:
    cfg, sec = desde_yaml(entrada_sistema(sid, habilitado=habilitado,
                                          **({"canal_mensajeria": canal} if canal else {}),
                                          **({"avisos": avisos} if avisos else {})), entorno(sid))
    sec = {**sec, "token_canal": "tc"}
    if canal and not canal.get("sesion_de"):
        sec |= {"owa_api_key": "key", "owa_webhook_secret": WS}
    if avisos:
        sec |= {"token_avisos": TA}
    return EntradaRegistro(sid, cfg, sec)


def _registro(*entradas: EntradaRegistro) -> RegistroSistemas:
    r = RegistroSistemas()
    r.aplicar(entradas)
    return r


# --- configuración y registro ---

def test_config_propia_o_compartida_nunca_ambas():
    assert CanalOpenWAConfig(**SESION).propia
    assert not CanalOpenWAConfig(**_canal()).propia
    for malo in ({**SESION, "sesion_de": "mock-a"}, {"proveedor": "openwa"}, {"proveedor": "openwa", "base_url": "http://x"},
                 {**_canal(), "prefijo": "pa"}, {**_canal(), "prefijo": "DEMASIADOLARGO"}):
        with pytest.raises(ValueError):
            CanalOpenWAConfig(**malo)
    assert CanalOpenWAConfig(**_canal(prefijo="SGAPAT")).prefijo == "SGAPAT"  # hasta 8 letras


def test_invitado_sin_secretos_owa():
    assert secretos_canal({"canal_mensajeria": _canal()}) == ()
    assert secretos_canal({"canal_mensajeria": SESION}) == ("owa_api_key", "owa_webhook_secret")


def test_registro_invitado_valido():
    r = _registro(_entrada("mock-a", {**SESION, "prefijo": "FST"}), _entrada("mock-b", _canal()))
    assert r.invitados("mock-a") == ("mock-b",) and r.errores == {}
    assert r.clave_sesion("mock-b") == "mock-a" and r.clave_sesion("mock-a") == "mock-a"
    assert [s.id for s in r.miembros("mock-a")] == ["mock-a", "mock-b"]
    assert r.secreto_sesion("mock-a", "owa_webhook_secret") == WS and r.secreto("mock-b", "owa_webhook_secret") is None


def test_dueno_deshabilitado_sigue_prestando_la_sesion():
    r = _registro(_entrada("mock-a", {**SESION, "prefijo": "FST"}, habilitado=False), _entrada("mock-b", _canal()))
    assert r.obtener("mock-a") is None and r.sesion_owa("mock-a") is not None
    assert r.invitados("mock-a") == ("mock-b",) and [s.id for s in r.miembros("mock-a")] == ["mock-b"]
    assert r.secreto_sesion("mock-a", "owa_api_key") == "key"
    assert r.sesiones_openwa() == [{"id": "mock-a", "prefijo": "FST", "habilitado": False}]


@pytest.mark.parametrize("dueno,invitado,motivo", [
    ({**SESION, "prefijo": "FST"}, _canal(dueno="no-existe"), "no existe"),
    (SESION, _canal(), "no tiene prefijo"),
    ({**SESION, "prefijo": "FST"}, _canal(prefijo=None), "falta canal_mensajeria.prefijo"),
    ({**SESION, "prefijo": "FST"}, _canal(prefijo="FST"), "repetido"),
    (None, _canal(), "no existe"),  # el dueño no tiene canal
])
def test_invitado_invalido_se_descarta_y_el_dueno_no(dueno, invitado, motivo):
    r = _registro(_entrada("mock-a", dueno), _entrada("mock-b", invitado))
    assert r.obtener("mock-a") is not None and r.obtener("mock-b") is None
    assert motivo in r.errores["mock-b"] and "mock-a" not in r.errores and r.invitados("mock-a") == ()


def test_dos_invitados_con_el_mismo_prefijo_se_descartan_ambos():
    r = _registro(_entrada("mock-a", {**SESION, "prefijo": "FST"}), _entrada("mock-b", _canal()),
                  _entrada("mock-c", _canal()))
    assert r.obtener("mock-a") is not None and r.obtener("mock-b") is None and r.obtener("mock-c") is None


def test_un_invitado_no_puede_ser_dueno_de_otro():
    r = _registro(_entrada("mock-a", {**SESION, "prefijo": "FST"}), _entrada("mock-b", _canal()),
                  _entrada("mock-c", _canal(dueno="mock-b", prefijo="CCC")))
    assert r.obtener("mock-c") is None and r.invitados("mock-a") == ("mock-b",)


# --- flujo ---

class _Salida:
    tiene_botones = False

    def __init__(self):
        self.enviados = []

    async def enviar_texto(self, contacto, t):
        self.enviados.append((contacto, t))
        return "owa." + uuid.uuid4().hex

    def textos(self) -> list[str]:
        return [t for _, t in self.enviados]


class Mundo:
    def __init__(self, api, svc, llm, sesiones):
        self.api, self.svc, self.llm, self.sesiones = api, svc, llm, sesiones
        self.salida = _Salida()
        self.llamadas: list[tuple[str, str]] = []
        self.vinculados: dict[tuple[str, str], str] = {}
        self.usuario = "u" + uuid.uuid4().hex[:10]  # propio: los cupos diarios de los usuarios fijos se comparten

    def registrar(self, *, dueno_habilitado=True, invitado: dict | None = None, avisos=False, dueno_canal=None):
        av = {"habilitado": True, "pausa_min_s": 0, "pausa_max_s": 0} if avisos else None
        self.svc.registro.aplicar([
            _entrada("mock-a", dueno_canal if dueno_canal is not None else {**SESION, "prefijo": "FST"},
                     habilitado=dueno_habilitado, avisos=av),
            _entrada("mock-b", invitado if invitado is not None else _canal(), avisos=av)])

    async def msg(self, t: str, contacto: str) -> None:
        await enrutar(self.svc, "mock-a", self.salida,
                      Entrante(id="w" + uuid.uuid4().hex, contacto=contacto, tipo="texto", texto=t))

    def rutas(self, sistema: str) -> list[str]:
        return [r for s, r in self.llamadas if s == sistema]


def _numero() -> str:
    return "598" + str(uuid.uuid4().int)[:8]


@pytest.fixture
async def mundo(construir_app, sesiones, monkeypatch, llm):
    async with construir_app() as api:
        svc = api._transport.app.state.servicios
        svc.canal_vinculos, svc.canal_mensajes, svc.avisos = VinculosCanal(sesiones), MensajesCanal(sesiones), AvisosSql(sesiones)
        async with sesiones.begin() as s:  # lo pendiente de otros tests no es de este mundo
            await s.execute(delete(Aviso))
        m = Mundo(api, svc, llm, sesiones)

        def sistema(req: httpx.Request) -> httpx.Response:
            sid, cuerpo = req.url.host, json.loads(req.content)
            m.llamadas.append((sid, req.url.path))
            if req.url.path.endswith("/vincular"):
                if cuerpo["codigo"].upper() != CODIGOS[sid]:
                    return httpx.Response(404)
                m.vinculados[(sid, cuerpo["wa_id"])] = m.usuario
                return httpx.Response(200, json={"ok": True, "nombre": "Ana"})
            sub = m.vinculados.get((sid, cuerpo["wa_id"]))
            return httpx.Response(200, json={"token": firmar(sid, sub, canal="whatsapp")}) if sub else httpx.Response(404)

        svc.http = httpx.AsyncClient(transport=httpx.MockTransport(sistema))
        monkeypatch.setattr(canal_flujo.random, "uniform", lambda a, b: 0)
        m.registrar()
        yield m


async def test_vincular_va_solo_al_sistema_del_prefijo(mundo):
    wa = _numero()
    await mundo.msg("vincular pat-bbbb3333", wa)
    assert mundo.llamadas == [("mock-b", "/asistente/canal/vincular"), ("mock-b", "/asistente/canal/token")]
    assert await mundo.svc.canal_vinculos.activo("mock-b", wa) and not await mundo.svc.canal_vinculos.activo("mock-a", wa)
    assert "vinculado" in mundo.salida.textos()[-1] and not mundo.salida.textos()[-1].startswith("*[")
    mundo.llamadas.clear()
    await mundo.msg("VINCULAR FST-AAAA2222", wa)
    assert {s for s, _ in mundo.llamadas} == {"mock-a"}


@pytest.mark.parametrize("codigo", ["XYZ-AAAA2222", "AAAA2222", "MOCK-B"])
async def test_vincular_sin_prefijo_conocido_es_silencio_sin_llamadas(mundo, codigo):
    await mundo.msg(f"VINCULAR {codigo}", _numero())
    assert mundo.llamadas == [] and mundo.salida.enviados == []


async def test_cupo_de_vincular_es_del_numero_en_la_sesion(mundo):
    wa = _numero()
    for codigo in ("FST-MALO0001", "PAT-MALO0002", "FST-MALO0003", "PAT-MALO0004", "PAT-BBBB3333"):
        await mundo.msg(f"VINCULAR {codigo}", wa)
    assert len(mundo.llamadas) == 3  # 3 por minuto por número, alternando prefijos
    assert not await mundo.svc.canal_vinculos.activo("mock-b", wa)


async def test_numero_sin_vinculo_silencio(mundo):
    await mundo.msg("hola", _numero())
    assert mundo.llamadas == [] and mundo.salida.enviados == []


async def test_un_solo_sistema_sin_nombre_y_cambiar_va_al_modelo(mundo):
    wa = _numero()
    await mundo.msg("VINCULAR PAT-BBBB3333", wa)
    mundo.salida.enviados.clear()
    mundo.llm.usar(texto("Respuesta de B"))
    await mundo.msg("cambiar", wa)
    assert mundo.salida.textos() == ["Respuesta de B"]


async def test_dos_sistemas_nombre_cambiar_y_activo(mundo):
    wa = _numero()
    await mundo.msg("VINCULAR FST-AAAA2222", wa)
    await mundo.msg("VINCULAR PAT-BBBB3333", wa)  # el último vinculado queda activo
    mundo.salida.enviados.clear()
    mundo.llamadas.clear()
    mundo.llm.usar(texto("Desde B"))
    await mundo.msg("hola", wa)
    assert mundo.salida.textos() == ["*[MOCK-B]*\nDesde B"] and {s for s, _ in mundo.llamadas} == {"mock-b"}

    mundo.salida.enviados.clear()
    await mundo.msg("cambiar", wa)  # sin argumento: lista los otros sistemas de ESTE número
    assert mundo.salida.textos() == ["Ahora hablás con *MOCK-B*.\nPara hablar con otro, escribí:\nCAMBIAR FST (MOCK-A)"]
    mundo.salida.enviados.clear()
    await mundo.msg("CAMBIAR XYZ", wa)  # prefijo ajeno: la misma lista, nada nuevo
    assert "CAMBIAR FST (MOCK-A)" in mundo.salida.textos()[0]

    mundo.salida.enviados.clear()
    mundo.llamadas.clear()
    await mundo.msg("cambiar fst", wa)
    assert mundo.salida.textos() == ["Listo, ahora hablás con *MOCK-A*."] and mundo.llamadas == []
    mundo.salida.enviados.clear()
    mundo.llm.usar(texto("Desde A"))
    await mundo.msg("hola", wa)
    assert mundo.salida.textos() == ["*[MOCK-A]*\nDesde A"] and {s for s, _ in mundo.llamadas} == {"mock-a"}
    async with mundo.sesiones() as s:  # CAMBIAR no alarga la vigencia: solo el turno toca ultimo_uso
        fila = await s.get(CanalVinculo, ("mock-a", wa))
    assert fila.elegido_en is not None


async def test_dueno_deshabilitado_no_corta_al_invitado(mundo):
    wa, solo_a = _numero(), _numero()
    await mundo.msg("VINCULAR FST-AAAA2222", wa)
    await mundo.msg("VINCULAR FST-AAAA2222", solo_a)
    await mundo.msg("VINCULAR PAT-BBBB3333", wa)
    await mundo.msg("cambiar fst", wa)
    mundo.registrar(dueno_habilitado=False)
    mundo.salida.enviados.clear()
    mundo.llamadas.clear()
    mundo.llm.usar(texto("Desde B"))
    await mundo.msg("hola", wa)  # el activo era A, pero A está deshabilitado: va a B y sin nombre (queda uno)
    assert mundo.salida.textos() == ["Desde B"] and {s for s, _ in mundo.llamadas} == {"mock-b"}
    mundo.salida.enviados.clear()
    mundo.llamadas.clear()
    await mundo.msg("hola", solo_a)
    await mundo.msg("VINCULAR FST-AAAA2222", _numero())
    assert mundo.salida.enviados == [] and mundo.llamadas == []


def test_clave_del_invitado_es_la_de_la_sesion(mundo):
    assert _clave(mundo.svc, "mock-b") == WS == _clave(mundo.svc, "mock-a")


# --- webhook ---

def _webhook(contacto: str, t: str = "hola") -> tuple[bytes, dict]:
    d = {"id": "3EB0" + uuid.uuid4().hex[:8], "chatId": f"{contacto}@c.us", "from": f"{contacto}@c.us", "body": t,
         "type": "text", "fromMe": False, "isGroup": False}
    cuerpo = json.dumps({"event": "message.received", "sessionId": "s1", "data": d}).encode()
    return cuerpo, {"X-OpenWA-Signature": "sha256=" + hmac.new(WS.encode(), cuerpo, hashlib.sha256).hexdigest()}


@pytest.fixture
def despachos(mundo, monkeypatch):
    vistos = []

    async def falso_enrutar(svc, sid, canal, m):
        vistos.append(("enrutar", sid))

    async def falso_procesar(svc, sid, canal, m):
        vistos.append(("procesar", sid))

    monkeypatch.setattr("asistente.api.canal.enrutar", falso_enrutar)
    monkeypatch.setattr("asistente.api.canal.procesar", falso_procesar)
    return vistos


async def test_webhook_con_invitados_enruta_y_el_invitado_no_tiene_webhook(mundo, despachos):
    cuerpo, firma = _webhook(_numero())
    assert (await mundo.api.post("/canal/mock-a/webhook", content=cuerpo, headers=firma)).status_code == 200
    assert (await mundo.api.post("/canal/mock-a/webhook", content=cuerpo, headers=firma)).status_code == 200  # reenvío
    assert (await mundo.api.post("/canal/mock-b/webhook", content=cuerpo, headers=firma)).status_code == 403
    assert despachos == [("enrutar", "mock-a")]


async def test_webhook_sin_invitados_es_el_flujo_de_siempre(mundo, despachos):
    mundo.registrar(invitado={})  # mock-b sin canal
    cuerpo, firma = _webhook(_numero())
    assert (await mundo.api.post("/canal/mock-a/webhook", content=cuerpo, headers=firma)).status_code == 200
    assert despachos == [("procesar", "mock-a")]


async def test_webhook_dueno_deshabilitado(mundo, despachos):
    mundo.registrar(dueno_habilitado=False)
    cuerpo, firma = _webhook(_numero())
    assert (await mundo.api.post("/canal/mock-a/webhook", content=cuerpo, headers=firma)).status_code == 200
    mundo.registrar(dueno_habilitado=False, invitado={})  # sin invitados: deshabilitado es 403, como siempre
    cuerpo, firma = _webhook(_numero())
    assert (await mundo.api.post("/canal/mock-a/webhook", content=cuerpo, headers=firma)).status_code == 403
    assert despachos == [("enrutar", "mock-a")]


# --- avisos ---

async def _aviso(mundo, sid: str, wa: str, **cambios) -> dict:
    c = {"id_evento": "ev:" + uuid.uuid4().hex[:12], "tipo": "refacturacion_pendiente",
         "destinatario": {"usuario_ref": mundo.usuario, "wa_id": wa}, "texto": f"Aviso de {sid}",
         "contexto": {"ref": "F-1"}, "adjunto": None, **cambios}
    r = await mundo.api.post(f"/sistemas/{sid}/avisos", content=json.dumps(c), headers={"Authorization": f"Bearer {TA}"})
    assert r.status_code == 202, r.text
    return c


async def _correr(mundo) -> bool:
    return await procesar_uno(mundo.svc, lambda svc, sid: mundo.salida)


async def _estado(mundo, sid, c) -> Aviso:
    return await mundo.svc.avisos.obtener(sid, c["id_evento"])


async def test_aviso_del_invitado_sale_por_la_sesion_y_lo_activa(mundo):
    mundo.registrar(avisos=True)
    wa = _numero()
    await mundo.msg("VINCULAR PAT-BBBB3333", wa)
    await mundo.msg("VINCULAR FST-AAAA2222", wa)  # activo: A
    async with mundo.sesiones.begin() as s:  # A no conversa hace rato: el aviso de B no espera
        await s.execute(update(CanalVinculo).where(CanalVinculo.contacto == wa)
                        .values(ultimo_uso=datetime.now(UTC) - timedelta(hours=1)))
    mundo.salida.enviados.clear()
    c = await _aviso(mundo, "mock-b", wa)
    assert await _correr(mundo) is True
    assert (await _estado(mundo, "mock-b", c)).estado == "enviado"
    assert mundo.salida.textos() == ["*[MOCK-B]*\nAviso de mock-b"]  # 2 sistemas en el número: con nombre
    activos = await mundo.svc.canal_vinculos.activos_de(wa, ["mock-a", "mock-b"])
    assert activos[0].sistema_id == "mock-b"  # la respuesta del usuario irá a B
    assert activos[0].ultimo_uso < datetime.now(UTC) - timedelta(minutes=30)  # el aviso no renueva la vigencia


async def test_aviso_espera_si_el_numero_conversa_con_otro_sistema(mundo):
    mundo.registrar(avisos=True)
    wa = _numero()
    await mundo.msg("VINCULAR PAT-BBBB3333", wa)
    await mundo.msg("VINCULAR FST-AAAA2222", wa)  # activo A, usado ahora
    mundo.salida.enviados.clear()
    c = await _aviso(mundo, "mock-b", wa)
    assert await _correr(mundo) is False
    f = await _estado(mundo, "mock-b", c)
    assert f.estado == "pendiente" and f.intentos == 0 and f.proximo_intento > datetime.now(UTC)
    assert mundo.salida.enviados == []


async def test_espaciado_y_tope_por_numero_son_de_la_sesion(mundo, monkeypatch):
    mundo.registrar(avisos=True)
    wa = _numero()
    for codigo in ("PAT-BBBB3333", "FST-AAAA2222"):
        await mundo.msg(f"VINCULAR {codigo}", wa)
    monkeypatch.setattr(canal_flujo.random, "uniform", lambda a, b: a)  # el mismo `random` del worker: pausa real
    mundo.salida.enviados.clear()
    async with mundo.sesiones.begin() as s:
        await s.execute(update(CanalVinculo).where(CanalVinculo.contacto == wa)
                        .values(ultimo_uso=datetime.now(UTC) - timedelta(hours=1)))
    await _aviso(mundo, "mock-a", wa)
    assert await _correr(mundo) is True
    # B con pausa de 60 s: el envío de A cuenta para el espaciado del número.
    mundo.svc.registro.aplicar([
        _entrada("mock-a", {**SESION, "prefijo": "FST"}, avisos={"habilitado": True, "pausa_min_s": 0, "pausa_max_s": 0}),
        _entrada("mock-b", _canal(), avisos={"habilitado": True, "pausa_min_s": 60, "pausa_max_s": 60})])
    c = await _aviso(mundo, "mock-b", wa)
    assert await _correr(mundo) is False and (await _estado(mundo, "mock-b", c)).estado == "pendiente"
    # Sin pausa pero con tope 1 por número: el de A ya lo consumió.
    mundo.svc.registro.aplicar([
        _entrada("mock-a", {**SESION, "prefijo": "FST"}, avisos={"habilitado": True, "pausa_min_s": 0, "pausa_max_s": 0}),
        _entrada("mock-b", _canal(), avisos={"habilitado": True, "pausa_min_s": 0, "pausa_max_s": 0,
                                             "tope_diario_numero": 1})])
    assert await _correr(mundo) is False and (await _estado(mundo, "mock-b", c)).estado == "pendiente"
    assert len(mundo.salida.enviados) == 1


async def test_tope_de_la_sesion(mundo):
    av = {"habilitado": True, "pausa_min_s": 0, "pausa_max_s": 0}
    mundo.svc.registro.aplicar([_entrada("mock-a", {**SESION, "prefijo": "FST", "tope_avisos_sesion": 1}, avisos=av),
                                _entrada("mock-b", _canal(), avisos=av)])
    a, b = _numero(), _numero()
    await mundo.msg("VINCULAR FST-AAAA2222", a)
    await mundo.msg("VINCULAR PAT-BBBB3333", b)
    await _aviso(mundo, "mock-a", a)
    assert await _correr(mundo) is True
    c = await _aviso(mundo, "mock-b", b)  # otro número y otro sistema, pero la sesión ya envió 1 en 24 h
    assert await _correr(mundo) is False and (await _estado(mundo, "mock-b", c)).estado == "pendiente"


# --- panel: validación al guardar ---

def test_validacion_al_guardar(mundo):
    svc = mundo.svc
    _verificar_sesion("mock-b", {"canal_mensajeria": _canal()}, svc)  # válido
    _verificar_sesion("mock-a", {"canal_mensajeria": {**SESION, "prefijo": "FST"}}, svc)
    casos = [
        ("mock-b", _canal(dueno="no-existe"), 422, "sesion_inexistente"),
        ("mock-b", _canal(dueno="mock-b"), 422, "sesion_inexistente"),
        ("mock-b", _canal(prefijo=None), 422, "prefijo_obligatorio"),
        ("mock-b", _canal(prefijo="FST"), 409, "prefijo_repetido"),
        ("nuevo", _canal(prefijo="PAT"), 409, "prefijo_repetido"),
        ("mock-a", None, 409, "sesion_con_invitados"),
        ("mock-a", SESION, 409, "sesion_con_invitados"),
        ("mock-a", {**SESION, "prefijo": "PAT"}, 409, "prefijo_repetido"),
    ]
    for sid, canal, estado, codigo in casos:
        with pytest.raises(ErrorApi) as e:
            _verificar_sesion(sid, {"canal_mensajeria": canal} if canal else {}, svc)
        assert (e.value.status, e.value.codigo) == (estado, codigo), (sid, canal)


async def test_vista_del_panel_lista_sesiones_e_invitados(mundo, monkeypatch):
    from asistente.api import admin
    leido = {"id": "mock-a", "version": 1, "config": {}, "secretos": {}, "tool_estado": {}}

    async def leer(_s, _sid):
        return dict(leido)

    monkeypatch.setattr(admin.escritura, "leer", leer)
    mundo.svc.sesiones = mundo.sesiones
    vista = await admin.sistema("mock-a", mundo.svc)
    assert vista["invitados"] == ["mock-b"] and vista["sesiones_openwa"] == []
    vista = await admin.sistema("mock-b", mundo.svc)
    assert vista["sesiones_openwa"] == [{"id": "mock-a", "prefijo": "FST", "habilitado": True}]
