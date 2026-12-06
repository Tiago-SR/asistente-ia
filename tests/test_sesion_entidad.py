# ruff: noqa: F811  (se reutilizan fixtures por importación)
"""Sesión de mensajería como entidad propia (`whatsapp/openwa-sesion-entidad-plan.md`): registro, canal, enrutado y
avisos (pruebas 11–15, 20, 21, 26) y escrituras y API de admin (16–19, 22–25, 27, 28)."""

import asyncio
import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select, update

from asistente.api import admin, avisos_flujo, canal_flujo
from asistente.api.avisos_flujo import procesar_uno
from asistente.api.canal import canal_de
from asistente.sistemas import escritura, escritura_sesion, registro_bd
from asistente.sistemas.cifrado import Cifrador
from asistente.sistemas.escritura import ErrorEscritura
from asistente.sistemas.registro import EntradaRegistro
from asistente.sistemas.registro_bd import FuenteBD
from asistente.store.admin import AdminSql
from asistente.store.avisos import AvisosSql
from asistente.store.canal import MensajesCanal, VinculosCanal
from asistente.store.canal_eventos import RegistroCanal
from asistente.store.models import (
    AdminAuditoria,
    AdminSesion,
    AdminUsuario,
    Aviso,
    CanalEvento,
    CanalSesion,
    CanalSesionSecreto,
    CanalVinculo,
    ContadorUso,
    RegistroVersion,
    SistemaRegistro,
    SistemaSecreto,
)
from conftest import sesion_en_memoria
from test_api import construir_app, llm, sesiones  # noqa: F401
from test_sesion_compartida import (  # noqa: F401
    SESION,
    TA,
    WS,
    _aviso,
    _canal,
    _entrada,
    _numero,
    _registro,
    _webhook,
    mundo,
)

AV = {"habilitado": True, "pausa_min_s": 0, "pausa_max_s": 0}


@pytest.fixture
def ent(mundo, monkeypatch):
    """El mundo de `test_sesion_compartida` con registro del canal y los candados anotados."""
    mundo.svc.canal_eventos = RegistroCanal(mundo.sesiones, b"k" * 32)
    mundo.svc.sesiones = mundo.sesiones
    mundo.candados = []
    original = canal_flujo.candado

    def candado(clave, contacto):
        mundo.candados.append((clave, contacto))
        return original(clave, contacto)

    monkeypatch.setattr(canal_flujo, "candado", candado)
    monkeypatch.setattr(avisos_flujo, "candado", candado)
    return mundo


def _ref(sesion: str, wa: str) -> str:
    return hashlib.sha256(f"{sesion}:{wa}".encode()).hexdigest()[:32]


async def _cupos(m, wa: str) -> set[tuple[str, str]]:
    async with m.sesiones() as s:
        return set((await s.execute(select(ContadorUso.sistema_id, ContadorUso.usuario_ref).where(
            ContadorUso.usuario_ref.like(f"%{_ref(SESION, wa)}")))).all())


async def _eventos(m, wa: str) -> list[CanalEvento]:
    async with m.sesiones() as s:
        return list((await s.execute(select(CanalEvento).where(
            CanalEvento.contacto_hmac == m.svc.canal_eventos.huella(wa)).order_by(CanalEvento.id))).scalars())


def _solo_si_hay_canal(m):
    """`canal_para` del worker: el canal real decide si la sesión puede enviar; el envío va a la salida falsa."""
    return lambda svc, sid: m.salida if canal_de(svc, sid) is not None else None


# --- 11. un miembro: claves de la sesión, y no cambian al sumar otro ---

async def test_11_claves_de_la_sesion_con_uno_y_con_dos_miembros(ent):
    for b_canal in ({}, None):  # primero solo mock-a; después también mock-b
        ent.registrar(b_canal=b_canal, avisos=True)
        wa = _numero()
        await ent.msg("VINCULAR FST-AAAA2222", wa)
        assert (SESION, wa) in ent.candados
        assert {("s1", "entrada\x1f" + _ref(SESION, wa)), ("s1", "vincular\x1f" + _ref(SESION, wa))} <= await _cupos(ent, wa)
        (e,) = [f for f in await _eventos(ent, wa) if f.direccion == "entrada"]
        assert (e.sesion_id, e.sistema_id) == (SESION, "mock-a")
        ent.candados.clear()
        await _aviso(ent, "mock-a", wa)
        assert await procesar_uno(ent.svc, _solo_si_hay_canal(ent)) is True
        assert ent.candados == [(SESION, wa)]  # el mismo candado que el turno


# --- 12. VINCULAR ---

async def test_12_vincular_con_un_miembro_sin_prefijo_va_a_el(ent):
    ent.registrar(b_canal={})
    await ent.msg("VINCULAR AAAA2222", _numero())
    assert ent.llamadas == [("mock-a", "/asistente/canal/vincular")]  # el anfitrión decide (404: código inválido)


