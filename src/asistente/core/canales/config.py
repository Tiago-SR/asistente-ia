"""Configuración declarativa de los proveedores de canal (sin E/S): el registro de sistemas la importa."""

from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Prefijo del código de vinculación (`VINCULAR <PREFIJO>-XXXXXXXX`): en la sesión elige el sistema. Único entre sistemas.
PREFIJO_RE = r"^[A-Z]{2,8}$"
TOPE_AVISOS_SESION = 200


class CanalMetaConfig(BaseModel):
    """WhatsApp Cloud API (Meta). Los secretos van aparte (`SECRETOS_CANAL["meta"]`). Una App de Meta por sistema:
    el webhook es por App y el número se filtra por `phone_number_id`."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    proveedor: Literal["meta"]
    phone_number_id: str = Field(pattern=r"^\d{5,32}$")
    graph_version: str = Field(default="v23.0", pattern=r"^v\d{1,3}\.\d{1,3}$")
    # Escrituras que el modelo puede proponer por este canal (aparte de `acciones_habilitadas`). Vacío = solo lectura.
    acciones: tuple[str, ...] = ()
    # Lecturas del sistema que NO se ofrecen por este canal (por defecto todas las habilitadas se ofrecen).
    lecturas_bloqueadas: tuple[str, ...] = ()


def _base_url_openwa(v: str) -> str:
    u = urlsplit(v)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError("base_url debe ser http(s) sin usuario, contraseña, query ni fragmento")
    return v


class CanalOpenWAConfig(BaseModel):
    """OpenWA (github.com/rmyndharis/OpenWA, MIT, autoalojado): automatiza WhatsApp Web, NO es la API oficial
    (riesgo de baneo del número). Sin botones: las escrituras de `acciones` se confirman escribiendo un código
    (`1` o `2`).

    El sistema se une a una sesión de mensajería (`sesion`, una `canal_sesion`) con su `prefijo`, único entre todos
    los sistemas: `VINCULAR <PREFIJO>-…` elige el sistema dentro de la sesión. La conexión con OpenWA (`base_url`,
    `session_id`, secretos `owa_*`) es de la sesión (`SesionOpenWAConfig`), no del sistema. `sesion` y `prefijo` se
    guardan en columnas de `sistema` (ver `registro_bd.config_de_fila`). Ver `whatsapp/openwa-sesion-entidad-plan.md`."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    proveedor: Literal["openwa"]
    sesion: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    prefijo: str = Field(pattern=PREFIJO_RE)
    acciones: tuple[str, ...] = ()
    # Lecturas del sistema que NO se ofrecen por este canal (por defecto todas las habilitadas se ofrecen).
    lecturas_bloqueadas: tuple[str, ...] = ()


class SesionOpenWAConfig(BaseModel):
    """La conexión de una sesión OpenWA (`canal_sesion.config`). El alta de la sesión (QR) y del webhook en OpenWA es
    manual (ver README). El host de `base_url` interno debe figurar en ASISTENTE_HOSTS_INTERNOS_PERMITIDOS."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    proveedor: Literal["openwa"]
    base_url: str
    session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    # Avisos enviados por la sesión en 24 h, sumando todos sus sistemas; solo aplica con 2 o más miembros.
    # None = TOPE_AVISOS_SESION (no se guarda el valor por defecto en la config).
    tope_avisos_sesion: int | None = Field(default=None, ge=1, le=10000)

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, v: str) -> str:
        return _base_url_openwa(v)


ConfigCanal = Annotated[CanalMetaConfig | CanalOpenWAConfig, Field(discriminator="proveedor")]

# Secretos de cada proveedor: solo aplican al sistema que lo elige. Los de OpenWA son de la sesión (`SECRETOS_SESION`).
SECRETOS_CANAL: dict[str, tuple[str, ...]] = {
    "meta": ("wa_token", "wa_app_secret", "wa_verify_token"),
    "openwa": (),
}
SECRETOS_SESION: tuple[str, ...] = ("owa_api_key", "owa_webhook_secret")


def secretos_de(cfg: dict | None) -> tuple[str, ...]:
    """Secretos del canal que aplican a esta config (JSON) de un sistema."""
    return SECRETOS_CANAL.get((cfg or {}).get("proveedor"), ())
