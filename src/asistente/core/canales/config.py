"""Configuración declarativa de los proveedores de canal (sin E/S): el registro de sistemas la importa."""

from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Prefijo del código de vinculación (`VINCULAR <PREFIJO>-XXXXXXXX`): en una sesión compartida elige el sistema.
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


class CanalOpenWAConfig(BaseModel):
    """OpenWA (github.com/rmyndharis/OpenWA, MIT, autoalojado): automatiza WhatsApp Web, NO es la API oficial
    (riesgo de baneo del número). Sin botones: las escrituras de `acciones` se confirman escribiendo un código
    (`1` o `2`). El alta de la sesión (QR) y del webhook en OpenWA es manual (ver README). El host de `base_url` interno debe figurar en ASISTENTE_HOSTS_INTERNOS_PERMITIDOS.

    Sesión propia (`base_url` + `session_id` + secretos `owa_*`) o compartida (`sesion_de`: el id del sistema dueño de la
    sesión, sin `base_url`, `session_id` ni secretos de OpenWA). Ver `whatsapp/openwa-sesion-compartida-plan.md`."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    proveedor: Literal["openwa"]
    base_url: str | None = None
    session_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    sesion_de: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    # Obligatorio en una sesión con invitados (dueño e invitados); único entre los miembros. Lo valida el registro.
    prefijo: str | None = Field(default=None, pattern=PREFIJO_RE)
    # Solo del dueño y solo con invitados: avisos enviados por la sesión en 24 h, sumando todos los sistemas.
    # None = TOPE_AVISOS_SESION (no se guarda el valor por defecto en la config).
    tope_avisos_sesion: int | None = Field(default=None, ge=1, le=10000)
    acciones: tuple[str, ...] = ()
    # Lecturas del sistema que NO se ofrecen por este canal (por defecto todas las habilitadas se ofrecen).
    lecturas_bloqueadas: tuple[str, ...] = ()

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        u = urlsplit(v)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("base_url debe ser http(s) sin usuario, contraseña, query ni fragmento")
        return v

    @model_validator(mode="after")
    def _propia_o_compartida(self) -> "CanalOpenWAConfig":
        propia = self.base_url is not None or self.session_id is not None
        if self.sesion_de is not None and propia:
            raise ValueError("openwa: o sesión propia (base_url y session_id) o sesion_de, no ambas")
        if self.sesion_de is None and (self.base_url is None or self.session_id is None):
            raise ValueError("openwa: faltan base_url y session_id (o sesion_de para usar la sesión de otro sistema)")
        return self

    @property
    def propia(self) -> bool:
        return self.sesion_de is None


ConfigCanal = Annotated[CanalMetaConfig | CanalOpenWAConfig, Field(discriminator="proveedor")]

# Secretos de cada proveedor: solo aplican al sistema que lo elige.
SECRETOS_CANAL: dict[str, tuple[str, ...]] = {
    "meta": ("wa_token", "wa_app_secret", "wa_verify_token"),
    "openwa": ("owa_api_key", "owa_webhook_secret"),
}


def secretos_de(cfg: dict | None) -> tuple[str, ...]:
    """Secretos del canal que aplican a esta config (JSON): un invitado de una sesión OpenWA no tiene los `owa_*`."""
    cfg = cfg or {}
    if cfg.get("proveedor") == "openwa" and cfg.get("sesion_de"):
        return ()
    return SECRETOS_CANAL.get(cfg.get("proveedor"), ())