async def test_12_prefijo_de_un_miembro_deshabilitado_o_de_otra_sesion_es_silencio(ent):
    ent.svc.registro.aplicar([_entrada("mock-a", _canal("FST")), _entrada("mock-b", _canal(), habilitado=False)],
                             [sesion_en_memoria(SESION, webhook_secret=WS)])
    wa = _numero()
    await ent.msg("VINCULAR PAT-BBBB3333", wa)  # mock-b deshabilitado: nunca termina en mock-a
    ent.svc.registro.aplicar([_entrada("mock-a", _canal("FST")), _entrada("mock-b", _canal(sesion="s2"))],
                             [sesion_en_memoria(SESION, webhook_secret=WS), sesion_en_memoria("s2")])
    await ent.msg("VINCULAR PAT-BBBB3333", wa)  # mock-b es de otra sesión
    assert ent.llamadas == [] and ent.salida.enviados == []
    assert [f.motivo for f in await _eventos(ent, wa)] == ["prefijo_desconocido", "prefijo_desconocido"]


async def test_12_prefijo_de_un_sistema_en_errores_es_silencio(ent):
    """SGAgro roto (en `errores`) en la misma sesión y fiscalST único miembro: su código nunca llega a fiscalST."""
    ent.svc.registro.aplicar([_entrada("mock-a", _canal("FST")),
                              EntradaRegistro("mock-b", {"id": "mock-b", "canal_mensajeria": _canal()}, error="no descifra")],
                             [sesion_en_memoria(SESION, webhook_secret=WS)])
    assert "mock-b" in ent.svc.registro.errores and ent.svc.registro.sistema_por_prefijo("PAT") == "mock-b"
    await ent.msg("VINCULAR PAT-BBBB3333", _numero())
    assert ent.llamadas == [] and ent.salida.enviados == []


async def test_12_con_dos_miembros_sin_prefijo_silencio(ent):
    await ent.msg("VINCULAR AAAA2222", _numero())
    assert ent.llamadas == [] and ent.salida.enviados == []


# --- 13 y 14. sesión deshabilitada o sin miembros ---

async def test_13_sesion_deshabilitada_403_y_avisos_en_espera(ent, monkeypatch):
    ent.registrar(avisos=True)
    wa = _numero()
    await ent.msg("VINCULAR FST-AAAA2222", wa)
    ent.registrar(avisos=True, sesion=sesion_en_memoria(SESION, webhook_secret=WS, habilitada=False))
    cuerpo, firma = _webhook(_numero())
    assert (await ent.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)).status_code == 403
    c1, c2 = await _aviso(ent, "mock-a", wa), await _aviso(ent, "mock-a", wa)
    for _ in range(2):  # uno por sistema y pasada
        assert await procesar_uno(ent.svc, _solo_si_hay_canal(ent)) is False
    for c in (c1, c2):
        f = await ent.svc.avisos.obtener("mock-a", c["id_evento"])
        assert (f.estado, f.motivo_espera, f.intentos) == ("pendiente", "sesion_deshabilitada", 0)
        assert f.proximo_intento > datetime.now(UTC) + timedelta(minutes=14)
    assert ent.salida.enviados[-1:] != [(wa, "Aviso de mock-a")]

    # Rehabilitada: salen, con espaciado (pausa de 60 s entre envíos del número).
    ent.registrar(a_avisos={"habilitado": True, "pausa_min_s": 60, "pausa_max_s": 60})
    monkeypatch.setattr(avisos_flujo.random, "uniform", lambda a, b: a)
    async with ent.sesiones.begin() as s:
        await s.execute(update(Aviso).where(Aviso.sistema_id == "mock-a", Aviso.estado == "pendiente")
                        .values(proximo_intento=datetime.now(UTC)))
    ent.salida.enviados.clear()
    assert await procesar_uno(ent.svc, _solo_si_hay_canal(ent)) is True
    assert await procesar_uno(ent.svc, _solo_si_hay_canal(ent)) is False
    estados = sorted([(await ent.svc.avisos.obtener("mock-a", c["id_evento"])).estado for c in (c1, c2)])
    assert estados == ["enviado", "pendiente"] and len(ent.salida.enviados) == 1


@pytest.mark.parametrize("sesion", [
    sesion_en_memoria(SESION, webhook_secret=WS, error="secreto 'owa_api_key': no descifra"),
    sesion_en_memoria(SESION, webhook_secret=WS, config={"proveedor": "openwa", "base_url": "ftp://x"}),
    sesion_en_memoria(SESION, webhook_secret=WS, api_key=None),
])
async def test_13_sesion_en_error_o_incompleta_403_y_aviso_en_espera(ent, sesion):
    ent.registrar(avisos=True)
    wa = _numero()
    await ent.msg("VINCULAR FST-AAAA2222", wa)
    ent.registrar(avisos=True, sesion=sesion)
    cuerpo, firma = _webhook(_numero())
    assert (await ent.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)).status_code == 403
    c = await _aviso(ent, "mock-a", wa)
    assert await procesar_uno(ent.svc, _solo_si_hay_canal(ent)) is False
    assert (await ent.svc.avisos.obtener("mock-a", c["id_evento"])).motivo_espera == "sesion_deshabilitada"


