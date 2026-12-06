"""Registro de sistemas en Postgres: lectura coherente, sondeo entre réplicas y operaciones de escritura.

Auth, conector y CORS nunca consultan la BD: leen la copia en memoria de `RegistroSistemas`, que esta fuente
reemplaza de golpe. Cada cambio incrementa `registro_version` en la misma transacción; cada réplica la sondea
cada pocos segundos y recarga si cambió. Si la BD cae en marcha se conserva la última copia buena.
"""

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from asistente.sistemas.cifrado import Cifrado, Cifrador, ErrorCifrado, ambito_sesion, huella
from asistente.sistemas.registro import (
    CAMPOS_SECRETOS,
    EntradaRegistro,
    EntradaSesion,
    RegistroSistemas,
    Sistema,
    entradas_desde_yaml,
    validar_sistema,
)
from asistente.store.models import (
    CanalSesion,
    CanalSesionSecreto,
    RegistroVersion,
    SistemaRegistro,
    SistemaSecreto,
    ToolEstado,
)

log = logging.getLogger(__name__)

# Columnas propias: no se repiten dentro de `config` (JSONB), así hay una sola fuente para cada dato.
_FUERA_DE_CONFIG = {"id", "nombre", "habilitado", "acciones_habilitadas", "tool_estado",
                   "destructivas_aprobadas"}
INTERVALO_SONDEO_S = 5.0


# La membresía en una sesión de mensajería tiene columnas propias (`canal_sesion_id`, `canal_prefijo`).
_CANAL_EN_COLUMNAS = {"sesion", "prefijo"}


def config_json(sistema: Sistema) -> dict:
    """Lo que va al JSONB `config` de un sistema: todo menos lo que tiene columna o tabla propia."""
    excluir: dict = {k: True for k in _FUERA_DE_CONFIG}
    if sistema.canal_mensajeria is not None and sistema.canal_mensajeria.proveedor == "openwa":
        excluir["canal_mensajeria"] = _CANAL_EN_COLUMNAS
    return sistema.model_dump(mode="json", exclude=excluir, exclude_none=True)


def columnas_canal(sistema: Sistema) -> tuple[str | None, str | None]:
    """(`canal_sesion_id`, `canal_prefijo`) de un sistema: su sesión y prefijo si usa OpenWA."""
    cm = sistema.canal_mensajeria
    if cm is None or cm.proveedor != "openwa":
        return None, None
    return cm.sesion, cm.prefijo


def config_de_fila(f: SistemaRegistro) -> dict:
    """La config canónica de una fila: el JSONB más las columnas (`id`, `nombre`, `habilitado` y la membresía en la
    sesión de mensajería en `canal_mensajeria.{sesion, prefijo}`). Así un GET→PUT sin cambios es idempotente."""
    config = {**f.config, "id": f.id, "nombre": f.nombre, "habilitado": f.habilitado}
    cm = config.get("canal_mensajeria")
    if f.canal_sesion_id is not None and isinstance(cm, dict):
        config["canal_mensajeria"] = {**cm, "sesion": f.canal_sesion_id, "prefijo": f.canal_prefijo}
    return config


class ErrorRegistro(Exception):
    """Operación de registro rechazada (datos inválidos, BD no vacía, conflicto de versión...)."""


async def incrementar_version(s: AsyncSession) -> None:
    """Debe llamarse en la misma transacción que cualquier cambio al registro."""
    await s.execute(
        pg_insert(RegistroVersion)
        .values(id=1, version=1)
        .on_conflict_do_update(index_elements=["id"], set_={"version": RegistroVersion.version + 1})
    )


async def version_actual(sesiones: async_sessionmaker[AsyncSession]) -> int:
    async with sesiones() as s:
        return (await s.execute(select(RegistroVersion.version).where(RegistroVersion.id == 1))).scalar() or 0


