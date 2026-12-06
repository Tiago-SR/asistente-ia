"""Escrituras del panel sobre las sesiones de mensajería (`canal_sesion`), con el mismo patrón que las de sistemas
(`escritura.py`): UNA transacción por operación, versión optimista, `registro_version` y auditoría (objetivo
`sesion:<id>`, config sin secretos y, de los secretos, solo qué campos cambiaron).

Bloqueos (`whatsapp/openwa-sesion-entidad-plan.md`, «Locks»): editar una sesión o sus secretos toma `FOR NO KEY UPDATE`
(el id es inmutable), que no choca con el `FOR KEY SHARE` que toma la FK al escribir un sistema. `eliminar_sesion` toma
`FOR UPDATE`; si igual choca con la edición de un miembro (RESTRICT o deadlock `40P01`), responde 409
`sesion_con_miembros`, nunca 500.

Reglas:
- el id sigue `ID_RE`, es inmutable y no puede ser el de un sistema ni el de una ruta heredada (`id_en_uso`);
- cambiar `base_url` borra `owa_api_key` (OpenWA la recibe en cada llamada) salvo que venga una nueva; con la sesión
  habilitada y sin la nueva, 409 `base_url_requiere_token`;
- con miembros, cambiar `base_url`/`session_id`, deshabilitarla, quitar la ruta heredada o borrar un secreto de una
  sesión habilitada exige `confirmar` (409 `sesion_con_miembros` con la lista);
- la ruta heredada solo se quita (la escribe la migración); `eliminar_sesion` solo sin miembros.
"""

import re
from collections.abc import Mapping

from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from asistente.core.canales.config import SECRETOS_SESION, SesionOpenWAConfig
from asistente.sistemas.cifrado import Cifrador, huella
from asistente.sistemas.escritura import (
    SECRETO_MAX,
    ErrorEscritura,
    _auditar,
    _errores,
    bloquear_id,
    restriccion,
)
from asistente.sistemas.registro import ID_RE
from asistente.sistemas.registro_bd import incrementar_version
from asistente.store.models import CanalSesion, CanalSesionSecreto, SistemaRegistro

WEBHOOK_MIN = 16  # caracteres de `owa_webhook_secret`
_ID = re.compile(ID_RE)
CAMBIOS = {"nombre", "habilitada", "config", "ruta_heredada"}


def objetivo(sesion_id: str) -> str:
    return f"sesion:{sesion_id}"


def ruta_webhook(sesion_id: str) -> str:
    return f"/canal/sesion/{sesion_id}/webhook"


def _validar_config(config: Mapping) -> SesionOpenWAConfig:
    try:
        return SesionOpenWAConfig.model_validate(config)
    except ValidationError as e:
        raise ErrorEscritura(422, "config_invalida", _errores(e)) from None


def _config_json(cfg: SesionOpenWAConfig) -> dict:
    return cfg.model_dump(mode="json", exclude_none=True)


def _validar_secreto(campo: str, valor: str) -> None:
    if campo not in SECRETOS_SESION:
        raise ErrorEscritura(422, "campo_desconocido")
    if not valor or valor != valor.strip() or len(valor) > SECRETO_MAX or not valor.isprintable():
        raise ErrorEscritura(422, "secreto_invalido")
    if campo == "owa_webhook_secret" and len(valor) < WEBHOOK_MIN:
        raise ErrorEscritura(422, "secreto_corto", {"minimo": WEBHOOK_MIN})


async def _bloquear(s: AsyncSession, sesion_id: str, *, borrar: bool = False) -> CanalSesion:
    q = select(CanalSesion).where(CanalSesion.id == sesion_id).execution_options(populate_existing=True)
    fila = (await s.execute(q.with_for_update() if borrar else q.with_for_update(key_share=True))).scalar_one_or_none()
    if fila is None:
        raise ErrorEscritura(404, "sesion_inexistente")
    return fila


def _exigir_version(fila: CanalSesion, version: int) -> None:
    if fila.version != version:
        raise ErrorEscritura(409, "version_obsoleta", {"version": fila.version})


async def _miembros(s: AsyncSession, sesion_id: str) -> list[dict]:
    filas = (await s.execute(select(SistemaRegistro.id, SistemaRegistro.nombre, SistemaRegistro.canal_prefijo,
                                    SistemaRegistro.habilitado)
                             .where(SistemaRegistro.canal_sesion_id == sesion_id).order_by(SistemaRegistro.id))).all()
    return [{"id": f.id, "nombre": f.nombre, "prefijo": f.canal_prefijo, "habilitado": f.habilitado} for f in filas]


