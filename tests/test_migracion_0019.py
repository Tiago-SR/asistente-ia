"""Migración 0019 (`whatsapp/openwa-sesion-entidad-plan.md`, pruebas 7–10): harness alembic sobre una BD aparte.

Cada prueba recrea `<bd>_mig0019_test`, sube a 0018 con las migraciones empaquetadas, siembra con el formato viejo
(SQL crudo para `sistema`, que cambia de forma; los almacenes de la app para las tablas que no cambian), sube a 0019 y,
según el caso, baja y vuelve a subir. Alembic corre en un hilo: su `env.py` hace `asyncio.run`."""

import asyncio
import base64
import hashlib
import json
import os

import asyncpg
import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from asistente.core.ports import LimiteExcedido
from asistente.limits import LimitesPostgres
from asistente.sistemas.cifrado import Cifrado, Cifrador, huella
from asistente.store.canal import MensajesCanal
from asistente.store.migrar import _config as config_alembic

URL = os.environ.get("ASISTENTE_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="sin ASISTENTE_DATABASE_URL")

CLAVES = "k1:" + base64.b64encode(b"m" * 32).decode()
API_KEY, WEBHOOK = "clave-api-de-openwa", "secreto-del-webhook-de-fiscalst"
N_VIEJO, N_SIN_ENTRADA = "59892000001", "59892000002"
CM = "config->'canal_mensajeria'"


def _ref(sesion: str, numero: str) -> str:
    return hashlib.sha256(f"{sesion}:{numero}".encode()).hexdigest()[:32]


def _url_mig() -> str:
    u = make_url(URL)
    base = (u.database or "asistente").removesuffix("_test")
    return u.set(database=f"{base}_mig0019_test").render_as_string(hide_password=False)


def _canal(**c) -> dict:
    return {"proveedor": "openwa", **c}


def _config(sid: str, canal: dict | None) -> dict:
    return {"base_url": f"http://{sid}", "auth": {"algoritmo": "HS256"}, "conector": {},
            **({"canal_mensajeria": canal} if canal else {})}


class BD:
    def __init__(self, url: str):
        self.url = url
        self.motor = create_async_engine(url)
        self.sesiones = async_sessionmaker(self.motor, expire_on_commit=False)

    async def alembic(self, orden: str, rev: str) -> None:
        await asyncio.to_thread(getattr(command, orden), config_alembic(), rev)

    async def sql(self, q: str, **p):
        async with self.sesiones.begin() as s:
            r = await s.execute(text(q), p)
            return r.all() if r.returns_rows else None

    async def uno(self, q: str, **p):
        filas = await self.sql(q, **p)
        return filas[0][0] if filas else None

    async def revision(self) -> str:
        return await self.uno("SELECT version_num FROM alembic_version")

    async def sistema(self, sid: str, canal: dict | None, *, nombre: str | None = None, habilitado: bool = True) -> None:
        await self.sql("INSERT INTO sistema (id, nombre, habilitado, config) VALUES (:id, :n, :h, CAST(:c AS jsonb))",
                       id=sid, n=nombre or sid.upper(), h=habilitado, c=json.dumps(_config(sid, canal)))

    async def secreto(self, sid: str, campo: str, valor: str, cifrador: Cifrador) -> None:
        c = cifrador.cifrar(sid, campo, valor)
        await self.sql("INSERT INTO sistema_secreto (sistema_id, campo, kid, nonce, cifrado, huella, actualizado_por) "
                       "VALUES (:s, :c, :k, :n, :x, :h, 'panel')", s=sid, c=campo, k=c.kid, n=c.nonce, x=c.cifrado,
                       h=huella(valor))

    async def config(self, sid: str) -> dict:
        v = await self.uno("SELECT config FROM sistema WHERE id = :id", id=sid)
        return json.loads(v) if isinstance(v, str) else v


@pytest.fixture
async def bd(monkeypatch):
    url = _url_mig()
    u = make_url(url)
    assert u.database.endswith("_test")
    c = await asyncpg.connect(host=u.host, port=u.port, user=u.username, password=u.password, database="postgres")
    try:
        await c.execute(f'DROP DATABASE IF EXISTS "{u.database}" WITH (FORCE)')
        await c.execute(f'CREATE DATABASE "{u.database}"')
    finally:
        await c.close()
    monkeypatch.setenv("ASISTENTE_DATABASE_URL", url)
    monkeypatch.setenv("ASISTENTE_CLAVES_MAESTRAS", CLAVES)
    b = BD(url)
    await b.alembic("upgrade", "0018")
    yield b
    await b.motor.dispose()


async def _sembrar_fiscalst(bd: BD, cifrador: Cifrador, *, fiscalst: dict | None = None) -> None:
    """fiscalst dueño (FST) y patrinal-prueba invitado (SGAPAT), con datos operativos en el formato viejo."""
    await bd.sistema("fiscalst", fiscalst or _canal(base_url="http://openwa:2785", session_id="s1", prefijo="FST",
                                                   tope_avisos_sesion=300, acciones=["agregar_nota"]),
                     nombre="fiscalST")
    await bd.sistema("patrinal-prueba", _canal(sesion_de="fiscalst", prefijo="SGAPAT"))
    await bd.sistema("meta-x", {"proveedor": "meta", "phone_number_id": "123456"})
    for campo, valor in (("owa_api_key", API_KEY), ("owa_webhook_secret", WEBHOOK), ("token_canal", "tc"),
                         ("auth_hs256", "s" * 40)):
        await bd.secreto("fiscalst", campo, valor, cifrador)
    await bd.sql("UPDATE sistema SET version = 5 WHERE id = 'fiscalst'")
    # Operativo, con las claves que escribe el código viejo.
    canal = MensajesCanal(bd.sesiones)
    assert await canal.registrar_entrada("fiscalst", "3EB0VIEJA", N_VIEJO, "texto")
    await canal.registrar_salida("fiscalst", "true_out_1", N_VIEJO, "texto")
    limites = LimitesPostgres(bd.sesiones)
    for _ in range(3):  # 3 intentos de VINCULAR en el minuto: el cuarto se rechaza
        await limites.reservar_web("fiscalst", _ref("fiscalst", N_VIEJO), 3, 10, clave="vincular")
    await limites.reservar_web("fiscalst", "*", 10, 30, clave="vincular")
    await limites.reservar_web("fiscalst", _ref("fiscalst", N_VIEJO), 20, 300, clave="entrada")
    await limites.reservar_web("fiscalst", "*", 600, 10000, clave="entrada")
    await limites.reservar_web("fiscalst", _ref("fiscalst", N_SIN_ENTRADA), 20, 300, clave="entrada")
    await limites.reservar_web("fiscalst", _ref("fiscalst", N_VIEJO), 10, 60, clave="opcion")  # del sistema destino
    await limites.reservar_web("fiscalst", "ana", 10, 200)  # web
    await bd.sql("INSERT INTO contadores_uso (sistema_id, usuario_ref, ventana, inicio, mensajes, tokens) "
                 "VALUES ('fiscalst', 'ana', 'mes', date_trunc('month', now()), 4, 1234)")  # tokens
    await bd.sql("INSERT INTO canal_eventos (sesion_id, sistema_id, direccion, tipo, resultado, mensaje_id) VALUES "
                 "('fiscalst', 'fiscalst', 'entrada', 'mensaje', 'procesado', '3EB0VIEJA'), "
                 "('fiscalst', 'patrinal-prueba', 'salida', 'respuesta', 'enviado', 'true_out_1'), "
                 "('meta-x', 'meta-x', 'entrada', 'mensaje', 'procesado', 'wamid.1')")
    await bd.sql("INSERT INTO canal_firmas_invalidas (sistema_id, hora, n) VALUES "
                 "('fiscalst', date_trunc('hour', now()), 2)")


async def _contadores(bd: BD) -> set[tuple]:
    return set(await bd.sql("SELECT sistema_id, usuario_ref, ventana, mensajes, tokens FROM contadores_uso"))


# --- 7 y 7b: fiscalst + patrinal-prueba ---

async def test_7_sesion_principal_secretos_y_membresia(bd):
    cifrador = Cifrador.desde_texto(CLAVES)
    await _sembrar_fiscalst(bd, cifrador)
    await bd.alembic("upgrade", "0019")

    (s,) = await bd.sql("SELECT id, nombre, proveedor, habilitada, config, ruta_heredada, version FROM canal_sesion")
    cfg = json.loads(s.config) if isinstance(s.config, str) else s.config
    assert (s.id, s.nombre, s.proveedor, s.habilitada, s.ruta_heredada, s.version) == (
        "principal", "WhatsApp principal", "openwa", True, "fiscalst", 1)
    assert cfg == {"proveedor": "openwa", "base_url": "http://openwa:2785", "session_id": "s1", "tope_avisos_sesion": 300}

    secretos = {f.campo: f for f in await bd.sql("SELECT * FROM canal_sesion_secreto WHERE sesion_id = 'principal'")}
    assert set(secretos) == {"owa_api_key", "owa_webhook_secret"}
    for campo, valor in (("owa_api_key", API_KEY), ("owa_webhook_secret", WEBHOOK)):
        f = secretos[campo]
        assert f.huella == huella(valor) and f.actualizado_por == "panel"
        assert cifrador.descifrar("sesion:principal", campo, Cifrado(f.kid, f.nonce, f.cifrado)) == valor
    assert sorted(await bd.sql("SELECT campo FROM sistema_secreto WHERE sistema_id = 'fiscalst'")) == [
        ("auth_hs256",), ("token_canal",)]

    filas = {f.id: f for f in await bd.sql("SELECT id, canal_sesion_id, canal_prefijo, version FROM sistema")}
    assert (filas["fiscalst"].canal_sesion_id, filas["fiscalst"].canal_prefijo, filas["fiscalst"].version) == (
        "principal", "FST", 6)
    assert (filas["patrinal-prueba"].canal_sesion_id, filas["patrinal-prueba"].canal_prefijo,
            filas["patrinal-prueba"].version) == ("principal", "SGAPAT", 2)
    assert (filas["meta-x"].canal_sesion_id, filas["meta-x"].version) == (None, 1)
    assert (await bd.config("fiscalst"))["canal_mensajeria"] == {"proveedor": "openwa", "acciones": ["agregar_nota"]}
    assert (await bd.config("patrinal-prueba"))["canal_mensajeria"] == {"proveedor": "openwa"}
    assert (await bd.config("meta-x"))["canal_mensajeria"] == {"proveedor": "meta", "phone_number_id": "123456"}
    assert await bd.uno("SELECT version FROM registro_version") >= 1


async def test_7b_continuidad_del_renombre(bd):
    await _sembrar_fiscalst(bd, Cifrador.desde_texto(CLAVES))
    antes = await _contadores(bd)
    await bd.alembic("upgrade", "0019")

    # Dedup: la entrada vieja, reenviada, ya está bajo la sesión; la salida sigue con el sistema real.
    assert not await MensajesCanal(bd.sesiones).registrar_entrada("principal", "3EB0VIEJA", N_VIEJO, "texto")
    assert await bd.sql("SELECT sistema_id, id, direccion FROM canal_mensajes ORDER BY direccion") == [
        ("principal", "3EB0VIEJA", "entrada"), ("fiscalst", "true_out_1", "salida")]
    despues = await _contadores(bd)
    # Cupo de VINCULAR recalculado: el número sigue bloqueado en el minuto (el rechazo también cuenta).
    with pytest.raises(LimiteExcedido):
        await LimitesPostgres(bd.sesiones).reservar_web("principal", _ref("principal", N_VIEJO), 3, 10, clave="vincular")
    v, e, o = "vincular\x1f", "entrada\x1f", "opcion\x1f"
    for ventana in ("min", "dia"):
        assert ("principal", v + _ref("principal", N_VIEJO), ventana, 3) in {x[:4] for x in despues}
        assert ("principal", v + "*", ventana, 1) in {x[:4] for x in despues}
        assert ("principal", e + _ref("principal", N_VIEJO), ventana, 1) in {x[:4] for x in despues}
        assert ("principal", e + "*", ventana, 1) in {x[:4] for x in despues}
    # El número sin entradas en canal_mensajes no se puede recalcular: se borra.
    assert not any(_ref("fiscalst", N_SIN_ENTRADA) in x[1] or _ref("principal", N_SIN_ENTRADA) in x[1] for x in despues)
    assert not any(x[0] == "fiscalst" and x[1].startswith((v, e)) for x in despues)
    # Los contadores propios de fiscalst (web, tokens, cupo `opcion` del destino) quedan intactos.
    propios = {x for x in antes if x[0] == "fiscalst" and not x[1].startswith((v, e))}
    assert propios and propios <= despues
    assert {x for x in propios if x[1] == "ana" and x[2] == "mes"} == {("fiscalst", "ana", "mes", 4, 1234)}
    assert any(x[1].startswith(o) for x in propios)
    # Mensajería: los eventos viejos, bajo la sesión; los de Meta no se tocan.
    assert sorted(await bd.sql("SELECT sesion_id, sistema_id FROM canal_eventos")) == [
        ("meta-x", "meta-x"), ("principal", "fiscalst"), ("principal", "patrinal-prueba")]
    assert await bd.sql("SELECT sistema_id, n FROM canal_firmas_invalidas") == [("principal", 2)]


# --- 8: variantes ---

async def test_8_dueno_deshabilitado_sin_secretos_sin_tope_nombre_largo(bd, monkeypatch):
    monkeypatch.delenv("ASISTENTE_CLAVES_MAESTRAS")  # sin owa_* que mover no hacen falta
    nombre = "N" * 200
    await bd.sistema("otro-dueno", _canal(base_url="http://openwa:2785", session_id="s2", prefijo="OTR"),
                     nombre=nombre, habilitado=False)
    await bd.sistema("invitado", _canal(sesion_de="otro-dueno", prefijo="INV"))
    await bd.alembic("upgrade", "0019")
    (s,) = await bd.sql("SELECT id, nombre, habilitada, config, ruta_heredada FROM canal_sesion")
    cfg = json.loads(s.config) if isinstance(s.config, str) else s.config
    assert (s.id, s.nombre, s.habilitada, s.ruta_heredada) == ("otro-dueno-wa", ("WhatsApp de " + nombre)[:200], True,
                                                                "otro-dueno")
    assert len(s.nombre) == 200 and "tope_avisos_sesion" not in cfg
    assert await bd.sql("SELECT * FROM canal_sesion_secreto") == []
    assert sorted(await bd.sql("SELECT id, canal_sesion_id, habilitado FROM sistema")) == [
        ("invitado", "otro-dueno-wa", True), ("otro-dueno", "otro-dueno-wa", False)]


async def test_8_bd_sin_openwa_y_sin_claves_migra(bd, monkeypatch):
    monkeypatch.delenv("ASISTENTE_CLAVES_MAESTRAS")
    await bd.sistema("solo-web", None)
    await bd.sistema("meta-x", {"proveedor": "meta", "phone_number_id": "123456"})
    await bd.alembic("upgrade", "0019")
    assert await bd.revision() == "0019" and await bd.sql("SELECT * FROM canal_sesion") == []


async def test_8_con_owa_y_sin_claves_aborta(bd, monkeypatch):
    await _sembrar_fiscalst(bd, Cifrador.desde_texto(CLAVES))
    monkeypatch.delenv("ASISTENTE_CLAVES_MAESTRAS")
    with pytest.raises(RuntimeError, match="ASISTENTE_CLAVES_MAESTRAS"):
        await bd.alembic("upgrade", "0019")
    assert await bd.revision() == "0018"
    assert await bd.uno("SELECT to_regclass('canal_sesion')") is None
    assert await bd.uno("SELECT count(*) FROM sistema_secreto WHERE campo LIKE 'owa_%'") == 2


async def test_8_secreto_que_no_descifra_aborta(bd, monkeypatch):
    await _sembrar_fiscalst(bd, Cifrador.desde_texto(CLAVES))
    monkeypatch.setenv("ASISTENTE_CLAVES_MAESTRAS", "k1:" + base64.b64encode(b"z" * 32).decode())  # mismo kid, otra clave
    with pytest.raises(RuntimeError, match="descifrar"):
        await bd.alembic("upgrade", "0019")
    assert await bd.revision() == "0018"


async def test_8_ya_existe_un_sistema_principal_aborta(bd):
    await _sembrar_fiscalst(bd, Cifrador.desde_texto(CLAVES))
    await bd.sistema("principal", None)
    with pytest.raises(RuntimeError, match="id de la sesión nueva: fiscalst"):
        await bd.alembic("upgrade", "0019")
    assert await bd.revision() == "0018"


# --- 9: comprobaciones que abortan con los ids ---

@pytest.mark.parametrize(("sembrar", "mensaje"), [
    ([("a", _canal(base_url="http://o", session_id="s"))], "sin prefijo o con uno fuera de ^[A-Z]{2,8}$: a"),
    ([("a", _canal(base_url="http://o", session_id="s", prefijo="Ab"))], "fuera de ^[A-Z]{2,8}$: a"),
    ([("a", _canal(base_url="http://o", session_id="s", prefijo="DEMASIADOS"))], "fuera de ^[A-Z]{2,8}$: a"),
    ([("a", _canal(base_url="http://o", session_id="s", prefijo="AAA")),
      ("b", _canal(sesion_de="a", prefijo="AAA"))], "prefijo repetido: a/b"),
    ([("b", _canal(sesion_de="no-existe", prefijo="BBB"))], "sin base_url: b"),
    ([("b", _canal(sesion_de="b", prefijo="BBB"))], "sin base_url: b"),
    ([("a", _canal(base_url="http://o", session_id="s", prefijo="AAA")),
      ("b", _canal(sesion_de="a", prefijo="BBB")), ("c", _canal(sesion_de="b", prefijo="CCC"))], "sin base_url: c"),
    ([("a", _canal(base_url="http://o", session_id="s", sesion_de="x", prefijo="AAA"))], "a la vez, o sin ninguno: a"),
    ([("a", _canal(prefijo="AAA"))], "a la vez, o sin ninguno: a"),
    ([("a", _canal(base_url="http://o", session_id="s", prefijo="AAA")), ("a-wa", None)], "sesión nueva: a"),
    ([("a", _canal(base_url="http://o", prefijo="AAA"))], "session_id ausente o fuera de ^[A-Za-z0-9_-]{1,64}$: a"),
    ([("a", _canal(base_url="http://o", session_id="mal id", prefijo="AAA"))], "session_id ausente"),
])
async def test_9_comprobaciones_abortan_con_los_ids(bd, sembrar, mensaje):
    for sid, canal in sembrar:
        await bd.sistema(sid, canal, habilitado=False)  # deshabilitados también cuentan
    with pytest.raises(RuntimeError) as e:
        await bd.alembic("upgrade", "0019")
    assert mensaje in str(e.value)
    assert await bd.revision() == "0018"


# --- 10: ida y vuelta ---

async def test_10_ida_vuelta_e_ida(bd):
    cifrador = Cifrador.desde_texto(CLAVES)
    await _sembrar_fiscalst(bd, cifrador)
    viejo = {sid: await bd.config(sid) for sid in ("fiscalst", "patrinal-prueba", "meta-x")}
    contadores = {x for x in await _contadores(bd) if _ref("fiscalst", N_SIN_ENTRADA) not in x[1]}
    mensajes = sorted(await bd.sql("SELECT sistema_id, id, direccion FROM canal_mensajes"))
    eventos = sorted(await bd.sql("SELECT sesion_id, sistema_id, mensaje_id FROM canal_eventos"))
    firmas = await bd.sql("SELECT sistema_id, n FROM canal_firmas_invalidas")
    secretos = {f.campo: f for f in await bd.sql("SELECT * FROM sistema_secreto WHERE sistema_id = 'fiscalst'")}

    await bd.alembic("upgrade", "0019")
    await bd.alembic("downgrade", "0018")
    assert await bd.revision() == "0018" and await bd.uno("SELECT to_regclass('canal_sesion')") is None
    for sid, cfg in viejo.items():
        assert await bd.config(sid) == cfg, sid
    assert await _contadores(bd) == contadores
    assert sorted(await bd.sql("SELECT sistema_id, id, direccion FROM canal_mensajes")) == mensajes
    assert sorted(await bd.sql("SELECT sesion_id, sistema_id, mensaje_id FROM canal_eventos")) == eventos
    assert await bd.sql("SELECT sistema_id, n FROM canal_firmas_invalidas") == firmas
    vuelta = {f.campo: f for f in await bd.sql("SELECT * FROM sistema_secreto WHERE sistema_id = 'fiscalst'")}
    assert set(vuelta) == set(secretos)
    for campo, valor in (("owa_api_key", API_KEY), ("owa_webhook_secret", WEBHOOK)):
        f = vuelta[campo]
        assert f.huella == secretos[campo].huella and f.cifrado != secretos[campo].cifrado  # nonce nuevo
        assert cifrador.descifrar("fiscalst", campo, Cifrado(f.kid, f.nonce, f.cifrado)) == valor
    assert vuelta["token_canal"].cifrado == secretos["token_canal"].cifrado  # lo demás no se toca

    await bd.alembic("upgrade", "0019")
    assert await bd.sql("SELECT id, ruta_heredada FROM canal_sesion") == [("principal", "fiscalst")]
    f = (await bd.sql("SELECT * FROM canal_sesion_secreto WHERE campo = 'owa_webhook_secret'"))[0]
    assert cifrador.descifrar("sesion:principal", f.campo, Cifrado(f.kid, f.nonce, f.cifrado)) == WEBHOOK


@pytest.mark.parametrize(("romper", "mensaje"), [
    ("UPDATE canal_sesion SET ruta_heredada = NULL", "principal: sin un dueño"),
    ("UPDATE canal_sesion SET ruta_heredada = 'meta-x'", "principal: sin un dueño"),
    ("UPDATE canal_sesion SET habilitada = false", "principal: deshabilitada"),
    ("INSERT INTO canal_sesion (id, nombre, proveedor, config) VALUES ('otra', 'Otra', 'openwa', '{}')",
     "otra: sin miembros"),
])
async def test_10_downgrade_falla_si_el_modelo_viejo_no_lo_representa(bd, romper, mensaje):
    await _sembrar_fiscalst(bd, Cifrador.desde_texto(CLAVES))
    await bd.alembic("upgrade", "0019")
    await bd.sql(romper)
    with pytest.raises(RuntimeError) as e:
        await bd.alembic("downgrade", "0018")
    assert mensaje in str(e.value) and await bd.revision() == "0019"


async def test_modelos_coinciden_con_la_migracion_en_lo_nuevo(bd):
    """`models.py` declara lo mismo que crea 0019 (los tests usan `create_all`): mismas restricciones con nombre."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from asistente.store.models import Base

    await bd.alembic("upgrade", "0019")

    def comparar(conexion):
        return compare_metadata(MigrationContext.configure(conexion), Base.metadata)

    async with bd.motor.connect() as c:
        diferencias = await c.run_sync(comparar)
    nuevas = {"canal_sesion", "canal_sesion_secreto"}

    def toca(d) -> bool:
        texto = repr(d)
        return any(t in texto for t in nuevas) or "canal_sesion_id" in texto or "canal_prefijo" in texto
    assert [d for d in diferencias if toca(d)] == []
    async with bd.motor.connect() as c:
        nombres = set((await c.execute(text(
            "SELECT conname FROM pg_constraint WHERE conrelid = 'sistema'::regclass"))).scalars())
    assert {"fk_sistema_canal_sesion", "ck_sistema_canal_prefijo", "ck_sistema_canal_ambos",
            "ck_sistema_canal_openwa", "sistema_pkey"} <= nombres


async def test_7_humo_la_app_carga_y_usa_la_sesion_migrada(bd):
    """Después de migrar, la app real (no literales de la prueba) lee la sesión, la descifra y la usa."""
    from types import SimpleNamespace

    from asistente.api.canal import canal_de
    from asistente.api.canal_flujo import _clave
    from asistente.sistemas.registro import RegistroSistemas
    from asistente.sistemas.registro_bd import leer_registro

    cifrador = Cifrador.desde_texto(CLAVES)
    await _sembrar_fiscalst(bd, cifrador)
    await bd.secreto("fiscalst", "token_manifiesto", "tm", cifrador)  # lo que exige un sistema habilitado
    for campo, valor in (("token_manifiesto", "tm"), ("auth_hs256", "s" * 40)):
        await bd.secreto("patrinal-prueba", campo, valor, cifrador)
    await bd.alembic("upgrade", "0019")
    _, entradas, sesiones = await leer_registro(bd.sesiones, cifrador)
    r = RegistroSistemas()
    r.aplicar(entradas, sesiones)
    assert set(r.errores) == {"meta-x"} and r.advertencias == {}  # meta-x se sembró sin secretos: no viene al caso
    assert r.sesion("principal").utilizable and r.sesion_por_ruta("fiscalst") == "principal"
    assert [s.id for s in r.miembros("principal")] == ["fiscalst", "patrinal-prueba"]
    assert r.sistema_por_prefijo("SGAPAT") == "patrinal-prueba"
    svc = SimpleNamespace(registro=r, http=None)
    assert canal_de(svc, "fiscalst") is not None and canal_de(svc, "patrinal-prueba") is not None
    assert _clave(svc, "fiscalst") == WEBHOOK == _clave(svc, "patrinal-prueba")