async def test_14_sin_miembros_habilitados_403(ent):
    ent.svc.registro.aplicar([_entrada("mock-a", _canal("FST"), habilitado=False),
                              _entrada("mock-b", _canal(), habilitado=False)], [sesion_en_memoria(SESION, webhook_secret=WS)])
    cuerpo, firma = _webhook(_numero())
    r = await ent.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)
    otra = await ent.api.post("/canal/sesion/no-existe/webhook", content=cuerpo, headers=firma)
    assert r.status_code == otra.status_code == 403 and r.json() == otra.json()  # toda falla, la misma 403


# --- 15. un miembro deshabilitado sigue contando ---

async def test_15_miembro_deshabilitado_cuenta_para_espaciado_y_tope_y_su_historial_sigue(ent, monkeypatch):
    ent.registrar(avisos=True, sesion=sesion_en_memoria(SESION, webhook_secret=WS, tope=1))
    a, b = _numero(), _numero()
    await ent.msg("VINCULAR FST-AAAA2222", a)
    await ent.msg("VINCULAR PAT-BBBB3333", b)
    await _aviso(ent, "mock-a", a)
    assert await procesar_uno(ent.svc, _solo_si_hay_canal(ent)) is True
    # mock-a deshabilitado: su envío sigue contando para el tope de la sesión (1 en 24 h).
    ent.registrar(avisos=True, a_habilitado=False, sesion=sesion_en_memoria(SESION, webhook_secret=WS, tope=1))
    c = await _aviso(ent, "mock-b", b)
    assert await procesar_uno(ent.svc, _solo_si_hay_canal(ent)) is False
    assert (await ent.svc.avisos.obtener("mock-b", c["id_evento"])).motivo_espera == "tope_sesion"
    # Y para el espaciado del número (60 s), con el tope ya holgado.
    ent.registrar(avisos=True, a_habilitado=False, b_avisos={"habilitado": True, "pausa_min_s": 60, "pausa_max_s": 60})
    monkeypatch.setattr(avisos_flujo.random, "uniform", lambda a_, b_: a_)
    async with ent.sesiones.begin() as s:
        await s.execute(update(Aviso).where(Aviso.sistema_id == "mock-b", Aviso.estado == "pendiente")
                        .values(proximo_intento=datetime.now(UTC)))
    assert await procesar_uno(ent.svc, _solo_si_hay_canal(ent)) is False
    # Mensajería: la sesión lista al deshabilitado y su historial (incluidos sus avisos).
    (ses,) = [x for x in (await admin.sesiones_canal(svc=ent.svc))["sesiones"] if x["id"] == SESION]
    assert {(m["id"], m["habilitado"]) for m in ses["miembros"]} == {("mock-a", False), ("mock-b", True)}
    vista = await admin.avisos_canal(sesion=SESION, sistema=None, estado=None, numero=a[-4:], antes_id=None,
                                     limite=50, svc=ent.svc)
    assert [x["sistema"] for x in vista["avisos"]] == ["mock-a"]


# --- 20 y 21. membresía o sesión inválidas al cargar ---

def test_20_prefijo_repetido_ambos_sin_canal_con_advertencia_y_la_web_sigue():
    r = _registro(_entrada("mock-a", _canal("PAT"), avisos=AV), _entrada("mock-b", _canal("PAT")),
                  _entrada("mock-c", _canal("CCC")))
    assert r.errores == {} and set(r.advertencias) == {"mock-a", "mock-b"}
    assert "repetido" in r.advertencias["mock-a"]
    assert r.obtener("mock-a").avisos.habilitado and r.obtener("mock-b") is not None  # habilitados, web incluida
    assert [s.id for s in r.miembros(SESION)] == ["mock-c"] and r.miembros_todos(SESION) == ("mock-a", "mock-b", "mock-c")
    sesion_inexistente = _registro(_entrada("mock-a", _canal("FST", sesion="no-existe")))
    assert "no existe" in sesion_inexistente.advertencias["mock-a"]


async def test_20_con_advertencia_no_hay_canal(ent):
    ent.svc.registro.aplicar([_entrada("mock-a", _canal("PAT")), _entrada("mock-b", _canal("PAT"))],
                             [sesion_en_memoria(SESION, webhook_secret=WS)])
    assert canal_de(ent.svc, "mock-a") is None and canal_de(ent.svc, "mock-b") is None
    cuerpo, firma = _webhook(_numero())  # sin miembros utilizables, la sesión no recibe
    assert (await ent.api.post(f"/canal/sesion/{SESION}/webhook", content=cuerpo, headers=firma)).status_code == 403


def test_21_sesion_en_error_sus_miembros_sin_canal_el_resto_intacto():
    r = _registro(_entrada("mock-a", _canal("FST")), _entrada("mock-b", _canal("PAT", sesion="s2")),
                  sesiones=[sesion_en_memoria(SESION, error="secreto 'owa_api_key': no descifra"),
                            sesion_en_memoria("s2", config={"proveedor": "openwa", "base_url": "http://x"}),
                            sesion_en_memoria("s3")])
    assert r.errores == {} and r.advertencias == {} and r.obtener("mock-a") and r.obtener("mock-b")
    assert r.sesion(SESION).error and not r.sesion(SESION).utilizable
    assert "config inválida" in r.sesion("s2").error and r.sesion("s3").utilizable