def _con_miembros(miembros: list[dict]) -> ErrorEscritura:
    return ErrorEscritura(409, "sesion_con_miembros", {"miembros": [m["id"] for m in miembros]})


async def _secretos(s: AsyncSession, sesion_id: str) -> dict[str, CanalSesionSecreto]:
    filas = (await s.execute(select(CanalSesionSecreto).where(CanalSesionSecreto.sesion_id == sesion_id)
                             .execution_options(populate_existing=True))).scalars()
    return {f.campo: f for f in filas}


async def _guardar(s: AsyncSession, cifrador: Cifrador, sesion_id: str, campo: str, valor: str, por: str) -> None:
    c = cifrador.cifrar_sesion(sesion_id, campo, valor)
    vals = {"sesion_id": sesion_id, "campo": campo, "kid": c.kid, "nonce": c.nonce, "cifrado": c.cifrado,
            "huella": huella(valor), "actualizado_por": por}
    await s.execute(pg_insert(CanalSesionSecreto).values(**vals).on_conflict_do_update(
        index_elements=["sesion_id", "campo"],
        set_={k: v for k, v in vals.items() if k not in ("sesion_id", "campo")} | {"actualizado_en": func.now()}))


def visible(f: CanalSesion) -> dict:
    """Lo que se audita y se muestra de una sesión: sin secretos."""
    return {"nombre": f.nombre, "habilitada": f.habilitada, "config": dict(f.config), "ruta_heredada": f.ruta_heredada}


def _vista(f: CanalSesion, secretos: Mapping[str, CanalSesionSecreto], miembros: list[dict]) -> dict:
    return {
        "id": f.id, "version": f.version, **visible(f), "proveedor": f.proveedor,
        "webhook": ruta_webhook(f.id), "webhook_heredado": f"/canal/{f.ruta_heredada}/webhook" if f.ruta_heredada else None,
        "secretos": {c: ({"configurado": True, "huella": secretos[c].huella,
                          "actualizado_en": secretos[c].actualizado_en.isoformat()}
                         if c in secretos else {"configurado": False}) for c in SECRETOS_SESION},
        "miembros": miembros,
        "actualizado_en": f.actualizado_en.isoformat() if f.actualizado_en else None,
        "actualizado_por": f.actualizado_por,
    }


def _nuevos(secretos: Mapping[str, str | None] | None, cifrador: Cifrador | None) -> dict[str, str]:
    nuevos = {c: v for c, v in (secretos or {}).items() if v is not None}
    for campo, valor in nuevos.items():
        _validar_secreto(campo, valor)
    if nuevos and cifrador is None:
        raise ErrorEscritura(503, "sin_claves_maestras")
    return nuevos


# --- lectura ---

async def listar(sesiones: async_sessionmaker[AsyncSession]) -> list[dict]:
    async with sesiones() as s:
        filas = (await s.execute(select(CanalSesion).order_by(CanalSesion.id))).scalars().all()
        campos = (await s.execute(select(CanalSesionSecreto.sesion_id, CanalSesionSecreto.campo))).all()
        miembros = {f.id: await _miembros(s, f.id) for f in filas}
    por: dict[str, set[str]] = {}
    for sid, campo in campos:
        por.setdefault(sid, set()).add(campo)
    return [{"id": f.id, "nombre": f.nombre, "habilitada": f.habilitada, "version": f.version,
             "config": dict(f.config), "secretos": sorted(por.get(f.id, set())), "miembros": miembros[f.id],
             "webhook": ruta_webhook(f.id), "ruta_heredada": f.ruta_heredada} for f in filas]


async def leer(sesiones: async_sessionmaker[AsyncSession], sesion_id: str) -> dict:
    async with sesiones() as s:
        fila = await s.get(CanalSesion, sesion_id)
        if fila is None:
            raise ErrorEscritura(404, "sesion_inexistente")
        return _vista(fila, await _secretos(s, sesion_id), await _miembros(s, sesion_id))


# --- escritura ---

