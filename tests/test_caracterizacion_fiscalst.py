# ruff: noqa: F811  (se reutilizan fixtures de test_api.py por importación)
"""Caracterización de fiscalST (`whatsapp/openwa-sesion-entidad-plan.md`, pruebas 1–6).

Fija, con literales, lo que hoy hace el canal de fiscalST de punta a punta: entra por `/canal/fiscalst/webhook` con un
`CanalOpenWA` real, el anfitrión y OpenWA son un transporte que anota cada llamada. Se escribió en verde ANTES de
convertir la sesión en entidad (con `SESION = "fiscalst"` y fiscalST dueño de su sesión propia); después del cambio solo
cambiaron `registrar` (cómo se arma el registro) y las claves de la sesión (`SESION`: `fiscalst` → `principal`).
`conv_id` y el `sistema_id` de un descarte siguen en `fiscalst`."""

import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select, update

from asistente.api import avisos_flujo, canal_flujo
from asistente.api.avisos_flujo import procesar_uno
from asistente.config import Settings
from asistente.core.llm.falso import texto
from asistente.core.prompts import Prompts
from asistente.limits import LimitesPostgres
from asistente.main import create_app
from asistente.servicios import Servicios
from asistente.sistemas.auth import Autenticador
from asistente.sistemas.conector_http import ConectorHttp
from asistente.sistemas.manifiesto import CacheManifiestos
from asistente.sistemas.registro import EntradaRegistro, RegistroSistemas, desde_yaml
from asistente.store.acciones import AccionesSql
from asistente.store.auditoria import AuditoriaSql
from asistente.store.avisos import AvisosSql
from asistente.store.canal import MensajesCanal, VinculosCanal
from asistente.store.canal_eventos import RegistroCanal
from asistente.store.models import (
    Accion,
    Aviso,
    CanalEvento,
    CanalFirmaInvalida,
    CanalMensaje,
    ContadorUso,
    Conversacion,
)
from asistente.store.repo import Repo
from conftest import cargar_mock, entorno, entrada_sistema, firmar, sesion_en_memoria
from test_api import URL, llm, sesiones  # noqa: F401  (fixtures por importación)

pytestmark = pytest.mark.skipif(not URL, reason="sin ASISTENTE_DATABASE_URL")

# --- literales fijos (no se recalculan con el código bajo prueba) ---
SISTEMA = "fiscalst"
SESION = "principal"  # clave de la sesión: dedup, cupos, candado, canal_eventos.sesion_id, firmas (antes `fiscalst`)
WS = "secreto-del-webhook-de-fiscalst"
TC, TA = "token-canal-fiscalst", "token-avisos-fiscalst"
USUARIO = "ana-fst"
OWA_SEND = "/api/sessions/s1/messages/send-text"
# sha256(f"{SESION}:{numero}")[:32]
REF = {
    ("fiscalst", "59891000101"): "7cf82a69846576b01ab9cb52832c6527",
    ("principal", "59891000101"): "1475e3b122eee73742fdcc010168e537",
}
# uuid5(_NS, f"fiscalst:{USUARIO}:{numero}"): la conversación es del sistema destino, no de la sesión
CONV = {
    "59891000101": uuid.UUID("dbdeee7f-0694-52f7-b8b2-a8f3a16f2380"),
    "59891000301": uuid.UUID("dd06d31e-bdae-57ed-8d73-97968370df78"),
}
CLAVE_EVENTOS = b"k" * 32


def registrar(svc: Servicios, *, avisos: dict | None = None) -> None:
    """Como quedó después de migrar: fiscalST, único miembro (prefijo FST) de la sesión `principal`, que conserva
    `/canal/fiscalst/webhook` como ruta heredada."""
    canal = {"proveedor": "openwa", "sesion": SESION, "prefijo": "FST", "acciones": ["agregar_nota"]}
    cfg, sec = desde_yaml(entrada_sistema(
        SISTEMA, nombre="fiscalST", acciones_habilitadas=["agregar_nota"], canal_mensajeria=canal,
        limites={"mensajes_por_usuario_min": 1000, "mensajes_por_usuario_dia": 1000},
        **({"avisos": {"habilitado": True, **avisos}} if avisos is not None else {})), entorno(SISTEMA))
    sec |= {"token_canal": TC, "token_avisos": TA}
    svc.registro.aplicar([EntradaRegistro(SISTEMA, cfg, sec)], [sesion_en_memoria(
        SESION, nombre="WhatsApp principal", api_key="clave-api-openwa", webhook_secret=WS, ruta_heredada=SISTEMA)])