# --- 26. aviso rechazado: con el id de la sesión ---

async def test_26_aviso_rechazado_se_registra_con_la_sesion(ent):
    ent.registrar(avisos=True)
    wa = _numero()  # sin vínculo: 422 destinatario_invalido
    cuerpo = {"id_evento": "ev:" + uuid.uuid4().hex[:12], "tipo": "refacturacion_pendiente",
              "destinatario": {"usuario_ref": ent.usuario, "wa_id": wa}, "texto": "hola", "contexto": {"ref": "F-1"},
              "adjunto": None}
    r = await ent.api.post("/sistemas/mock-b/avisos", content=json.dumps(cuerpo), headers={"Authorization": f"Bearer {TA}"})
    assert r.status_code == 422
    (s,) = await _eventos(ent, wa)
    assert (s.sesion_id, s.sistema_id, s.resultado) == (SESION, "mock-b", "rechazado")


# ======================= escrituras y API de admin (16–19, 22–25, 27, 28) =======================

CIFRADOR = Cifrador.desde_texto("k1:" + base64.b64encode(bytes([9]) * 32).decode())
CONEXION = {"proveedor": "openwa", "base_url": "https://openwa.example", "session_id": "s1"}
WEBHOOK = "secreto-del-webhook-0123456789"
CLAVE_ADMIN = "una-clave-larga-123"


def _sistema(sid: str, canal: dict | None = None, **cambios) -> dict:
    return {"id": sid, "nombre": sid.upper(), "base_url": f"https://{sid}.example",
            "auth": {"algoritmo": "RS256", "jwks_url": f"https://{sid}.example/jwks"}, "conector": {},
            **({"canal_mensajeria": canal} if canal else {}), **cambios}


def _owa(sesion: str = "ses-a", prefijo: str = "AAA") -> dict:
    return {"proveedor": "openwa", "sesion": sesion, "prefijo": prefijo}


META = {"proveedor": "meta", "phone_number_id": "123456"}


@pytest.fixture
async def bd(sesiones):
    async def limpiar():
        async with sesiones.begin() as s:
            for m in (SistemaRegistro, CanalSesion, RegistroVersion, AdminAuditoria, AdminSesion, AdminUsuario):
                await s.execute(delete(m))
            await s.execute(delete(CanalVinculo).where(CanalVinculo.sistema_id.like("e-%")))

    await limpiar()
    yield sesiones
    await limpiar()


async def _sesion(bd, sid: str = "ses-a", **k) -> dict:
    return await escritura_sesion.crear_sesion(
        bd, CIFRADOR, sid, k.pop("nombre", f"Sesión {sid}"), k.pop("config", CONEXION),
        secretos=k.pop("secretos", {"owa_api_key": "clave-api", "owa_webhook_secret": WEBHOOK}), por="ana", **k)


async def _crear(bd, sid: str, canal: dict | None = None, *, habilitar: bool = False) -> dict:
    v = await escritura.crear_sistema(bd, _sistema(sid, canal), por="ana")
    if habilitar:
        v = await escritura.actualizar_sistema(bd, CIFRADOR, sid, {**v["config"], "habilitado": True}, v["version"],
                                               token_manifiesto="tm-" + "x" * 16, token_canal="tc", por="ana")
    return v


async def _falla(coro) -> ErrorEscritura:
    with pytest.raises(ErrorEscritura) as e:
        await coro
    return e.value


async def _vincular(bd, sid: str, n: int = 2) -> list[str]:
    numeros = ["598" + str(uuid.uuid4().int)[:8] for _ in range(n)]
    async with bd.begin() as s:
        for wa in numeros:
            s.add(CanalVinculo(sistema_id=sid, contacto=wa, usuario_ref="u1"))
    return numeros


async def _activos(bd, sid: str) -> int:
    async with bd() as s:
        return await escritura.vinculos_activos(s, sid)


# --- 16. eliminar ---

async def test_16_eliminar_sesion_con_miembros_409_y_sin_miembros_se_borra(bd):
    v = await _sesion(bd)
    await _crear(bd, "e-uno", _owa())
    e = await _falla(escritura_sesion.eliminar_sesion(bd, "ses-a", v["version"], por="ana"))
    assert (e.estado, e.codigo, e.datos) == (409, "sesion_con_miembros", {"miembros": ["e-uno"]})
    await _sesion(bd, "ses-b")
    assert (await escritura_sesion.eliminar_sesion(bd, "ses-b", 1, por="ana"))["ok"]
    async with bd() as s:
        assert await s.get(CanalSesion, "ses-b") is None
        assert (await s.execute(select(CanalSesionSecreto).where(CanalSesionSecreto.sesion_id == "ses-b"))).all() == []


# --- 17. cambio de número ---

@pytest.mark.parametrize(("antes", "despues"), [
    (_owa("ses-a"), _owa("ses-b")), (_owa("ses-a"), META), (_owa("ses-a"), None), (META, _owa("ses-a"))])
