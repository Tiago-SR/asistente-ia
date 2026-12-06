"""Registro de proveedores de canal (strategy): `canal_mensajeria.proveedor` elige la clase. Solo los canales que
son de un sistema (Meta); OpenWA es de una sesión y lo arma `api/canal.canal_de_sesion`."""

from collections.abc import Callable

import httpx

from asistente.core.canales.base import Canal
from asistente.core.canales.config import ConfigCanal
from asistente.core.canales.meta import CanalMeta

PROVEEDORES = {"meta": CanalMeta}


def para(cfg: ConfigCanal | None, secreto: Callable[[str], str | None],
         http: httpx.AsyncClient | None) -> Canal | None:
    """El canal propio de un sistema (`cfg` = su `canal_mensajeria`), o None si no tiene, es de una sesión (OpenWA) o le
    faltan secretos. Barato: se arma en cada uso."""
    if cfg is None or cfg.proveedor not in PROVEEDORES:
        return None
    return PROVEEDORES[cfg.proveedor].crear(cfg, secreto, http)