class Mundo:
    def __init__(self, api: httpx.AsyncClient, svc: Servicios, sesiones, llm):
        self.api, self.svc, self.sesiones, self.llm = api, svc, sesiones, llm
        self.llamadas: list[tuple[str, str, str]] = []  # (host, método, ruta)
        self.enviados: list[tuple[str, str]] = []  # (chatId, texto) que salieron por OpenWA
        self.vinculados: dict[str, str] = {}  # wa_id → usuario, del lado del anfitrión
        self.codigos = {"FST-AAAA2222", "AAAA2222"}
        self.candados: list[tuple[str, str]] = []

    async def webhook(self, contacto: str, t: str = "hola", *, mid: str | None = None, ruta: str = "/canal/fiscalst/webhook",
                      secreto: str = WS) -> httpx.Response:
        d = {"id": mid or "3EB0" + uuid.uuid4().hex[:12].upper(), "chatId": f"{contacto}@c.us", "from": f"{contacto}@c.us",
             "body": t, "type": "text", "fromMe": False, "isGroup": False}
        cuerpo = json.dumps({"event": "message.received", "sessionId": "s1", "data": d}).encode()
        firma = "sha256=" + hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()
        return await self.api.post(ruta, content=cuerpo, headers={"X-OpenWA-Signature": firma})

    async def vincular_directo(self, wa: str) -> None:
        """Un vínculo ya existente, como lo dejó el código viejo."""
        self.vinculados[wa] = USUARIO
        await self.svc.canal_vinculos.guardar(SISTEMA, wa)
        await self.svc.canal_vinculos.identificar(SISTEMA, wa, USUARIO)

    def textos(self) -> list[str]:
        return [t for _, t in self.enviados]


@pytest.fixture
async def mundo(tmp_path, sesiones, llm, monkeypatch):
    monkeypatch.setenv("ASISTENTE_ENTORNO", "prod")  # sin la marca [DEV]: los textos son literales
    mock = cargar_mock(monkeypatch, SISTEMA)  # manifiesto real (agregar_nota es escritura)
    m: Mundo

    async def transporte(req: httpx.Request) -> httpx.Response:
        host, ruta = req.url.host, req.url.path
        m.llamadas.append((host, req.method, ruta))
        if host == "openwa":
            assert req.headers["X-API-Key"] == "clave-api-openwa"
            c = json.loads(req.content)
            m.enviados.append((c["chatId"], c["text"]))
            return httpx.Response(200, json={"messageId": f"true_{c['chatId']}_{uuid.uuid4().hex[:10]}"})
        assert host == SISTEMA, host
        if ruta.startswith("/asistente/canal/"):
            assert req.headers["Authorization"] == f"Bearer {TC}"
            c = json.loads(req.content)
            if ruta.endswith("/vincular"):
                if c["codigo"] not in m.codigos:
                    return httpx.Response(404)
                m.vinculados[c["wa_id"]] = USUARIO
                return httpx.Response(200, json={"ok": True, "nombre": "Ana"})
            sub = m.vinculados.get(c["wa_id"])
            if sub is None:
                return httpx.Response(404)
            if "confirmacion" in c:
                return httpx.Response(200, json={"token": firmar(
                    SISTEMA, sub, canal="whatsapp", scope="asistente:escritura", exp=int(time.time()) + 30,
                    act="agregar_nota", ph=c["huella"], cid=c["confirmacion"])})
            return httpx.Response(200, json={"token": firmar(SISTEMA, sub, canal="whatsapp")})
        if req.method == "POST" and ruta == "/asistente/tools/agregar_nota":
            assert req.headers["Idempotency-Key"]
            return httpx.Response(200, json={"ok": True, "datos": {"mensaje": "Nota agregada."}, "fuente": "notas"})
        return await httpx.ASGITransport(app=mock.app).handle_async_request(req)  # manifiesto

    http = httpx.AsyncClient(transport=httpx.MockTransport(transporte), follow_redirects=False)
    (tmp_path / "base.md").write_text("Reglas base.", encoding="utf-8")
    registro = RegistroSistemas()
    manifiestos = CacheManifiestos(registro, http)
    svc = Servicios(
        settings=Settings(database_url=URL), registro=registro, autenticador=Autenticador(registro),
        manifiestos=manifiestos, conector=ConectorHttp(registro, manifiestos, http), repo=Repo(sesiones),
        limites=LimitesPostgres(sesiones), auditoria=AuditoriaSql(sesiones), prompts=Prompts(tmp_path),
        llm_para=lambda s: (llm, "modelo-test"), sesiones=sesiones, acciones=AccionesSql(sesiones),
        canal_mensajes=MensajesCanal(sesiones), canal_vinculos=VinculosCanal(sesiones), avisos=AvisosSql(sesiones),
        canal_eventos=RegistroCanal(sesiones, CLAVE_EVENTOS), http=http)
    registrar(svc)
    async with sesiones.begin() as s:  # lo de corridas anteriores de este archivo no es de este mundo
        await s.execute(delete(Aviso).where(Aviso.sistema_id == SISTEMA))

    monkeypatch.setattr(canal_flujo.random, "uniform", lambda a, b: 0)
    original = canal_flujo.candado

    def candado(clave: str, contacto: str):
        m.candados.append((clave, contacto))
        return original(clave, contacto)

    monkeypatch.setattr(canal_flujo, "candado", candado)
    monkeypatch.setattr(avisos_flujo, "candado", candado)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://asistente") as api:
        m = Mundo(api, svc, sesiones, llm)
        yield m


