"""Registro operativo del canal de mensajería (panel → Mensajería). Sin contenido: metadatos, desenlace y motivo.

El teléfono se guarda como HMAC con una clave del servidor (un sha256 simple se revierte recorriendo los números
posibles) más los últimos 4 dígitos para mostrarlo enmascarado. Quien escribe aquí lo hace como «mejor esfuerzo»:
los llamadores capturan los errores (ver `api/canal_traza.py`)."""

import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from asistente.store.models import CanalEvento, CanalFirmaInvalida

RETENCION_DIAS = 14  # registro operativo: dos fines de semana y un incidente reportado tarde
LOTE = 5000
_NUMERO = re.compile(r"^[0-9]{4}$|^[0-9]{8,15}$")


class RegistroCanal:
    def __init__(self, sesiones: async_sessionmaker[AsyncSession], clave: bytes) -> None:
        self._sesiones, self._clave = sesiones, clave

    def huella(self, contacto: str) -> str:
        return hmac.new(self._clave, contacto.encode(), hashlib.sha256).hexdigest()

    def _contacto(self, contacto: str | None) -> dict:
        if not contacto:
            return {"contacto_hmac": None, "contacto_ult4": None}
        return {"contacto_hmac": self.huella(contacto), "contacto_ult4": contacto[-4:]}

    # --- escritura ---

    async def abrir_entrada(self, sesion_id: str, mensaje_id: str, contacto: str, tipo: str, medio: str | None,
                            sistema_id: str | None = None, detalle: dict | None = None) -> int | None:
        """La fila de una entrada, en `recibido`. None si ya existía (el mismo mensaje no se registra dos veces)."""
        async with self._sesiones.begin() as s:
            return (await s.execute(pg_insert(CanalEvento).values(
                sesion_id=sesion_id, sistema_id=sistema_id, direccion="entrada", tipo=tipo, medio=medio,
                resultado="recibido", mensaje_id=mensaje_id[:128], detalle=detalle, **self._contacto(contacto))
                .on_conflict_do_nothing(index_elements=["sesion_id", "mensaje_id"],
                                        index_where=CanalEvento.direccion == "entrada")
                .returning(CanalEvento.id))).scalar_one_or_none()

    async def cerrar_entrada(self, evento_id: int, **valores) -> None:
        async with self._sesiones.begin() as s:
            await s.execute(update(CanalEvento).where(CanalEvento.id == evento_id)
                            .values(actualizado_en=func.now(), **valores))

    async def reenvio(self, sesion_id: str, mensaje_id: str) -> None:
        """El proveedor volvió a entregar un mensaje ya procesado: no se responde de nuevo, solo se cuenta."""
        async with self._sesiones.begin() as s:
            await s.execute(update(CanalEvento).where(
                CanalEvento.sesion_id == sesion_id, CanalEvento.mensaje_id == mensaje_id[:128],
                CanalEvento.direccion == "entrada").values(reenvios=CanalEvento.reenvios + 1))

    async def salida(self, *, sesion_id: str, sistema_id: str | None, contacto: str | None, tipo: str,
                     resultado: str, motivo: str | None = None, codigo: str | None = None,
                     mensaje_id: str | None = None, respuesta_a: str | None = None, aviso_id: int | None = None,
                     request_id: str | None = None, detalle: dict | None = None) -> None:
        async with self._sesiones.begin() as s:
            await s.execute(pg_insert(CanalEvento).values(
                sesion_id=sesion_id, sistema_id=sistema_id, direccion="salida", tipo=tipo, resultado=resultado,
                motivo=motivo, codigo=codigo, mensaje_id=mensaje_id, respuesta_a=respuesta_a, aviso_id=aviso_id,
                request_id=request_id, detalle=detalle, **self._contacto(contacto)))

    async def firma_invalida(self, sistema_id: str) -> None:
        hora = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        async with self._sesiones.begin() as s:
            await s.execute(pg_insert(CanalFirmaInvalida).values(sistema_id=sistema_id, hora=hora, n=1)
                            .on_conflict_do_update(index_elements=["sistema_id", "hora"],
                                                   set_={"n": CanalFirmaInvalida.n + 1}))

    # --- lectura (panel) ---

    def _alcance(self, sesion: str | None, sistema: str | None):
        """Un sistema ve solo sus filas; las de la sesión (sistema NULL) aparecen solo en la vista de la sesión."""
        if sistema:
            return CanalEvento.sistema_id == sistema
        return CanalEvento.sesion_id == sesion

    def filtro_numero(self, numero: str) -> object | None:
        if not _NUMERO.match(numero):
            return None
        return (CanalEvento.contacto_ult4 == numero if len(numero) == 4
                else CanalEvento.contacto_hmac == self.huella(numero))

    async def listar(self, *, sesion: str | None, sistema: str | None, numero: str | None = None,
                     direccion: str | None = None, tipo: str | None = None, resultado: str | None = None,
                     desde: datetime | None = None, hasta: datetime | None = None,
                     antes_id: int | None = None, limite: int = 50) -> dict:
        limite = max(1, min(limite, 200))
        q = select(CanalEvento).where(self._alcance(sesion, sistema)).order_by(CanalEvento.id.desc()).limit(limite + 1)
        if numero:
            f = self.filtro_numero(numero)
            q = q.where(f if f is not None else False)
        for col, valor in ((CanalEvento.direccion, direccion), (CanalEvento.tipo, tipo),
                           (CanalEvento.resultado, resultado)):
            if valor:
                q = q.where(col == valor)
        if desde:
            q = q.where(CanalEvento.creado_en >= desde)
        if hasta:
            q = q.where(CanalEvento.creado_en < hasta)
        if antes_id:
            q = q.where(CanalEvento.id < antes_id)
        async with self._sesiones() as s:
            filas = list((await s.execute(q)).scalars())
        hay_mas = len(filas) > limite
        filas = filas[:limite]
        return {"eventos": filas, "siguiente": filas[-1].id if hay_mas and filas else None}

    async def resumen(self, *, sesion: str, sistema: str | None) -> dict:
        ahora = datetime.now(UTC)
        d24, h6, atasco = ahora - timedelta(hours=24), ahora - timedelta(hours=6), ahora - timedelta(minutes=5)
        alcance = self._alcance(sesion, sistema)
        E = CanalEvento

        def contar(*cond):
            return func.count().filter(and_(*cond))

        async with self._sesiones() as s:
            r = (await s.execute(select(
                contar(E.direccion == "salida", E.resultado == "fallido").label("salidas_fallidas"),
                contar(E.direccion == "salida", E.resultado == "incierto").label("salidas_inciertas"),
                contar(E.direccion == "salida", E.resultado == "rechazado").label("avisos_rechazados"),
                contar(E.direccion == "entrada", E.resultado == "error").label("entradas_error"),
                contar(E.direccion == "entrada", E.resultado.in_(("descartado", "sin_respuesta"))).label("entradas_descartadas"),
                contar(E.direccion == "entrada").label("entradas"),
                contar(E.direccion == "entrada", E.resultado == "recibido", E.creado_en < atasco).label("atascadas"),
            ).where(alcance, E.creado_en >= d24))).one()
            # La sesión entera: OpenWA entrega (o deja de entregar) para todos sus sistemas a la vez.
            ses = (await s.execute(select(
                func.max(E.creado_en).filter(E.direccion == "entrada").label("ultima_entrada"),
                func.max(E.creado_en).filter(E.direccion == "salida").label("ultima_salida"),
                contar(E.direccion == "entrada", E.creado_en >= h6).label("entradas_6h"),
                contar(E.direccion == "salida", E.resultado == "enviado", E.creado_en >= h6).label("salidas_6h"),
            ).where(E.sesion_id == sesion, E.creado_en >= ahora - timedelta(days=RETENCION_DIAS)))).one()
            firmas = (await s.execute(select(func.coalesce(func.sum(CanalFirmaInvalida.n), 0)).where(
                CanalFirmaInvalida.sistema_id == sesion, CanalFirmaInvalida.hora >= d24))).scalar_one()
        return {**r._asdict(), "ultima_entrada": ses.ultima_entrada, "ultima_salida": ses.ultima_salida,
                "silencio": ses.salidas_6h > 0 and ses.entradas_6h == 0, "firmas_invalidas": int(firmas)}

    # --- purga ---

    async def _borrar(self, *cond) -> int:
        total = 0
        while True:
            async with self._sesiones.begin() as s:
                ids = select(CanalEvento.id).where(*cond).limit(LOTE).scalar_subquery()
                n = (await s.execute(delete(CanalEvento).where(CanalEvento.id.in_(ids)))).rowcount
            total += n
            if n < LOTE:
                return total

    async def purgar(self, sistema_id: str, retencion_dias: int) -> int:
        """Lo del sistema a `min(14, retención)` (con Meta, también lo de su ruta sin sistema)."""
        limite = datetime.now(UTC) - timedelta(days=max(1, min(RETENCION_DIAS, retencion_dias)))
        return await self._borrar(CanalEvento.creado_en < limite, or_(
            CanalEvento.sistema_id == sistema_id,
            and_(CanalEvento.sistema_id.is_(None), CanalEvento.sesion_id == sistema_id)))

    async def purgar_sesion(self, sesion_id: str, retencion_dias: int) -> int:
        """Lo de una sesión de mensajería que no es de ningún sistema (CAMBIAR, prefijo desconocido, sin vínculo con
        2+ miembros), a `min(14, retención)` del miembro con menor retención."""
        limite = datetime.now(UTC) - timedelta(days=max(1, min(RETENCION_DIAS, retencion_dias)))
        return await self._borrar(CanalEvento.creado_en < limite, CanalEvento.sistema_id.is_(None),
                                  CanalEvento.sesion_id == sesion_id)

    async def purgar_viejos(self) -> int:
        """Tope global (sistemas dados de baja, sesiones sin miembros en el registro) y el contador de firmas."""
        limite = datetime.now(UTC) - timedelta(days=RETENCION_DIAS)
        n = await self._borrar(CanalEvento.creado_en < limite)
        async with self._sesiones.begin() as s:
            await s.execute(delete(CanalFirmaInvalida).where(CanalFirmaInvalida.hora < limite))
        return n