async def test_17_cambio_de_numero_exige_confirmar_y_desactiva_vinculos(bd, antes, despues):
    await _sesion(bd)
    await _sesion(bd, "ses-b")
    v = await _crear(bd, "e-uno", antes)
    await _vincular(bd, "e-uno", 2)
    cuerpo = {**v["config"]}
    cuerpo.pop("canal_mensajeria", None)
    if despues:
        cuerpo["canal_mensajeria"] = despues
    e = await _falla(escritura.actualizar_sistema(bd, CIFRADOR, "e-uno", cuerpo, v["version"], por="ana"))
    assert (e.estado, e.codigo, e.datos) == (409, "cambio_de_sesion", {"vinculos_activos": 2})
    assert await _activos(bd, "e-uno") == 2
    await escritura.actualizar_sistema(bd, CIFRADOR, "e-uno", cuerpo, v["version"], confirmar=True, por="ana")
    assert await _activos(bd, "e-uno") == 0
    async with bd() as s:
        (a,) = (await s.execute(select(AdminAuditoria).where(AdminAuditoria.accion == "vinculos_desactivados"))).scalars()
    assert a.despues["cantidad"] == 2


async def test_17_unirse_desde_sin_canal_no_desactiva_y_el_aviso_pendiente_falla(bd, construir_app):
    await _sesion(bd)
    v = await _crear(bd, "e-uno")
    await _vincular(bd, "e-uno", 1)
    cuerpo = {**v["config"], "canal_mensajeria": _owa()}
    v = await escritura.actualizar_sistema(bd, CIFRADOR, "e-uno", cuerpo, v["version"], por="ana")  # sin confirmar
    assert await _activos(bd, "e-uno") == 1
    (wa,) = await _vincular(bd, "e-dos", 1)  # el aviso pendiente de un vínculo que se desactiva no sale
    async with construir_app() as api:
        svc = api._transport.app.state.servicios
        svc.canal_vinculos, svc.avisos = VinculosCanal(bd), AvisosSql(bd)
        aviso = Aviso(sistema_id="e-dos", id_evento="ev:" + uuid.uuid4().hex[:8], hash="h", wa_id=wa, usuario_ref="u1",
                      tipo="t", estado="enviando", caduca_en=datetime.now(UTC) + timedelta(hours=1))
        async with bd.begin() as s:
            s.add(aviso)
            await s.execute(update(CanalVinculo).where(CanalVinculo.sistema_id == "e-dos").values(activo=False))
        await avisos_flujo._enviar(svc, aviso, object())
        assert (await svc.avisos.obtener("e-dos", aviso.id_evento)).error == "vinculo_no_vigente"
        async with bd.begin() as s:
            await s.execute(delete(Aviso).where(Aviso.sistema_id == "e-dos"))


# --- 18. GET→PUT idempotente; borrar token_canal ---

async def test_18_get_put_sin_cambios_y_borrar_token_canal(bd):
    await _sesion(bd)
    v = await _crear(bd, "e-uno", _owa(), habilitar=True)
    await _vincular(bd, "e-uno", 1)
    leido = await escritura.leer(bd, "e-uno")
    assert leido["config"]["canal_mensajeria"] == {**_owa(), "acciones": [], "lecturas_bloqueadas": []}  # columnas
    assert "owa_api_key" not in leido["secretos"]
    v = await escritura.actualizar_sistema(bd, CIFRADOR, "e-uno", leido["config"], leido["version"], por="ana")
    assert v["version"] == leido["version"] + 1 and await _activos(bd, "e-uno") == 1
    v = await escritura.borrar_secreto(bd, "e-uno", "token_canal", v["version"], por="ana")
    assert v["secretos"]["token_canal"] == {"configurado": False}
    async with bd() as s:
        f = await s.get(SistemaRegistro, "e-uno")
    assert (f.canal_sesion_id, f.canal_prefijo) == ("ses-a", "AAA") and "sesion" not in f.config["canal_mensajeria"]


# --- 19. prefijo ---

async def test_19_prefijo_repetido_invalido_u_obligatorio(bd):
    await _sesion(bd)
    await _sesion(bd, "ses-b")
    await _crear(bd, "e-uno", _owa())
    e = await _falla(_crear(bd, "e-dos", _owa("ses-b", "AAA")))  # único entre TODOS los sistemas
    assert (e.estado, e.codigo, e.datos) == (409, "prefijo_repetido", {"sistema": "e-uno"})
    v = await _crear(bd, "e-dos", _owa("ses-a", "BBB"))
    e = await _falla(escritura.actualizar_sistema(bd, CIFRADOR, "e-dos", {**v["config"], "canal_mensajeria": _owa()},
                                                  v["version"], por="ana"))
    assert (e.estado, e.codigo) == (409, "prefijo_repetido")
    for malo in ("ab", "DEMASIADOS", "A1"):
        assert (await _falla(_crear(bd, "e-tres", _owa(prefijo=malo)))).estado == 422
    assert (await _falla(_crear(bd, "e-tres", {"proveedor": "openwa", "sesion": "ses-a"}))).codigo == "config_invalida"
    assert (await _falla(_crear(bd, "e-tres", _owa("no-existe", "CCC")))).codigo == "sesion_inexistente"