async def _eventos(m: Mundo, wa: str) -> list[CanalEvento]:
    async with m.sesiones() as s:
        return list((await s.execute(select(CanalEvento).where(
            CanalEvento.contacto_hmac == m.svc.canal_eventos.huella(wa)).order_by(CanalEvento.id))).scalars())


# --- 1. claves ---

async def test_1_claves_de_la_sesion(mundo):
    wa, sin_vinculo = "59891000101", "59891000102"
    await mundo.vincular_directo(wa)
    mundo.llm.usar(texto("Tenés 3 facturas."))
    mid = "3EB0CARACT0101"
    assert (await mundo.webhook(wa, "¿cuántas facturas?", mid=mid)).status_code == 200
    assert mundo.textos()[-1] == "Tenés 3 facturas."

    async with mundo.sesiones() as s:
        entrada = await s.get(CanalMensaje, (SESION, mid))
        cupos = set((await s.execute(select(ContadorUso.usuario_ref, ContadorUso.ventana).where(
            ContadorUso.sistema_id == SESION, ContadorUso.usuario_ref.like("entrada\x1f%")))).all())
        conv = await s.get(Conversacion, CONV[wa])
    assert entrada is not None and entrada.direccion == "entrada" and entrada.contacto == wa
    assert {("entrada\x1f" + REF[(SESION, wa)], "min"), ("entrada\x1f" + REF[(SESION, wa)], "dia"),
            ("entrada\x1f*", "min"), ("entrada\x1f*", "dia")} <= cupos
    assert (SESION, wa) in mundo.candados
    assert conv is not None and (conv.sistema_id, conv.usuario_ref) == (SISTEMA, USUARIO)

    e = [f for f in await _eventos(mundo, wa) if f.direccion == "entrada"][-1]
    assert (e.sesion_id, e.sistema_id, e.resultado) == (SESION, SISTEMA, "procesado")

    assert (await mundo.webhook(sin_vinculo, "hola")).status_code == 200
    (d,) = await _eventos(mundo, sin_vinculo)
    assert (d.sesion_id, d.sistema_id, d.resultado, d.motivo) == (SESION, SISTEMA, "descartado", "sin_vinculo")


# --- 2. llamadas HTTP ---

async def test_2_llamadas_de_un_mensaje(mundo):
    wa = "59891000201"
    await mundo.vincular_directo(wa)
    mundo.llm.usar(texto("Respuesta de fiscalST"))
    await mundo.webhook(wa, "hola")
    assert mundo.llamadas == [
        ("fiscalst", "POST", "/asistente/canal/token"),
        ("fiscalst", "GET", "/asistente/tools"),
        ("openwa", "POST", OWA_SEND),
    ]
    assert mundo.enviados == [(f"{wa}@c.us", "Respuesta de fiscalST")]  # vínculo recién usado: sin acuse


@pytest.mark.parametrize(("wa", "codigo"), [("59891000202", "FST-AAAA2222"), ("59891000203", "AAAA2222")])
async def test_2_llamadas_de_vincular_con_y_sin_prefijo(mundo, wa, codigo):
    await mundo.webhook(wa, f"VINCULAR {codigo}")
    assert mundo.llamadas == [
        ("fiscalst", "POST", "/asistente/canal/vincular"),
        ("fiscalst", "POST", "/asistente/canal/token"),
        ("openwa", "POST", OWA_SEND),
    ]
    assert mundo.enviados == [(f"{wa}@c.us", "Listo, Ana: tu número quedó vinculado. Escribime lo que necesites.")]
    assert await mundo.svc.canal_vinculos.activo(SISTEMA, wa)


# --- 3. acción pendiente sembrada con las claves del código viejo ---