async def crear_sesion(sesiones: async_sessionmaker[AsyncSession], cifrador: Cifrador | None, sesion_id: str,
                       nombre: str, config: Mapping, *, habilitada: bool = True,
                       secretos: Mapping[str, str | None] | None = None, por: str, ip: str | None = None) -> dict:
    if not _ID.match(sesion_id):
        raise ErrorEscritura(422, "id_invalido")
    if not nombre or len(nombre) > 200 or nombre != nombre.strip():
        raise ErrorEscritura(422, "nombre_invalido")
    cfg = _validar_config(config)
    nuevos = _nuevos(secretos, cifrador)
    async with sesiones() as s, s.begin():
        await bloquear_id(s, sesion_id)
        if (await s.execute(select(CanalSesion.id).where(or_(
                CanalSesion.id == sesion_id, CanalSesion.ruta_heredada == sesion_id)))).first() is not None:
            existe = await s.get(CanalSesion, sesion_id)
            raise ErrorEscritura(409, "sesion_existente" if existe else "id_en_uso")
        if await s.get(SistemaRegistro, sesion_id) is not None:
            raise ErrorEscritura(409, "id_en_uso")
        fila = CanalSesion(id=sesion_id, nombre=nombre, proveedor="openwa", habilitada=habilitada,
                           config=_config_json(cfg), version=1, actualizado_por=por)
        s.add(fila)
        try:
            await s.flush()
        except IntegrityError:
            raise ErrorEscritura(409, "sesion_existente") from None
        for campo, valor in nuevos.items():
            await _guardar(s, cifrador, sesion_id, campo, valor, por)  # type: ignore[arg-type]
        await incrementar_version(s)
        _auditar(s, por, "sesion_crear", objetivo(sesion_id), despues=visible(fila), ip=ip)
        if nuevos:
            _auditar(s, por, "sesion_secreto", objetivo(sesion_id), despues={"cargados": sorted(nuevos)}, ip=ip)
        await s.flush()
        await s.refresh(fila)
        return _vista(fila, await _secretos(s, sesion_id), [])


async def actualizar_sesion(sesiones: async_sessionmaker[AsyncSession], cifrador: Cifrador | None, sesion_id: str,
                            cuerpo: Mapping, version: int, *, confirmar: bool = False,
                            secretos: Mapping[str, str | None] | None = None, por: str,
                            ip: str | None = None) -> dict:
    """PUT: `nombre`, `habilitada`, `config` (completa) y, opcionalmente, `ruta_heredada: null` para quitarla."""
    if set(cuerpo) - CAMBIOS:
        raise ErrorEscritura(422, "campo_reservado")
    nuevos = _nuevos(secretos, cifrador)
    async with sesiones() as s, s.begin():
        fila = await _bloquear(s, sesion_id)
        _exigir_version(fila, version)
        antes = visible(fila)
        nombre = cuerpo.get("nombre", fila.nombre)
        if not isinstance(nombre, str) or not nombre or len(nombre) > 200 or nombre != nombre.strip():
            raise ErrorEscritura(422, "nombre_invalido")
        habilitada = cuerpo.get("habilitada", fila.habilitada)
        if not isinstance(habilitada, bool):
            raise ErrorEscritura(422, "config_invalida")
        cfg = _validar_config(cuerpo.get("config", fila.config))
        ruta = fila.ruta_heredada
        if "ruta_heredada" in cuerpo and cuerpo["ruta_heredada"] != fila.ruta_heredada:
            if cuerpo["ruta_heredada"] is not None:  # solo se quita: la escribe la migración
                raise ErrorEscritura(422, "campo_reservado")
            ruta = None
        cfg_antes = fila.config
        cambia_conexion = (cfg.base_url, cfg.session_id) != (cfg_antes.get("base_url"), cfg_antes.get("session_id"))
        miembros = await _miembros(s, sesion_id)
        if miembros and not confirmar and (cambia_conexion or (fila.habilitada and not habilitada)
                                           or (fila.ruta_heredada and ruta is None)):
            raise _con_miembros(miembros)
        presentes = await _secretos(s, sesion_id)
        borrar = set()
        if cfg.base_url != cfg_antes.get("base_url") and "owa_api_key" not in nuevos:
            if habilitada:
                raise ErrorEscritura(409, "base_url_requiere_token")
            borrar.add("owa_api_key")
        fila.nombre, fila.habilitada, fila.config, fila.ruta_heredada = nombre, habilitada, _config_json(cfg), ruta
        fila.version += 1
        fila.actualizado_por, fila.actualizado_en = por, func.now()
        borrados = sorted(c for c in borrar if c in presentes)
        if borrados:
            await s.execute(delete(CanalSesionSecreto).where(
                CanalSesionSecreto.sesion_id == sesion_id, CanalSesionSecreto.campo.in_(borrados)))
        for campo, valor in nuevos.items():
            await _guardar(s, cifrador, sesion_id, campo, valor, por)  # type: ignore[arg-type]
        await incrementar_version(s)
        _auditar(s, por, "sesion_actualizar", objetivo(sesion_id), antes=antes, despues=visible(fila), ip=ip)
        if nuevos or borrados:
            _auditar(s, por, "sesion_secreto", objetivo(sesion_id),
                     despues={"cargados": sorted(nuevos), "borrados": borrados}, ip=ip)
        await s.flush()
        await s.refresh(fila)
        return _vista(fila, await _secretos(s, sesion_id), miembros)