async def test_19_dos_put_concurrentes_con_el_mismo_prefijo(bd):
    await _sesion(bd)
    a, b = await _crear(bd, "e-uno", _owa(prefijo="AAA")), await _crear(bd, "e-dos", _owa(prefijo="BBB"))
    r = await asyncio.gather(*(escritura.actualizar_sistema(
        bd, CIFRADOR, v["id"], {**v["config"], "canal_mensajeria": _owa(prefijo="ZZZ")}, v["version"], por="ana")
        for v in (a, b)), return_exceptions=True)
    assert sum(isinstance(x, dict) for x in r) == 1
    (e,) = [x for x in r if not isinstance(x, dict)]
    assert isinstance(e, ErrorEscritura) and (e.estado, e.codigo) == (409, "prefijo_repetido")


# --- 22. base_url de la sesión, confirmaciones y secretos ---

async def test_22_base_url_borra_la_api_key_y_con_miembros_exige_confirmar(bd):
    v = await _sesion(bd)
    otra = {**CONEXION, "base_url": "https://otro.example"}
    e = await _falla(escritura_sesion.actualizar_sesion(bd, CIFRADOR, "ses-a", {"config": otra}, v["version"], por="ana"))
    assert (e.estado, e.codigo) == (409, "base_url_requiere_token")
    v = await escritura_sesion.actualizar_sesion(bd, CIFRADOR, "ses-a", {"config": otra, "habilitada": False},
                                                 v["version"], por="ana")
    assert v["secretos"]["owa_api_key"] == {"configurado": False} and v["secretos"]["owa_webhook_secret"]["configurado"]
    v = await escritura_sesion.actualizar_sesion(bd, CIFRADOR, "ses-a", {"config": CONEXION, "habilitada": True},
                                                 v["version"], secretos={"owa_api_key": "nueva"}, por="ana")
    assert v["secretos"]["owa_api_key"]["configurado"]
    await _crear(bd, "e-uno", _owa())
    for cambio in ({"config": {**CONEXION, "session_id": "s2"}}, {"habilitada": False}):
        e = await _falla(escritura_sesion.actualizar_sesion(bd, CIFRADOR, "ses-a", cambio, v["version"], por="ana"))
        assert (e.estado, e.codigo, e.datos) == (409, "sesion_con_miembros", {"miembros": ["e-uno"]})
    v = await escritura_sesion.actualizar_sesion(bd, CIFRADOR, "ses-a", {"habilitada": False}, v["version"],
                                                 confirmar=True, por="ana")
    assert v["habilitada"] is False
    v = await escritura_sesion.actualizar_sesion(bd, CIFRADOR, "ses-a", {"habilitada": True}, v["version"], por="ana")
    e = await _falla(escritura_sesion.borrar_secreto_sesion(bd, "ses-a", "owa_webhook_secret", v["version"], por="ana"))
    assert e.codigo == "sesion_con_miembros"
    v = await escritura_sesion.borrar_secreto_sesion(bd, "ses-a", "owa_webhook_secret", v["version"], confirmar=True,
                                                     por="ana")
    assert v["secretos"]["owa_webhook_secret"] == {"configurado": False}
    assert (await _falla(escritura_sesion.guardar_secreto_sesion(
        bd, CIFRADOR, "ses-a", "owa_webhook_secret", "corto", v["version"], por="ana"))).codigo == "secreto_corto"


# --- 23 y 25. secretos de sistema y rotación ---

async def test_23_un_sistema_no_guarda_owa(bd):
    await _sesion(bd)
    v = await _crear(bd, "e-uno", _owa())
    e = await _falla(escritura.guardar_secreto(bd, CIFRADOR, "e-uno", "owa_api_key", "x" * 20, v["version"], por="ana"))
    assert (e.estado, e.codigo) == (422, "campo_desconocido")


async def test_25_rotar_clave_re_cifra_los_secretos_de_sesiones(bd):
    await _sesion(bd)
    nuevo = Cifrador.desde_texto("k2:" + base64.b64encode(bytes([3]) * 32).decode() + ","
                                 + "k1:" + base64.b64encode(bytes([9]) * 32).decode())
    assert await registro_bd.rotar_clave(bd, nuevo) == 2
    _, _, ses = await registro_bd.leer_registro(bd, nuevo)
    (x,) = ses
    assert x.error is None and x.secretos == {"owa_api_key": "clave-api", "owa_webhook_secret": WEBHOOK}
    async with bd() as s:
        assert {f.kid for f in (await s.execute(select(CanalSesionSecreto))).scalars()} == {"k2"}


# --- 24, 27, 28: por la API del panel ---

class Panel:
    def __init__(self, api, svc, admin, operador):
        self.api, self.svc, self.admin, self.operador = api, svc, admin, operador
        self.token = {"Authorization": "Bearer adm1n"}


async def _cabeceras(admin_sql: AdminSql, email: str, rol: str) -> dict:
    await admin_sql.crear_usuario(email, CLAVE_ADMIN, rol)
    token, ses = await admin_sql.login(email, CLAVE_ADMIN)
    return {"Cookie": f"__Host-admin={token}", "Origin": "http://asistente", "X-CSRF": ses.csrf}


