# ruff: noqa: F811  (se reutilizan fixtures de test_api.py por importación)
"""Sesión de mensajería con dos sistemas (`whatsapp/openwa-sesion-entidad-plan.md`, prueba 29): `mock-a` (prefijo FST,
como fiscalst) y `mock-b` (PAT, como patrinal) son miembros por igual de la sesión `s1`."""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, update

from asistente.api import canal_flujo
from asistente.api.avisos_flujo import procesar_uno
from asistente.api.canal_flujo import _clave, enrutar
from asistente.core.canales.base import Entrante
from asistente.core.llm.falso import texto
from asistente.sistemas.registro import EntradaRegistro, RegistroSistemas, desde_yaml
from asistente.store.avisos import AvisosSql
from asistente.store.canal import MensajesCanal, VinculosCanal
from asistente.store.models import Aviso, CanalVinculo, ContadorUso
from conftest import entorno, entrada_sistema, firmar, sesion_en_memoria
from test_api import construir_app, llm, sesiones  # noqa: F401  (fixtures por importación)

WS = "webhook-secret"
SESION = "s1"
CODIGOS = {"mock-a": "FST-AAAA2222", "mock-b": "PAT-BBBB3333"}
TA = "token-avisos-de-mock-b"


def _canal(prefijo: str = "PAT", sesion: str = SESION, **extra) -> dict:
    return {"proveedor": "openwa", "sesion": sesion, "prefijo": prefijo, **extra}


def _entrada(sid: str, canal: dict | None, *, habilitado: bool = True, avisos: dict | None = None) -> EntradaRegistro:
    cfg, sec = desde_yaml(entrada_sistema(sid, habilitado=habilitado,
                                          **({"canal_mensajeria": canal} if canal else {}),
                                          **({"avisos": avisos} if avisos else {})), entorno(sid))
    sec = {**sec, "token_canal": "tc"}
    if avisos:
        sec |= {"token_avisos": TA}
    return EntradaRegistro(sid, cfg, sec)


def _registro(*entradas: EntradaRegistro, sesiones=None) -> RegistroSistemas:
    r = RegistroSistemas()
    r.aplicar(entradas, sesiones if sesiones is not None else [sesion_en_memoria(SESION, webhook_secret=WS)])
    return r


# --- registro ---

def test_miembros_y_claves_de_la_sesion():
    r = _registro(_entrada("mock-a", _canal("FST")), _entrada("mock-b", _canal()))
    assert r.errores == {} and r.advertencias == {}
    assert r.clave_sesion("mock-a") == r.clave_sesion("mock-b") == SESION
    assert [s.id for s in r.miembros(SESION)] == ["mock-a", "mock-b"] and r.miembros_todos(SESION) == ("mock-a", "mock-b")
    assert r.secreto_sesion(SESION, "owa_webhook_secret") == WS and r.secreto("mock-b", "owa_webhook_secret") is None


