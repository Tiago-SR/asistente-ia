"""Registro de mensajes de los canales de mensajería (sin contenido)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from asistente.store.models import CanalMensaje, CanalVinculo


class MensajesCanal:
    def __init__(self, sesiones: async_sessionmaker[AsyncSession]) -> None:
        self._sesiones = sesiones

    async def registrar_entrada(self, sistema_id: str, mid: str, contacto: str, tipo: str) -> bool:
        """True si es nuevo; False si el proveedor lo reenvió (no se responde dos veces)."""
        async with self._sesiones.begin() as s:
            r = await s.execute(pg_insert(CanalMensaje).values(
                sistema_id=sistema_id, id=mid, contacto=contacto, direccion="entrada", tipo=tipo)
                .on_conflict_do_nothing())
            return r.rowcount == 1

    async def registrar_salida(self, sistema_id: str, mid: str, contacto: str, tipo: str) -> None:
        """Un mensaje que enviamos: su estado (sent, delivered, failed) llega después por el webhook."""
        async with self._sesiones.begin() as s:
            await s.execute(pg_insert(CanalMensaje).values(
                sistema_id=sistema_id, id=mid, contacto=contacto, direccion="salida", tipo=tipo, estado="enviado")
                .on_conflict_do_nothing())

    async def actualizar_estado(self, sistema_id: str, mid: str, estado: str, error: str | None = None) -> None:
        async with self._sesiones.begin() as s:
            await s.execute(update(CanalMensaje).where(
                CanalMensaje.sistema_id == sistema_id, CanalMensaje.id == mid).values(estado=estado, error=error))

    async def fallidos(self, sistema_id: str, desde: datetime, limite: int = 20) -> list[CanalMensaje]:
        """Salientes que el proveedor reportó como fallidos, del más nuevo al más viejo."""
        async with self._sesiones() as s:
            return list((await s.execute(select(CanalMensaje).where(
                CanalMensaje.sistema_id == sistema_id, CanalMensaje.direccion == "salida",
                CanalMensaje.estado == "fallido", CanalMensaje.creado_en >= desde)
                .order_by(CanalMensaje.creado_en.desc()).limit(limite))).scalars())

    async def purgar(self, dias: int) -> int:
        """Quita los registros viejos: la deduplicación solo necesita el plazo de reintento del proveedor."""
        async with self._sesiones.begin() as s:
            r = await s.execute(delete(CanalMensaje).where(CanalMensaje.creado_en < datetime.now(UTC) - timedelta(days=dias)))
            return r.rowcount


_NUNCA = datetime.min.replace(tzinfo=UTC)


def _orden_activo(v: CanalVinculo) -> tuple[datetime, datetime, str]:
    """El activo es el último elegido; sin elección, el último usado. El id desempata de forma estable."""
    return (v.elegido_en or _NUNCA, v.ultimo_uso or _NUNCA, v.sistema_id)


class VinculosCanal:
    """Qué contactos están vinculados en cada sistema. No es autoritativo (lo es el sistema anfitrión): evita
    consultarle por cada número desconocido y deja pasar solo a quien ya vinculó."""

    def __init__(self, sesiones: async_sessionmaker[AsyncSession]) -> None:
        self._sesiones = sesiones

    async def activo(self, sistema_id: str, contacto: str) -> bool:
        async with self._sesiones() as s:
            q = select(CanalVinculo.activo).where(
                CanalVinculo.sistema_id == sistema_id, CanalVinculo.contacto == contacto)
            return bool((await s.execute(q)).scalar())

    async def guardar(self, sistema_id: str, contacto: str) -> None:
        """Alta o re-vinculación: el vínculo empieza de cero (fechas y usuario), el sistema dirá quién es. En una
        sesión compartida, el sistema recién vinculado pasa a ser el activo del número."""
        async with self._sesiones.begin() as s:
            await s.execute(pg_insert(CanalVinculo).values(sistema_id=sistema_id, contacto=contacto, activo=True,
                                                           elegido_en=func.now())
                            .on_conflict_do_update(index_elements=["sistema_id", "contacto"],
                                                   set_={"activo": True, "ultimo_uso": func.now(),
                                                         "creado_en": func.now(), "usuario_ref": None,
                                                         "elegido_en": func.now()}))

    async def activos_de(self, contacto: str, sistemas: list[str] | tuple[str, ...]) -> list[CanalVinculo]:
        """Vínculos activos del número entre los sistemas de una sesión, del activo al menos reciente (ver `activo_de`)."""
        if not sistemas:
            return []
        async with self._sesiones() as s:
            filas = list((await s.execute(select(CanalVinculo).where(
                CanalVinculo.contacto == contacto, CanalVinculo.sistema_id.in_(list(sistemas)),
                CanalVinculo.activo.is_(True)))).scalars())
        return sorted(filas, key=_orden_activo, reverse=True)

    async def elegir(self, sistema_id: str, contacto: str) -> None:
        """El número pasa a hablar con este sistema (CAMBIAR o aviso enviado). No toca `ultimo_uso` (vigencia)."""
        await self._poner(sistema_id, contacto, elegido_en=func.now())

    async def vigente(self, sistema_id: str, contacto: str, usuario_ref: str) -> bool:
        """¿Hay un vínculo activo de este usuario que el sistema anfitrión aún daría por bueno? Mismos plazos que
        CAN-08 (90 días desde el alta, 30 sin uso). No llama al sistema ni cuenta como uso."""
        ahora = datetime.now(UTC)
        async with self._sesiones() as s:
            q = select(CanalVinculo.contacto).where(
                CanalVinculo.sistema_id == sistema_id, CanalVinculo.contacto == contacto,
                CanalVinculo.activo.is_(True), CanalVinculo.usuario_ref == usuario_ref,
                CanalVinculo.ultimo_uso > ahora - timedelta(days=30),
                CanalVinculo.creado_en > ahora - timedelta(days=90))
            return (await s.execute(q)).first() is not None

    async def identificar(self, sistema_id: str, contacto: str, usuario_ref: str) -> None:
        """El sistema emitió un token para este número: aprende de quién es (el uso se marca aparte, con `tocar`)."""
        await self._poner(sistema_id, contacto, usuario_ref=usuario_ref)

    async def listar(self, sistema_id: str) -> list[CanalVinculo]:
        async with self._sesiones() as s:
            return list((await s.execute(select(CanalVinculo).where(CanalVinculo.sistema_id == sistema_id)
                                         .order_by(CanalVinculo.ultimo_uso.desc()))).scalars())

    async def desactivar(self, sistema_id: str, contacto: str) -> bool:
        """True solo si estaba activo: de dos mensajes a la vez, uno solo se entera de que lo desactivó."""
        async with self._sesiones.begin() as s:
            res = await s.execute(update(CanalVinculo).where(
                CanalVinculo.sistema_id == sistema_id, CanalVinculo.contacto == contacto,
                CanalVinculo.activo.is_(True)).values(activo=False))
            return res.rowcount == 1

    async def reactivar(self, sistema_id: str, contacto: str) -> bool:
        """Reactiva solo un vínculo existente, sin alterar sus fechas ni crear otro."""
        async with self._sesiones.begin() as s:
            r = await s.execute(update(CanalVinculo).where(
                CanalVinculo.sistema_id == sistema_id, CanalVinculo.contacto == contacto).values(activo=True))
            return r.rowcount == 1

    async def tocar(self, sistema_id: str, contacto: str) -> datetime | None:
        """Marca el uso y devuelve el anterior (None si no hay vínculo)."""
        async with self._sesiones.begin() as s:
            donde = (CanalVinculo.sistema_id == sistema_id, CanalVinculo.contacto == contacto)
            previo = (await s.execute(select(CanalVinculo.ultimo_uso).where(*donde))).scalar()
            await s.execute(update(CanalVinculo).where(*donde).values(ultimo_uso=func.now()))
            return previo

    async def _poner(self, sistema_id: str, contacto: str, **valores) -> None:
        async with self._sesiones.begin() as s:
            await s.execute(update(CanalVinculo).where(
                CanalVinculo.sistema_id == sistema_id, CanalVinculo.contacto == contacto).values(**valores))

    async def purgar(self, sistema_id: str, retencion_dias: int, inactivo_dias: int = 30) -> int:
        """Sin uso en `retencion_dias` (o desactivados y sin uso en `inactivo_dias`): quien siga puede vincular de nuevo."""
        ahora = datetime.now(UTC)
        async with self._sesiones.begin() as s:
            r = await s.execute(delete(CanalVinculo).where(
                CanalVinculo.sistema_id == sistema_id,
                or_(CanalVinculo.ultimo_uso < ahora - timedelta(days=retencion_dias),
                    (CanalVinculo.activo.is_(False)) & (CanalVinculo.ultimo_uso < ahora - timedelta(days=inactivo_dias)))))
            return r.rowcount
