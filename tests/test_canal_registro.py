# ruff: noqa: F811  (se reutilizan fixtures por importación)
"""Registro operativo del canal (panel → Mensajería): una fila por mensaje, con su desenlace y motivo, sin contenido.
`mock-a` (FST) y `mock-b` (PAT) son miembros de la sesión `s1`, como en `test_sesion_compartida.py`."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update

from asistente.api import admin
from asistente.api.avisos_flujo import procesar_uno
from asistente.api.canal_flujo import enrutar, procesar
from asistente.api.canal_traza import Motivo, motivo_valido
from asistente.core.canales.base import Entrante, ErrorCanal
from asistente.core.llm.falso import texto
from asistente.servicios import LLMNoConfigurado
from asistente.store.canal_eventos import RegistroCanal
from asistente.store.models import CanalEvento, CanalVinculo
from test_api import construir_app, llm, sesiones  # noqa: F401
from test_sesion_compartida import SESION, TA, _aviso, _numero, _webhook, mundo  # noqa: F401

CLAVE = b"k" * 32


@pytest.fixture
async def reg(mundo):
    mundo.svc.canal_eventos = RegistroCanal(mundo.sesiones, CLAVE)
    mundo.svc.sesiones = mundo.sesiones
    return mundo


async def _msg(m, t: str, wa: str, tipo: str = "texto") -> str:
    mid = "w" + uuid.uuid4().hex
    await enrutar(m.svc, SESION, m.salida, Entrante(id=mid, contacto=wa, tipo=tipo, texto=t))
    return mid


async def _filas(m, wa: str) -> list[CanalEvento]:
    async with m.sesiones() as s:
        return list((await s.execute(select(CanalEvento).where(
            CanalEvento.contacto_hmac == m.svc.canal_eventos.huella(wa)).order_by(CanalEvento.id))).scalars())


async def _entrada(m, mid: str) -> CanalEvento:
    async with m.sesiones() as s:
        return (await s.execute(select(CanalEvento).where(
            CanalEvento.mensaje_id == mid, CanalEvento.direccion == "entrada"))).scalar_one()


# --- entradas: desenlace y motivo ---

async def test_mensaje_normal_entrada_procesada_y_salidas_atadas(reg):
    wa = _numero()
    await _vincular_b(reg, wa)  # una hora sin hablar: hay acuse
    reg.llm.usar(texto("Respuesta de B"))
    mid = await _msg(reg, "hola", wa)
    e = await _entrada(reg, mid)
    assert (e.sesion_id, e.sistema_id, e.tipo, e.medio, e.resultado, e.motivo) == (
        SESION, "mock-b", "mensaje", "texto", "procesado", None)
    assert e.contacto_ult4 == wa[-4:] and e.contacto_hmac != wa and e.request_id
    assert e.detalle["largo"] == 4 and "duracion_ms" in e.detalle
    salidas = [f for f in await _filas(reg, wa) if f.respuesta_a == mid]
    assert [(f.tipo, f.resultado, f.sistema_id) for f in salidas] == [
        ("acuse", "enviado", "mock-b"), ("respuesta", "enviado", "mock-b")]
    assert all(f.request_id == e.request_id for f in salidas)


async def test_numero_sin_vinculo(reg):
    wa = _numero()
    mid = await _msg(reg, "hola", wa)
    e = await _entrada(reg, mid)
    assert (e.sistema_id, e.resultado, e.motivo) == (None, "descartado", "sin_vinculo")


async def test_vincular_prefijo_desconocido_no_guarda_el_codigo(reg):
    wa = _numero()
    mid = await _msg(reg, "VINCULAR XYZ-SECRETO99", wa)
    e = await _entrada(reg, mid)
    assert (e.tipo, e.sistema_id, e.resultado, e.motivo) == ("vincular", None, "descartado", "prefijo_desconocido")
    async with reg.sesiones() as s:
        fila = (await s.execute(select(CanalEvento).where(CanalEvento.id == e.id))).scalar_one()
    assert "SECRETO99" not in json.dumps({c.name: str(getattr(fila, c.name)) for c in CanalEvento.__table__.columns})


async def test_vincular_codigo_invalido_y_valido(reg):
    wa = _numero()
    e = await _entrada(reg, await _msg(reg, "VINCULAR PAT-MALO0000", wa))
    assert (e.sistema_id, e.resultado, e.motivo, e.codigo) == ("mock-b", "descartado", "codigo_invalido", "404")
    mid = await _msg(reg, "VINCULAR PAT-BBBB3333", wa)
    e = await _entrada(reg, mid)
    assert (e.sistema_id, e.resultado, e.motivo) == ("mock-b", "procesado", None)
    assert [f.tipo for f in await _filas(reg, wa) if f.respuesta_a == mid] == ["vinculado"]


async def test_cambiar_es_de_la_sesion(reg):
    wa = _numero()
    await _msg(reg, "VINCULAR FST-AAAA2222", wa)
    await _msg(reg, "VINCULAR PAT-BBBB3333", wa)
    mid = await _msg(reg, "CAMBIAR FST", wa)
    e = await _entrada(reg, mid)
    assert (e.tipo, e.sistema_id, e.resultado) == ("cambiar", None, "procesado")
    (s,) = [f for f in await _filas(reg, wa) if f.respuesta_a == mid]
    assert (s.tipo, s.sistema_id, s.sesion_id) == ("cambiar", None, SESION)


@pytest.mark.parametrize(("respuesta", "motivo", "resultado"), [
    (httpx.Response(403), "token_403", "error"), (httpx.Response(404), "token_404", "descartado"),
    (httpx.TimeoutException("lento"), "token_timeout", "error")])
async def test_token_del_sistema_rechazado(reg, respuesta, motivo, resultado):
    wa = _numero()
    await _vincular_b(reg, wa)
    previo = reg.svc.http

    def sistema(req: httpx.Request) -> httpx.Response:
        if isinstance(respuesta, Exception):
            raise respuesta
        return respuesta

    reg.svc.http = httpx.AsyncClient(transport=httpx.MockTransport(sistema))
    try:
        e = await _entrada(reg, await _msg(reg, "hola", wa))
    finally:
        reg.svc.http = previo
    assert (e.sistema_id, e.resultado, e.motivo) == ("mock-b", resultado, motivo)


async def test_turno_que_falla_queda_como_error_con_el_fallo_enviado(reg, monkeypatch):
    wa = _numero()
    await _vincular_b(reg, wa)

    def sin_llm(sistema):
        raise LLMNoConfigurado("x")

    monkeypatch.setattr(reg.svc, "llm_para", sin_llm)
    mid = await _msg(reg, "hola", wa)  # «No pude responder»
    e = await _entrada(reg, mid)
    assert (e.resultado, e.motivo) == ("error", "llm_no_configurado")
    assert "fallo" in [f.tipo for f in await _filas(reg, wa) if f.respuesta_a == mid]


async def test_envio_que_falla_se_registra(reg):
    wa = _numero()
    await _vincular_b(reg, wa)

    class Caida:
        tiene_botones = False

        async def enviar_texto(self, contacto, t):
            raise ErrorCanal("caído", estado=500)

    mid = "w" + uuid.uuid4().hex
    reg.llm.usar(texto("x"))
    await enrutar(reg.svc, SESION, Caida(), Entrante(id=mid, contacto=wa, tipo="texto", texto="hola"))
    e = await _entrada(reg, mid)
    assert (e.resultado, e.motivo, e.codigo) == ("error", "error_envio", "500")
    (s,) = [f for f in await _filas(reg, wa) if f.respuesta_a == mid]
    assert (s.tipo, s.resultado, s.codigo) == ("acuse", "incierto", "500")


async def test_sin_instrumentar_queda_sin_respuesta_y_excepcion_es_error(reg, monkeypatch):
    wa = _numero()
    await _vincular_b(reg, wa)

    async def mudo(svc, sid, canal, m):
        return None

    monkeypatch.setattr("asistente.api.canal_flujo._turno", mudo)
    e = await _entrada(reg, await _msg(reg, "hola", wa))
    assert (e.resultado, e.motivo) == ("sin_respuesta", "desconocido")

    async def roto(svc, sid, canal, m):
        raise RuntimeError("x")

    monkeypatch.setattr("asistente.api.canal_flujo._turno", roto)
    e = await _entrada(reg, await _msg(reg, "hola", wa))
    assert (e.resultado, e.motivo) == ("error", "error_inesperado")


async def test_sesion_de_un_solo_miembro_el_descarte_queda_con_el_sistema(reg):
    """Con un solo miembro habilitado el destino se fija al empezar: el descarte aparece en el registro del sistema."""
    reg.registrar(b_canal={})
    wa = _numero()
    e = await _entrada(reg, await _msg(reg, "hola", wa))
    assert (e.sesion_id, e.sistema_id, e.motivo) == (SESION, "mock-a", "sin_vinculo")


async def test_meta_registra_con_la_sesion_igual_al_sistema(reg):
    """`procesar` directo (Meta): la sesión es el propio sistema."""
    wa = _numero()
    mid = "w" + uuid.uuid4().hex
    await procesar(reg.svc, "mock-a", reg.salida, Entrante(id=mid, contacto=wa, tipo="texto", texto="hola"))
    e = await _entrada(reg, mid)
    assert (e.sesion_id, e.sistema_id, e.motivo) == ("mock-a", "mock-a", "sin_vinculo")


def test_motivo_desconocido_es_otro():
    assert motivo_valido("inventado") == "otro" and motivo_valido(Motivo.CUOTA) == "cuota"


# --- webhook ---

async def test_webhook_cuenta_reenvios_y_firmas_invalidas(reg, monkeypatch):
    async def nada(*a, **k):
        return None

    monkeypatch.setattr("asistente.api.canal.enrutar", nada)
    wa = _numero()
    cuerpo, firma = _webhook(wa)
    mid = json.loads(cuerpo)["data"]["id"]
    await reg.svc.canal_eventos.abrir_entrada(SESION, mid, wa, "mensaje", "texto")  # lo que haría `enrutar`
    ruta = f"/canal/sesion/{SESION}/webhook"
    for _ in range(2):  # el original y un reenvío
        assert (await reg.api.post(ruta, content=cuerpo, headers=firma)).status_code == 200
    assert (await _entrada(reg, mid)).reenvios == 1
    antes = (await reg.svc.canal_eventos.resumen(sesion=SESION, sistema=None))["firmas_invalidas"]
    r = await reg.api.post(ruta, content=cuerpo, headers={"X-OpenWA-Signature": "sha256=00"})
    assert r.status_code == 403
    assert (await reg.svc.canal_eventos.resumen(sesion=SESION, sistema=None))["firmas_invalidas"] == antes + 1


# --- avisos ---

async def _vincular_b(m, wa, sid: str = "mock-b", hace=timedelta(hours=1)):
    """Vínculo directo en la BD (sin VINCULAR: el cupo global de vincular por minuto es de la sesión y lo comparten
    todos los tests). `hace`: tiempo sin uso; con una hora no hay conversación activa (acuse, el aviso no espera)."""
    await m.svc.canal_vinculos.guardar(sid, wa)
    await m.svc.canal_vinculos.identificar(sid, wa, m.usuario)
    m.vinculados[(sid, wa)] = m.usuario
    async with m.sesiones.begin() as s:
        await s.execute(update(CanalVinculo).where(CanalVinculo.contacto == wa, CanalVinculo.sistema_id == sid)
                        .values(ultimo_uso=datetime.now(UTC) - hace))


async def test_aviso_enviado_queda_en_el_registro(reg):
    reg.registrar(avisos=True)
    wa = _numero()
    await _vincular_b(reg, wa)
    c = await _aviso(reg, "mock-b", wa)
    assert await procesar_uno(reg.svc, lambda svc, sid: reg.salida) is True
    a = await reg.svc.avisos.obtener("mock-b", c["id_evento"])
    (s,) = [f for f in await _filas(reg, wa) if f.aviso_id == a.id]
    assert (s.tipo, s.resultado, s.sistema_id, s.sesion_id, s.respuesta_a) == ("aviso", "enviado", "mock-b", SESION, None)


async def test_aviso_en_espera_guarda_el_motivo(reg):
    reg.registrar(avisos=True)
    wa = _numero()
    await _vincular_b(reg, wa)
    await _vincular_b(reg, wa, "mock-a", timedelta(0))  # activo A, usado ahora: el aviso de B espera
    c = await _aviso(reg, "mock-b", wa)
    assert await procesar_uno(reg.svc, lambda svc, sid: reg.salida) is False
    a = await reg.svc.avisos.obtener("mock-b", c["id_evento"])
    assert (a.estado, a.motivo_espera) == ("pendiente", "conversando")
    vista = await admin.avisos_canal(sesion=None, sistema="mock-b", estado="pendiente", numero=wa[-4:],
                                     antes_id=None, limite=50, svc=reg.svc)
    (v,) = [x for x in vista["avisos"] if x["id_evento"] == c["id_evento"]]
    assert v["espera"]["estado"] == "en_espera" and v["espera"]["motivo"] == "conversando"
    assert v["numero"] == "•••" + wa[-4:] and "texto" not in v


async def test_aviso_fallido_se_reintenta_con_motivo(reg):
    reg.registrar(avisos=True)
    wa = _numero()
    await _vincular_b(reg, wa)

    class Rechaza:
        tiene_botones = False

        async def enviar_texto(self, contacto, t):
            raise ErrorCanal("no", estado=400, no_enviado=True)

    c = await _aviso(reg, "mock-b", wa)
    assert await procesar_uno(reg.svc, lambda svc, sid: Rechaza()) is True
    a = await reg.svc.avisos.obtener("mock-b", c["id_evento"])
    assert (a.estado, a.motivo_espera, a.error) == ("pendiente", "reintento", "no_enviado:400")
    (s,) = [f for f in await _filas(reg, wa) if f.aviso_id == a.id]
    assert (s.resultado, s.codigo) == ("fallido", "400")


async def test_aviso_rechazado_al_recibirlo(reg):
    reg.registrar(avisos=True)
    wa = _numero()  # sin vínculo: 422 destinatario_invalido
    cuerpo = {"id_evento": "ev:" + uuid.uuid4().hex[:12], "tipo": "refacturacion_pendiente",
              "destinatario": {"usuario_ref": reg.usuario, "wa_id": wa}, "texto": "hola", "contexto": {"ref": "F-1"},
              "adjunto": None}
    r = await reg.api.post("/sistemas/mock-b/avisos", content=json.dumps(cuerpo), headers={"Authorization": f"Bearer {TA}"})
    assert r.status_code == 422
    (s,) = await _filas(reg, wa)
    assert (s.tipo, s.resultado, s.motivo, s.codigo, s.sistema_id) == (
        "aviso", "rechazado", "destinatario_invalido", "422", "mock-b")
    assert s.detalle == {"id_evento": cuerpo["id_evento"], "tipo_aviso": "refacturacion_pendiente"}


# --- panel ---

async def test_panel_sesion_entera_o_un_sistema_y_numero(reg):
    wa = _numero()
    await _msg(reg, "hola", wa)  # sin vínculo: de la sesión
    await _vincular_b(reg, wa)
    reg.llm.usar(texto("ok"))
    await _msg(reg, "hola", wa)  # de mock-b

    async def ver(**k):
        base = {"sesion": None, "sistema": None, "numero": wa[-4:], "direccion": None, "tipo": None, "resultado": None,
                "desde": None, "hasta": None, "antes_id": None, "limite": 50}
        return (await admin.registro_canal(**{**base, **k}, svc=reg.svc))["eventos"]

    entera = await ver(sesion=SESION)
    assert {e["sistema"] for e in entera} >= {None, "mock-b"}
    solo_b = await ver(sistema="mock-b")
    assert solo_b and all(e["sistema"] == "mock-b" for e in solo_b)  # lo de la sesión solo en la vista entera
    assert all(e["numero"] == "•••" + wa[-4:] for e in entera)
    assert len(await ver(sesion=SESION, numero=wa)) == len(entera)  # número completo: por HMAC
    assert await ver(sesion=SESION, numero="0" * 12) == []
    assert {e["direccion"] for e in await ver(sesion=SESION, direccion="salida")} == {"salida"}
    paginado = await ver(sesion=SESION, limite=1)
    assert len(paginado) == 1

    sesiones = (await admin.sesiones_canal(svc=reg.svc))["sesiones"]
    (ses,) = [s for s in sesiones if s["id"] == SESION]
    assert ses["compartida"] and ses["nombre"] == "Sesión s1" and "rol" not in ses["miembros"][0]
    assert [(m["id"], m["habilitado"]) for m in ses["miembros"]] == [("mock-a", True), ("mock-b", True)]
    r = await admin.resumen_canal(sesion=SESION, sistema=None, svc=reg.svc)
    assert r["entradas_descartadas"] >= 1 and r["ultima_entrada"] is not None


def test_el_operador_ve_indicadores_y_no_el_registro():
    assert "canal.leer" in admin.PERMISOS["admin"] and "canal.leer" not in admin.PERMISOS["operador"]
    assert "metricas.leer" in admin.PERMISOS["operador"]


async def test_purga_a_14_dias(reg):
    wa = _numero()
    mid = await _msg(reg, "hola", wa)
    async with reg.sesiones.begin() as s:
        await s.execute(update(CanalEvento).where(CanalEvento.mensaje_id == mid)
                        .values(creado_en=datetime.now(UTC) - timedelta(days=15)))
    await reg.svc.canal_eventos.purgar_sesion(SESION, 30)
    assert await _filas(reg, wa) == []