@pytest.fixture
async def panel(construir_app, bd, monkeypatch):
    async def dns(host, puerto):
        return ["93.184.216.34"]

    monkeypatch.setattr(admin, "resolver_dns", dns)
    async with construir_app(admin_token="adm1n") as api:
        svc = api._transport.app.state.servicios
        svc.cifrador, svc.admin = CIFRADOR, AdminSql(bd)
        svc.canal_vinculos, svc.canal_mensajes = VinculosCanal(bd), MensajesCanal(bd)
        FuenteBD(svc.registro, bd, CIFRADOR)
        await svc.registro.recargar_async()
        yield Panel(api, svc, await _cabeceras(svc.admin, "ana@ejemplo.com", "admin"),
                    await _cabeceras(svc.admin, "op@ejemplo.com", "operador"))


async def test_24_rutas_de_webhook_e_ids_en_uso(panel):
    p, h = panel, panel.admin
    r = await p.api.post("/admin/api/sesiones", headers=h, json={
        "id": "principal", "nombre": "WhatsApp principal", "config": CONEXION,
        "secretos": {"owa_api_key": "clave-api", "owa_webhook_secret": WS + "-largo-16"}})
    assert r.status_code == 201, r.text
    r = await p.api.post("/admin/api/sistemas", headers=h, json={"config": _sistema("fiscalst", _owa("principal", "FST"))})
    assert r.status_code == 201, r.text
    v = r.json()
    async with p.svc.sesiones.begin() as s:  # la ruta heredada solo la escribe la migración
        await s.execute(update(CanalSesion).where(CanalSesion.id == "principal").values(ruta_heredada="fiscalst"))
    r = await p.api.put("/admin/api/sistemas/fiscalst", headers=h, json={
        "version": v["version"], "config": {**v["config"], "habilitado": True},
        "secretos": {"token_manifiesto": "tm-" + "x" * 16, "token_canal": "tc"}})
    assert r.status_code == 200, r.text
    v = r.json()
    async with p.svc.sesiones.begin() as s:  # otra sesión con ruta heredada: su ruta cuenta como id
        s.add(CanalSesion(id="ses-z", nombre="Z", proveedor="openwa", config=CONEXION, ruta_heredada="legado"))
    for url, cuerpo in (("/admin/api/sistemas", {"config": _sistema("legado")}),
                        ("/admin/api/sesiones", {"id": "legado", "nombre": "x", "config": CONEXION})):
        r = await p.api.post(url, headers=h, json=cuerpo)
        assert (r.status_code, r.json()["error"]) == (409, "id_en_uso"), url
    for cuerpo in ({"id": "fiscalst", "nombre": "x", "config": CONEXION},  # id de un sistema
                   {"id": "principal", "nombre": "x", "config": CONEXION}):  # ya existe
        r = await p.api.post("/admin/api/sesiones", headers=h, json=cuerpo)
        assert r.status_code == 409
    assert (await p.api.post("/admin/api/sesiones", headers=h, json={"id": "fiscalst", "nombre": "x",
                                                                      "config": CONEXION})).json()["error"] == "id_en_uso"
    r = await p.api.post("/admin/api/sistemas", headers=h, json={"config": _sistema("principal")})
    assert (r.status_code, r.json()["error"]) == (409, "id_en_uso")
    # fiscalst no puede pasar a Meta mientras exista la ruta heredada.
    r = await p.api.put("/admin/api/sistemas/fiscalst", headers=h, json={
        "version": v["version"], "config": {**v["config"], "canal_mensajeria": META}, "confirmar": True})
    assert (r.status_code, r.json()["error"]) == (409, "id_en_uso")

    cuerpo, firma = _webhook(_numero())
    firma = {"X-OpenWA-Signature": "sha256=" + __import__("hmac").new(
        (WS + "-largo-16").encode(), cuerpo, hashlib.sha256).hexdigest()}
    for ruta in ("/canal/sesion/principal/webhook", "/canal/fiscalst/webhook"):
        assert (await p.api.post(ruta, content=cuerpo, headers=firma)).status_code == 200, ruta
    assert (await p.api.post("/canal/principal/webhook", content=cuerpo, headers=firma)).status_code == 403

    ses = (await p.api.get("/admin/api/sesiones/principal", headers=h)).json()
    r = await p.api.put("/admin/api/sesiones/principal", headers=h, json={"version": ses["version"], "ruta_heredada": None})
    assert (r.status_code, r.json()["error"]) == (409, "sesion_con_miembros")
    r = await p.api.put("/admin/api/sesiones/principal", headers=h,
                        json={"version": ses["version"], "ruta_heredada": None, "confirmar": True})
    assert r.status_code == 200 and r.json()["ruta_heredada"] is None
    r1 = await p.api.post("/canal/fiscalst/webhook", content=cuerpo, headers=firma)
    r2 = await p.api.post("/canal/no-existe/webhook", content=cuerpo, headers=firma)
    assert r1.status_code == r2.status_code == 403 and r1.json() == r2.json()
    r = await p.api.put("/admin/api/sesiones/principal", headers=h,
                        json={"version": ses["version"] + 1, "ruta_heredada": "fiscalst"})
    assert r.status_code == 422  # la ruta heredada no se pone