def test_miembro_deshabilitado_sigue_contando_pero_no_recibe():
    r = _registro(_entrada("mock-a", _canal("FST"), habilitado=False), _entrada("mock-b", _canal()))
    assert r.obtener("mock-a") is None and r.clave_sesion("mock-a") == SESION
    assert [s.id for s in r.miembros(SESION)] == ["mock-b"] and r.miembros_todos(SESION) == ("mock-a", "mock-b")
    assert r.ficha("mock-a") == {"id": "mock-a", "nombre": "MOCK-A", "prefijo": "FST", "habilitado": False,
                                 "retencion_dias": 30}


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

    def registrar(self, *, a_habilitado=True, b_canal: dict | None = None, avisos=False, a_avisos=None, b_avisos=None,
                  sesion=None):
        av = {"habilitado": True, "pausa_min_s": 0, "pausa_max_s": 0} if avisos else None
        self.svc.registro.aplicar([
            _entrada("mock-a", _canal("FST"), habilitado=a_habilitado, avisos=a_avisos or av),
            _entrada("mock-b", b_canal if b_canal is not None else _canal(), avisos=b_avisos or av)],
            [sesion or sesion_en_memoria(SESION, webhook_secret=WS)])

    async def msg(self, t: str, contacto: str) -> None:
        await enrutar(self.svc, SESION, self.salida,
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
            # Ni los cupos globales de la sesión (vincular: 30 por minuto, compartidos por todos los tests).
            await s.execute(delete(ContadorUso).where(ContadorUso.sistema_id == SESION,
                                                      ContadorUso.usuario_ref.like("%\x1f*")))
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


async def test_un_miembro_deshabilitado_no_corta_al_otro(mundo):
    wa, solo_a = _numero(), _numero()
    await mundo.msg("VINCULAR FST-AAAA2222", wa)
    await mundo.msg("VINCULAR FST-AAAA2222", solo_a)
    await mundo.msg("VINCULAR PAT-BBBB3333", wa)
    await mundo.msg("cambiar fst", wa)
    mundo.registrar(a_habilitado=False)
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


def test_clave_de_confirmacion_es_la_de_la_sesion(mundo):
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


async def test_webhook_de_la_sesion_siempre_enruta(mundo, despachos):
    cuerpo, firma = _webhook(_numero())
    assert (await mundo.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)).status_code == 200
    assert (await mundo.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)).status_code == 200
    for ruta in ("/canal/mock-a/webhook", "/canal/mock-b/webhook", f"/canal/{SESION}/webhook"):  # sin ruta heredada
        assert (await mundo.api.post(ruta, content=cuerpo, headers=firma)).status_code == 403
    assert despachos == [("enrutar", SESION)]  # el reenvío no se procesa


async def test_webhook_con_un_solo_miembro_tambien_enruta(mundo, despachos):
    mundo.registrar(b_canal={})  # mock-b sin canal
    cuerpo, firma = _webhook(_numero())
    assert (await mundo.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)).status_code == 200
    assert despachos == [("enrutar", SESION)]


async def test_webhook_sin_miembros_habilitados_403(mundo, despachos):
    mundo.registrar(a_habilitado=False)
    cuerpo, firma = _webhook(_numero())
    assert (await mundo.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)).status_code == 200
    mundo.registrar(a_habilitado=False, b_canal={})
    cuerpo, firma = _webhook(_numero())
    assert (await mundo.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)).status_code == 403
    assert despachos == [("enrutar", SESION)]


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


async def test_aviso_de_un_miembro_sale_por_la_sesion_y_lo_activa(mundo):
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
    mundo.registrar(avisos=True, b_avisos={"habilitado": True, "pausa_min_s": 60, "pausa_max_s": 60})
    c = await _aviso(mundo, "mock-b", wa)
    assert await _correr(mundo) is False and (await _estado(mundo, "mock-b", c)).estado == "pendiente"
    # Sin pausa pero con tope 1 por número: el de A ya lo consumió.
    mundo.registrar(avisos=True, b_avisos={"habilitado": True, "pausa_min_s": 0, "pausa_max_s": 0,
                                           "tope_diario_numero": 1})
    assert await _correr(mundo) is False and (await _estado(mundo, "mock-b", c)).estado == "pendiente"
    assert len(mundo.salida.enviados) == 1


async def test_tope_de_la_sesion(mundo):
    mundo.registrar(avisos=True, sesion=sesion_en_memoria(SESION, webhook_secret=WS, tope=1))
    a, b = _numero(), _numero()
    await mundo.msg("VINCULAR FST-AAAA2222", a)
    await mundo.msg("VINCULAR PAT-BBBB3333", b)
    await _aviso(mundo, "mock-a", a)
    assert await _correr(mundo) is True
    c = await _aviso(mundo, "mock-b", b)  # otro número y otro sistema, pero la sesión ya envió 1 en 24 h
    assert await _correr(mundo) is False and (await _estado(mundo, "mock-b", c)).estado == "pendiente"