async def leer_registro(
    sesiones: async_sessionmaker[AsyncSession], cifrador: Cifrador | None
) -> tuple[int, list[EntradaRegistro], list[EntradaSesion]]:
    """Versión, sistemas y sesiones de mensajería, leídos en UNA transacción REPEATABLE READ: si no, una réplica
    podría quedarse con una mezcla de dos versiones y no volver a recargar. Un secreto que no descifra deja a ese
    sistema en `errores` (o a esa sesión en error); no tumba al resto."""
    async with sesiones() as s:
        await s.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        version = (await s.execute(select(RegistroVersion.version).where(RegistroVersion.id == 1))).scalar() or 0
        filas = (await s.execute(select(SistemaRegistro).order_by(SistemaRegistro.id))).scalars().all()
        secretos = (await s.execute(select(SistemaSecreto))).scalars().all()
        tools = (await s.execute(select(ToolEstado))).scalars().all()
        filas_sesion = (await s.execute(select(CanalSesion).order_by(CanalSesion.id))).scalars().all()
        secretos_sesion = (await s.execute(select(CanalSesionSecreto))).scalars().all()

    por_secreto: dict[str, list[SistemaSecreto]] = {}
    for x in secretos:
        por_secreto.setdefault(x.sistema_id, []).append(x)
    por_tool: dict[str, dict[str, bool]] = {}
    aprobadas: dict[str, dict[str, str]] = {}
    for t in tools:
        por_tool.setdefault(t.sistema_id, {})[t.tool] = t.habilitada
        if t.aprobada_huella:
            aprobadas.setdefault(t.sistema_id, {})[t.tool] = t.aprobada_huella

    entradas = []
    for f in filas:
        config = {**config_de_fila(f), "tool_estado": por_tool.get(f.id, {}),
                  "destructivas_aprobadas": aprobadas.get(f.id, {})}
        claves: dict[str, str] = {}
        error = None
        for x in por_secreto.get(f.id, []):
            if x.campo not in CAMPOS_SECRETOS:  # p. ej. `owa_*` sueltos de antes de 0019: no son de ningún sistema
                continue
            try:
                if cifrador is None:
                    raise ErrorCifrado("no hay claves maestras (ASISTENTE_CLAVES_MAESTRAS)")
                claves[x.campo] = cifrador.descifrar(f.id, x.campo, Cifrado(x.kid, x.nonce, x.cifrado))
            except ErrorCifrado as e:
                error = f"secreto {x.campo!r}: {e}"
                break
        entradas.append(EntradaRegistro(f.id, config, claves, error))
    return version, entradas, _sesiones_de(filas_sesion, secretos_sesion, cifrador)


def _sesiones_de(filas: list[CanalSesion], secretos: list[CanalSesionSecreto],
                 cifrador: Cifrador | None) -> list[EntradaSesion]:
    por_sesion: dict[str, list[CanalSesionSecreto]] = {}
    for x in secretos:
        por_sesion.setdefault(x.sesion_id, []).append(x)
    salida = []
    for f in filas:
        claves: dict[str, str] = {}
        error = None
        for x in por_sesion.get(f.id, []):
            try:
                if cifrador is None:
                    raise ErrorCifrado("no hay claves maestras (ASISTENTE_CLAVES_MAESTRAS)")
                claves[x.campo] = cifrador.descifrar_sesion(f.id, x.campo, Cifrado(x.kid, x.nonce, x.cifrado))
            except ErrorCifrado as e:
                error = f"secreto {x.campo!r}: {e}"
                break
        salida.append(EntradaSesion(f.id, f.nombre, f.habilitada, f.config, claves, error, f.ruta_heredada))
    return salida


class FuenteBD:
    """Alimenta a un `RegistroSistemas` desde la BD y lo mantiene al día."""

    def __init__(
        self, registro: RegistroSistemas, sesiones: async_sessionmaker[AsyncSession],
        cifrador: Cifrador | None, intervalo_s: float = INTERVALO_SONDEO_S,
    ) -> None:
        self._registro = registro
        self._sesiones = sesiones
        self._cifrador = cifrador
        self._intervalo_s = intervalo_s
        self.version: int | None = None
        self.listo = False  # readiness: nunca se sirve un registro vacío «por defecto»
        registro.fuente_bd = self

    async def cargar(self) -> None:
        version, entradas, sesiones = await leer_registro(self._sesiones, self._cifrador)
        self._registro.aplicar(entradas, sesiones)
        self.version, self.listo = version, True

    async def sondear(self) -> None:
        if self.version is None or await version_actual(self._sesiones) != self.version:
            await self.cargar()

    async def bucle(self) -> None:
        while True:
            try:
                await self.sondear()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 BD caída: se conserva la última copia buena
                log.error("no se pudo sondear el registro de sistemas: %s", type(e).__name__)
            await asyncio.sleep(self._intervalo_s)