async def guardar_secreto_sesion(sesiones: async_sessionmaker[AsyncSession], cifrador: Cifrador | None,
                                 sesion_id: str, campo: str, valor: str, version: int, *, por: str,
                                 ip: str | None = None) -> dict:
    _validar_secreto(campo, valor)
    if cifrador is None:
        raise ErrorEscritura(503, "sin_claves_maestras")
    async with sesiones() as s, s.begin():
        fila = await _bloquear(s, sesion_id)
        _exigir_version(fila, version)
        await _guardar(s, cifrador, sesion_id, campo, valor, por)
        fila.version += 1
        fila.actualizado_por, fila.actualizado_en = por, func.now()
        await incrementar_version(s)
        _auditar(s, por, "sesion_secreto", objetivo(sesion_id), despues={"campo": campo, "huella": huella(valor)}, ip=ip)
        await s.flush()
        await s.refresh(fila)
        return _vista(fila, await _secretos(s, sesion_id), await _miembros(s, sesion_id))


async def borrar_secreto_sesion(sesiones: async_sessionmaker[AsyncSession], sesion_id: str, campo: str, version: int,
                                *, confirmar: bool = False, por: str, ip: str | None = None) -> dict:
    if campo not in SECRETOS_SESION:
        raise ErrorEscritura(422, "campo_desconocido")
    async with sesiones() as s, s.begin():
        fila = await _bloquear(s, sesion_id)
        _exigir_version(fila, version)
        if campo not in await _secretos(s, sesion_id):
            raise ErrorEscritura(404, "secreto_inexistente")
        miembros = await _miembros(s, sesion_id)
        if fila.habilitada and miembros and not confirmar:  # deja sin canal a todos sus miembros
            raise _con_miembros(miembros)
        await s.execute(delete(CanalSesionSecreto).where(
            CanalSesionSecreto.sesion_id == sesion_id, CanalSesionSecreto.campo == campo))
        fila.version += 1
        fila.actualizado_por, fila.actualizado_en = por, func.now()
        await incrementar_version(s)
        _auditar(s, por, "sesion_secreto_borrar", objetivo(sesion_id), despues={"campo": campo}, ip=ip)
        await s.flush()
        await s.refresh(fila)
        return _vista(fila, await _secretos(s, sesion_id), miembros)


async def eliminar_sesion(sesiones: async_sessionmaker[AsyncSession], sesion_id: str, version: int, *, por: str,
                          ip: str | None = None) -> dict:
    """Solo sin miembros. Sus secretos caen en cascada."""
    try:
        async with sesiones() as s, s.begin():
            fila = await _bloquear(s, sesion_id, borrar=True)
            _exigir_version(fila, version)
            if miembros := await _miembros(s, sesion_id):
                raise _con_miembros(miembros)
            antes = visible(fila)
            await s.execute(delete(CanalSesion).where(CanalSesion.id == sesion_id))
            await s.flush()  # la RESTRICT de `sistema` salta aquí si un miembro llegó en carrera
            await incrementar_version(s)
            _auditar(s, por, "sesion_eliminar", objetivo(sesion_id), antes=antes, ip=ip)
    except IntegrityError as e:
        if restriccion(e) == "fk_sistema_canal_sesion":
            raise ErrorEscritura(409, "sesion_con_miembros", {"miembros": []}) from None
        raise
    except DBAPIError as e:
        if getattr(getattr(e.orig, "__cause__", None), "sqlstate", None) == "40P01" or "40P01" in str(e.orig):
            raise ErrorEscritura(409, "sesion_con_miembros", {"miembros": []}) from None
        raise
    return {"ok": True, "id": sesion_id}