async def test_27_permisos_y_auditoria(panel):
    p = panel
    r = await p.api.post("/admin/api/sesiones", headers=p.admin, json={
        "id": "ses-a", "nombre": "Sesión A", "config": {**CONEXION, "base_url": "http://openwa.example"}})
    assert (r.status_code, r.json()["error"]) == (422, "base_url_requiere_https")  # http a un host no interno
    assert (await p.api.post("/admin/api/sesiones", headers=p.admin,
                             json={"id": "ses-a", "nombre": "Sesión A", "config": CONEXION})).status_code == 201
    assert (await p.api.get("/admin/api/sesiones", headers=p.operador)).status_code == 403
    assert (await p.api.get("/admin/api/canal/sesiones", headers=p.operador)).status_code == 200
    lista = (await p.api.get("/admin/api/sesiones", headers=p.token)).json()["sesiones"]
    assert [(x["id"], x["estado"], x["webhook"]) for x in lista] == [("ses-a", "incompleta", "/canal/sesion/ses-a/webhook")]
    assert (await p.api.post("/admin/api/sesiones", headers=p.token,
                             json={"id": "ses-b", "nombre": "B", "config": CONEXION})).status_code == 403
    assert (await p.api.post("/admin/api/sesiones/ses-a/probar", headers=p.admin)).status_code == 409  # sin secretos
    r = await p.api.put("/admin/api/sesiones/ses-a/secretos/owa_api_key", headers=p.admin,
                        json={"version": 1, "valor": "clave-api"})
    r = await p.api.put("/admin/api/sesiones/ses-a/secretos/owa_webhook_secret", headers=p.admin,
                        json={"version": r.json()["version"], "valor": WEBHOOK})
    assert r.status_code == 200 and r.json()["secretos"]["owa_webhook_secret"]["configurado"]
    p.svc.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"status": "ready"})))
    assert (await p.api.post("/admin/api/sesiones/ses-a/probar", headers=p.admin)).json()["ok"] is True
    async with p.svc.sesiones() as s:
        acciones = [a for (a,) in (await s.execute(select(AdminAuditoria.accion).where(
            AdminAuditoria.objetivo == "sesion:ses-a").order_by(AdminAuditoria.id))).all()]
        serializado = json.dumps([[a.antes, a.despues] for a in (await s.execute(select(AdminAuditoria))).scalars()])
    assert acciones == ["sesion_crear", "sesion_secreto", "sesion_secreto", "sesion_probar"]
    assert "clave-api" not in serializado and WEBHOOK not in serializado
    assert (await p.api.get("/admin/api/sesiones", headers=p.token)).json()["sesiones"][0]["estado"] == "ok"


async def test_28_borrar_la_sesion_mientras_se_edita_un_miembro(panel):
    p, h = panel, panel.admin
    await _sesion(p.svc.sesiones)
    await _sesion(p.svc.sesiones, "ses-b")
    for _ in range(5):
        v = await _crear(p.svc.sesiones, "e-uno")
        r_put, r_del = await asyncio.gather(
            p.api.put("/admin/api/sistemas/e-uno", headers=h,
                      json={"version": v["version"], "config": {**v["config"], "canal_mensajeria": _owa("ses-b")}}),
            p.api.delete("/admin/api/sesiones/ses-b?version=1", headers=h))
        assert r_put.status_code in (200, 422) and r_del.status_code in (200, 409), (r_put.text, r_del.text)
        assert (r_put.status_code == 200) != (r_del.status_code == 200)  # uno de los dos gana, ninguno 500
        if r_del.status_code == 200:
            await _sesion(p.svc.sesiones, "ses-b")
        async with p.svc.sesiones.begin() as s:
            await s.execute(delete(SistemaRegistro).where(SistemaRegistro.id == "e-uno"))


async def test_24_alta_concurrente_de_sesion_y_sistema_con_el_mismo_id(bd):
    for _ in range(5):
        r = await asyncio.gather(_sesion(bd, "e-mismo"), _crear(bd, "e-mismo"), return_exceptions=True)
        assert sum(isinstance(x, dict) for x in r) == 1, r
        (e,) = [x for x in r if not isinstance(x, dict)]
        assert isinstance(e, ErrorEscritura) and (e.estado, e.codigo) == (409, "id_en_uso")
        async with bd.begin() as s:
            await s.execute(delete(SistemaRegistro).where(SistemaRegistro.id == "e-mismo"))
            await s.execute(delete(CanalSesion).where(CanalSesion.id == "e-mismo"))


async def test_secretos_sueltos_de_otro_proveedor_se_ignoran_al_leer(bd):
    """`owa_*` que quedaron en un sistema que no era dueño (antes de 0019): ni se cargan ni lo deshabilitan."""
    await _crear(bd, "e-uno")
    async with bd.begin() as s:
        s.add(SistemaSecreto(sistema_id="e-uno", campo="owa_api_key", kid="viejo", nonce=b"x" * 12, cifrado=b"basura",
                             huella="abcd"))
    _, entradas, _ = await registro_bd.leer_registro(bd, CIFRADOR)
    (e,) = [x for x in entradas if x.clave == "e-uno"]
    assert e.error is None and "owa_api_key" not in e.secretos