async def importar_yaml(
    sesiones: async_sessionmaker[AsyncSession], cifrador: Cifrador | None, ruta: str | Path,
    env: Mapping[str, str] | None = None, *, reemplazar: bool = False, por: str = "cli",
) -> int:
    """Carga el YAML en la BD resolviendo los `*_env` en este momento. Todo o nada: si una entrada es
    inválida no se escribe nada. Con la BD ya poblada exige `reemplazar`. `acciones_habilitadas` pasa a filas
    de `tool_estado` (mismo comportamiento)."""
    problemas, listos = [], []
    for e in entradas_desde_yaml(ruta, env):
        try:
            if e.error is not None:
                raise ValueError(e.error)
            cm = (e.config or {}).get("canal_mensajeria")
            if isinstance(cm, dict) and cm.get("proveedor") == "openwa":
                raise ValueError("canal_mensajeria con OpenWA: configurarlo desde el panel (la sesión no se importa)")
            listos.append((validar_sistema(e.config or {}, e.secretos), e.secretos))
        except ValueError as ex:  # incluye ValidationError
            problemas.append(f"{e.clave}: {ex}")
    ids = [s.id for s, _ in listos]
    if len(set(ids)) != len(ids):
        problemas.append("ids duplicados en el YAML")
    if problemas:
        raise ErrorRegistro("YAML inválido, no se importó nada:\n" + "\n".join(problemas))
    if any(sec for _, sec in listos) and cifrador is None:
        raise ErrorRegistro("hay secretos que cifrar y falta ASISTENTE_CLAVES_MAESTRAS")

    async with sesiones() as s, s.begin():
        existentes = (await s.execute(select(func.count()).select_from(SistemaRegistro))).scalar_one()
        if existentes and not reemplazar:
            raise ErrorRegistro(f"la BD ya tiene {existentes} sistema(s); usar --reemplazar para sobrescribir")
        if existentes:
            await s.execute(delete(SistemaRegistro))  # secretos y tool_estado caen en cascada
        for sistema, secretos in listos:
            config = config_json(sistema)
            s.add(SistemaRegistro(id=sistema.id, nombre=sistema.nombre, habilitado=sistema.habilitado,
                                  config=config, actualizado_por=por))  # sin OpenWA: sin columnas de canal
            estados = {n: True for n in sistema.acciones_habilitadas} | sistema.tool_estado
            await s.flush()
            for tool, habilitada in estados.items():
                s.add(ToolEstado(sistema_id=sistema.id, tool=tool, habilitada=habilitada, actualizado_por=por))
            for campo, valor in secretos.items():
                assert cifrador is not None and campo in CAMPOS_SECRETOS
                c = cifrador.cifrar(sistema.id, campo, valor)
                s.add(SistemaSecreto(sistema_id=sistema.id, campo=campo, kid=c.kid, nonce=c.nonce,
                                     cifrado=c.cifrado, huella=huella(valor), actualizado_por=por))
        await incrementar_version(s)
    return len(listos)


def _env_de(sistema_id: str, campo: str) -> str:
    return f"{sistema_id.upper().replace('-', '_')}_{campo.upper()}"


async def exportar_yaml(sesiones: async_sessionmaker[AsyncSession]) -> dict:
    """El registro como YAML (`{"sistemas": [...]}`), SIN secretos: cada secreto presente sale como una
    referencia `*_env` con un nombre derivado, para poder reimportarlo exportando esas variables.
    Un canal OpenWA sale como `{proveedor: openwa, sesion, prefijo, …}` pero la sesión no se exporta (ni se importa:
    `importar_yaml` lo rechaza; se configura desde el panel)."""
    async with sesiones() as s:
        await s.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        filas = (await s.execute(select(SistemaRegistro).order_by(SistemaRegistro.id))).scalars().all()
        campos = (await s.execute(select(SistemaSecreto.sistema_id, SistemaSecreto.campo))).all()
        tools = (await s.execute(select(ToolEstado))).scalars().all()
    presentes: dict[str, set[str]] = {}
    for sid, campo in campos:
        presentes.setdefault(sid, set()).add(campo)
    estado: dict[str, dict[str, bool]] = {}
    for t in tools:
        estado.setdefault(t.sistema_id, {})[t.tool] = t.habilitada

    salida = []
    for f in filas:
        d = {"id": f.id, "nombre": f.nombre, **config_de_fila(f)}  # id y nombre primero
        if f.habilitado:
            d.pop("habilitado")
        if estado.get(f.id):
            d["tool_estado"] = dict(sorted(estado[f.id].items()))
        tiene = presentes.get(f.id, set())
        if "auth_hs256" in tiene:
            d["auth"] = {**d["auth"], "secreto_env": _env_de(f.id, "auth_hs256")}
        if "token_manifiesto" in tiene:
            d["conector"] = {**d["conector"], "token_manifiesto_env": _env_de(f.id, "token_manifiesto")}
        if "token_canal" in tiene:
            d["conector"] = {**d["conector"], "token_canal_env": _env_de(f.id, "token_canal")}
        for campo in ("token_avisos", "token_avisos_anterior"):
            if campo in tiene:
                d["avisos"] = {**(d.get("avisos") or {}), f"{campo}_env": _env_de(f.id, campo)}
        if "llm_api_key" in tiene:
            d["llm"] = {**(d.get("llm") or {}), "api_key_env": _env_de(f.id, "llm_api_key")}
        salida.append(d)
    return {"sistemas": salida}


async def rotar_clave(sesiones: async_sessionmaker[AsyncSession], cifrador: Cifrador) -> int:
    """Re-cifra con la clave activa los secretos (de sistemas y de sesiones) cifrados con otra. Devuelve cuántos rotó.
    Si alguno no descifra no se escribe nada: la clave vieja todavía hace falta."""
    async with sesiones() as s, s.begin():
        filas: list = [(x, x.sistema_id) for x in (await s.execute(select(SistemaSecreto))).scalars().all()]
        filas += [(x, ambito_sesion(x.sesion_id)) for x in (await s.execute(select(CanalSesionSecreto))).scalars().all()]
        rotados = 0
        for x, ambito in filas:
            c = Cifrado(x.kid, x.nonce, x.cifrado)
            if not cifrador.necesita_rotar(c):
                continue
            n = cifrador.rotar(ambito, x.campo, c)  # puede lanzar: aborta toda la transacción
            x.kid, x.nonce, x.cifrado = n.kid, n.nonce, n.cifrado
            rotados += 1
        if rotados:
            await incrementar_version(s)
    return rotados