async def test_3_confirmar_con_1_una_accion_sembrada(mundo):
    wa = "59891000301"
    await mundo.vincular_directo(wa)
    accion_id = uuid.uuid4()
    async with mundo.sesiones.begin() as s:
        s.add(Accion(id=accion_id, sistema_id=SISTEMA, usuario_ref=USUARIO, conversacion_id=CONV[wa],
                     tool="agregar_nota", parametros={"establecimiento_id": "1", "texto": "Helada"},
                     huella="huella-sembrada", resumen="Agregar nota «Helada»", lineas=[], estado="pendiente",
                     expira=datetime.now(UTC) + timedelta(minutes=5)))
    await mundo.webhook(wa, "1")
    assert mundo.llamadas == [
        ("fiscalst", "POST", "/asistente/canal/token"),
        ("fiscalst", "POST", "/asistente/canal/token"),  # token de escritura atado a la acción
        ("fiscalst", "GET", "/asistente/tools"),
        ("fiscalst", "POST", "/asistente/tools/agregar_nota"),
        ("openwa", "POST", OWA_SEND),
    ]
    assert mundo.textos() == ["Nota agregada."]
    async with mundo.sesiones() as s:
        assert (await s.get(Accion, accion_id)).estado == "ejecutada"


# --- 4. reenvío de una entrada sembrada ---

async def test_4_reenvio_de_una_entrada_sembrada(mundo):
    wa, mid = "59891000401", "3EB0SEMBRADA0401"
    await mundo.vincular_directo(wa)
    async with mundo.sesiones.begin() as s:  # con la clave de la sesión (la migración mueve las de `fiscalst`: 7b)
        s.add(CanalMensaje(sistema_id=SESION, id=mid, contacto=wa, direccion="entrada", tipo="texto"))
    assert (await mundo.webhook(wa, "hola", mid=mid)).status_code == 200
    assert mundo.llamadas == [] and mundo.enviados == []
    assert await _eventos(mundo, wa) == []  # un reenvío no abre fila de entrada


# --- 5. avisos: espaciado y topes ---

async def _aviso(mundo, wa: str) -> str:
    c = {"id_evento": "ev:" + uuid.uuid4().hex[:12], "tipo": "refacturacion_pendiente",
         "destinatario": {"usuario_ref": USUARIO, "wa_id": wa}, "texto": "Factura pendiente", "contexto": {"ref": "F-1"},
         "adjunto": None}
    r = await mundo.api.post(f"/sistemas/{SISTEMA}/avisos", content=json.dumps(c), headers={"Authorization": f"Bearer {TA}"})
    assert r.status_code == 202, r.text
    return c["id_evento"]


async def test_5_aviso_sale_con_espaciado_y_topes(mundo, monkeypatch):
    wa = "59891000501"
    monkeypatch.setattr(avisos_flujo.random, "uniform", lambda a, b: a)  # pausa real (el fixture la anula)
    registrar(mundo.svc, avisos={"pausa_min_s": 60, "pausa_max_s": 60})
    await mundo.vincular_directo(wa)
    primero = await _aviso(mundo, wa)
    assert await procesar_uno(mundo.svc) is True
    assert (await mundo.svc.avisos.obtener(SISTEMA, primero)).estado == "enviado"
    assert mundo.enviados == [(f"{wa}@c.us", "Factura pendiente")] and (SESION, wa) in mundo.candados

    segundo = await _aviso(mundo, wa)  # espaciado: 60 s desde el último envío del sistema
    assert await procesar_uno(mundo.svc) is False
    assert (await mundo.svc.avisos.obtener(SISTEMA, segundo)).estado == "pendiente"

    registrar(mundo.svc, avisos={"pausa_min_s": 0, "pausa_max_s": 0, "tope_diario_numero": 1})
    assert await procesar_uno(mundo.svc) is False
    f = await mundo.svc.avisos.obtener(SISTEMA, segundo)
    assert (f.estado, f.motivo_espera) == ("pendiente", "tope_numero") and len(mundo.enviados) == 1

    registrar(mundo.svc, avisos={"pausa_min_s": 0, "pausa_max_s": 0, "tope_diario_sistema": 1})
    async with mundo.sesiones.begin() as s:  # el diferido vuelve a ser candidato ya
        await s.execute(update(Aviso).where(Aviso.sistema_id == SISTEMA, Aviso.estado == "pendiente")
                        .values(proximo_intento=datetime.now(UTC)))
    assert await procesar_uno(mundo.svc) is False
    f = await mundo.svc.avisos.obtener(SISTEMA, segundo)
    assert (f.estado, f.motivo_espera) == ("pendiente", "tope_sistema") and len(mundo.enviados) == 1


# --- 6. firma del webhook ---

async def test_6_webhook_acepta_la_firma_del_mismo_secreto(mundo):
    wa = "59891000601"
    assert (await mundo.webhook(wa, "hola")).status_code == 200
    assert (await mundo.webhook(wa, "hola", secreto="otro-secreto-cualquiera")).status_code == 403
    async with mundo.sesiones() as s:
        n = (await s.execute(select(CanalFirmaInvalida.n).where(CanalFirmaInvalida.sistema_id == SESION))).scalars().all()
    assert sum(n) >= 1
