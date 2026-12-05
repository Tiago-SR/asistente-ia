"""Registro de sistemas (sección 6 del contrato).

El modelo `Sistema` es el canónico: lo que se guarda en la BD (JSONB) y lo que valida el panel. Los secretos
no forman parte de él: viajan aparte (`EntradaRegistro.secretos`), con los campos de `CAMPOS_SECRETOS`, y se
leen con `RegistroSistemas.secreto`.

Hay dos fuentes y nunca conviven en un mismo registro:
- YAML (`config/sistemas.yaml`): un adaptador traduce las referencias `*_env` y resuelve el entorno AL CARGAR.
- BD (`registro_bd.py`): lee las filas cifradas y nunca consulta `os.environ` para secretos de sistema.
Ambas pasan por `validar_sistema`: una sola regla de validación.

Un sistema inválido queda deshabilitado (con el error registrado en `errores`) y el resto sigue funcionando.
"""

import copy
import logging
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from asistente.core import zona
from asistente.core.canales.config import (
    SECRETOS_CANAL,
    CanalOpenWAConfig,
    ConfigCanal,
    secretos_de,
)

log = logging.getLogger(__name__)

ID_RE = r"^[a-z0-9][a-z0-9_-]{0,63}$"


class _Modelo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _url_http(valor: str | None, campo: str) -> str | None:
    """URL saliente editable desde el panel: http(s), con host, y sin credenciales, query ni fragmento (no deben
    colarse secretos en la config, que se audita)."""
    if valor is None:
        return None
    try:
        u = urlsplit(valor)
        host = u.hostname
    except ValueError as e:
        raise ValueError(f"{campo} no es una URL válida") from e
    if u.scheme not in ("http", "https") or not host:
        raise ValueError(f"{campo} debe ser http(s)")
    if u.username is not None or u.password is not None or u.query or u.fragment:
        raise ValueError(f"{campo}: sin usuario, contraseña, query ni fragmento")
    return valor


class AuthConfig(_Modelo):
    """Cómo se verifican los tokens del sistema. La clave HS256 es un secreto (campo `auth_hs256`); la clave
    pública y la URL JWKS no lo son."""

    algoritmo: Literal["RS256", "EdDSA", "HS256"]
    clave_publica: str | None = None  # PEM
    jwks_url: str | None = None
    audiencia: str = "asistente"
    tolerancia_reloj_s: int = Field(default=30, ge=0, le=300)

    @field_validator("jwks_url")
    @classmethod
    def _jwks_url(cls, valor: str | None) -> str | None:
        return _url_http(valor, "jwks_url")

    @model_validator(mode="after")
    def _fuente_de_clave(self) -> Self:
        if self.algoritmo == "HS256":
            if self.clave_publica is not None or self.jwks_url is not None:
                raise ValueError("HS256 usa un secreto compartido: sin clave_publica ni jwks_url")
        elif (self.clave_publica is None) == (self.jwks_url is None):
            raise ValueError("indicar exactamente una fuente de clave: clave_publica o jwks_url")
        return self


class ConectorConfig(_Modelo):
    tipo: Literal["http"] = "http"
    ruta_manifiesto: str = "/asistente/tools"
    ruta_ejecucion: str = "/asistente/tools/{nombre}"
    ruta_propuesta: str = "/asistente/tools/{nombre}/propuesta"
    timeout_s: float = Field(default=20, gt=0, le=120)
    manifiesto_ttl_s: int = Field(default=3600, ge=0)
    max_respuesta_bytes: int = Field(default=50_000, gt=0)

    @model_validator(mode="after")
    def _rutas(self) -> Self:
        if not self.ruta_manifiesto.startswith("/"):
            raise ValueError("ruta_manifiesto debe empezar con /")
        if not self.ruta_ejecucion.startswith("/") or "{nombre}" not in self.ruta_ejecucion:
            raise ValueError("ruta_ejecucion debe empezar con / y contener {nombre}")
        if not self.ruta_propuesta.startswith("/") or "{nombre}" not in self.ruta_propuesta:
            raise ValueError("ruta_propuesta debe empezar con / y contener {nombre}")
        return self


class LLMConfig(_Modelo):
    # Todo es opcional: lo que se omite se hereda de la configuración global (`LLM_*`, `ASISTENTE_MODELO_DEFAULT`),
    # así que `llm: {imagenes: true}` basta para encender solo las imágenes de ese sistema.
    proveedor: str | None = None
    modelo: str | None = None
    base_url: str | None = None  # la clave va aparte, como secreto `llm_api_key`
    # ¿el modelo admite imágenes? None = lo que diga `LLM_IMAGENES`
    imagenes: bool | None = None

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, valor: str | None) -> str | None:
        return _url_http(valor, "llm.base_url")


class LimitesConfig(_Modelo):
    mensajes_por_usuario_min: int = Field(default=10, gt=0)
    mensajes_por_usuario_dia: int = Field(default=200, gt=0)
    tokens_por_mes: int = Field(default=5_000_000, gt=0)
    # Propuestas de tools destructivas por usuario y hora (aparte del tope general de acciones). 0 las bloquea.
    destructivas_por_usuario_hora: int = Field(default=5, ge=0, le=1000)


class AdjuntosConfig(_Modelo):
    """Imágenes adjuntas. None = el techo global (env); el panel nunca puede superarlo (se valida al guardar)."""
    habilitado: bool = True
    max_archivos: int | None = Field(default=None, ge=1)
    max_kb: int | None = Field(default=None, ge=1)


TIPO_AVISO_RE = r"^[a-z][a-z0-9_]{0,63}$"


class AvisosConfig(_Modelo):
    """Avisos salientes iniciados por el sistema anfitrión (`contrato/AVISOS.md`). Apagados por defecto. Los topes
    protegen el número de WhatsApp (OpenWA no es oficial): lo que no cabe espera en cola hasta `caducidad_h`."""

    habilitado: bool = False
    # Whitelist de `tipo`; lo no listado se rechaza con 422.
    tipos: tuple[str, ...] = Field(default=("refacturacion_pendiente", "refacturacion_resultado"), max_length=20)
    max_texto: int = Field(default=1000, ge=1, le=4000)
    tope_diario_numero: int = Field(default=20, ge=1, le=1000)  # enviados en 24 h a un mismo número
    tope_diario_sistema: int = Field(default=200, ge=1, le=10000)  # enviados en 24 h por sistema
    max_pendientes_numero: int = Field(default=50, ge=1, le=1000)  # en cola por número; más = 429 (contrapresión)
    caducidad_h: int = Field(default=48, ge=1, le=720)  # un aviso que no salió en este plazo pasa a `vencido`
    pausa_min_s: float = Field(default=8, ge=0, le=300)  # espaciado entre envíos del sistema, con jitter
    pausa_max_s: float = Field(default=20, ge=0, le=600)

    @field_validator("tipos")
    @classmethod
    def _tipos(cls, valor: tuple[str, ...]) -> tuple[str, ...]:
        if any(not re.match(TIPO_AVISO_RE, t) for t in valor):
            raise ValueError(f"tipo de aviso inválido (esperado {TIPO_AVISO_RE})")
        return valor

    @model_validator(mode="after")
    def _pausas(self) -> Self:
        if self.pausa_max_s < self.pausa_min_s:
            raise ValueError("pausa_max_s no puede ser menor que pausa_min_s")
        return self


class Sistema(_Modelo):
    id: str = Field(pattern=ID_RE)
    nombre: str = Field(min_length=1, max_length=200)
    habilitado: bool = True
    base_url: str
    origenes_permitidos: tuple[str, ...] = ()
    auth: AuthConfig
    conector: ConectorConfig
    prompt_dominio: str | None = None
    llm: LLMConfig | None = None
    limites: LimitesConfig = LimitesConfig()
    retencion_dias: int = Field(default=30, gt=0)
    # Idioma de los usuarios cuyo token no trae el claim `locale` (p. ej. `es-UY`).
    locale_defecto: str | None = Field(default=None, pattern=r"^[a-z]{2}(-[A-Z]{2})?$")
    # Fase 5: escrituras que el modelo puede proponer (con confirmación del usuario). Vacío = solo lectura.
    acciones_habilitadas: tuple[str, ...] = ()
    # Excepciones por tool (nombre → habilitada). Solo se guarda lo que se aparta del valor por defecto: la lectura
    # está habilitada salvo que aquí diga `false`; la escritura, deshabilitada salvo `true` (o `acciones_habilitadas`).
    # Ver `sistemas/permisos.py`; es el hueco donde la tabla `tool_estado` entrega sus filas.
    tool_estado: dict[str, bool] = Field(default_factory=dict)
    # Tools destructivas aprobadas desde el panel (nombre → huella de la definición aprobada). Solo la escribe
    # `escritura.fijar_tool`; el YAML no puede traerla (ver `desde_yaml`). Ver `sistemas/permisos.py`.
    destructivas_aprobadas: dict[str, str] = Field(default_factory=dict)
    # Zona (IANA, p. ej. `America/Montevideo`) de los usuarios cuyo navegador no la informa: fija qué día es «hoy».
    zona_horaria: str | None = None
    # Tool local `consultas_recientes` («lo mismo que ayer»): lee las consultas que ya se auditan, sin guardar nada nuevo.
    consultas_recientes: bool = True
    # Memoria por usuario (Fase 1): tools locales `recordar` y `olvidar`, sección «lo que pidió recordar» en el prompt
    # y panel en el widget. Apagada por defecto; sin esto no se expone ni se inyecta nada.
    memoria_habilitada: bool = False
    # Búsqueda web: tools locales `buscar_web` y `leer_pagina` y la capa `prompts/web.md`. Apagada por defecto: la
    # consulta sale a un proveedor externo (ver `core/web/herramientas.py`). Requiere `WEB_*` configurado.
    busqueda_web: bool = False
    adjuntos: AdjuntosConfig = AdjuntosConfig()
    # Canal de mensajería (strategy): None = ninguno; `proveedor` elige la variante y con ella sus campos y secretos.
    canal_mensajeria: ConfigCanal | None = None
    # Avisos salientes del anfitrión por el canal de mensajería (hoy solo OpenWA). None = sin avisos.
    avisos: AvisosConfig | None = None
    # Leer imágenes de cualquier tema cuando el usuario lo pide (facturas, planillas…) y conservar el texto leído en la
    # conversación para los turnos siguientes. Apagado: solo se usan las imágenes pertinentes a las tools del sistema.
    leer_imagenes: bool = False
    # Tool local `generar_excel`: el modelo arma un .xlsx descargable con datos de la conversación.
    exportar_excel: bool = False
    # Cómo se llama el asistente en el widget (título, avisos, ajustes). Es el valor por defecto: cada usuario puede
    # ponerle otro desde el panel de ajustes. Sin él el widget dice «Asistente».
    nombre_asistente: str | None = Field(default=None, min_length=1, max_length=40)

    @field_validator("nombre_asistente")
    @classmethod
    def _nombre_asistente(cls, valor: str | None) -> str | None:
        if valor is not None and (valor != valor.strip() or not valor.isprintable()):
            raise ValueError("nombre_asistente: sin espacios en los extremos ni caracteres de control")
        return valor

    @field_validator("origenes_permitidos")
    @classmethod
    def _origenes(cls, valor: tuple[str, ...]) -> tuple[str, ...]:
        for o in valor:
            try:
                u = urlsplit(o)
                u.port  # noqa: B018 - lanza ValueError si el puerto es inválido
            except ValueError as e:
                raise ValueError(f"origen inválido: {o!r}") from e
            # Un origen es solo esquema://host[:puerto]; "*" y "null" no lo son.
            if u.scheme not in ("http", "https") or not u.hostname or o != f"{u.scheme}://{u.netloc}":
                raise ValueError(f"origen inválido: {o!r} (esperado esquema://host[:puerto])")
        return valor

    @field_validator("zona_horaria")
    @classmethod
    def _zona(cls, valor: str | None) -> str | None:
        if valor is not None and zona.valida(valor) is None:
            raise ValueError(f"zona horaria desconocida: {valor!r}")
        return valor

    @model_validator(mode="after")
    def _base_url(self) -> Self:
        _url_http(self.base_url, "base_url")
        return self

    @model_validator(mode="after")
    def _avisos_con_openwa(self) -> Self:
        # Con Meta, el texto libre fuera de la ventana de 24 h falla de forma asíncrona: no hay entrega fiable.
        if self.avisos and self.avisos.habilitado and (
                self.canal_mensajeria is None or self.canal_mensajeria.proveedor != "openwa"):
            raise ValueError("avisos requiere canal_mensajeria con proveedor openwa")
        return self


# Secretos canónicos de un sistema. Se escriben, nunca se devuelven en claro.
# `token_avisos` es la credencial que el anfitrión usa PARA llamarnos (entra, no sale): `token_avisos_anterior` es el
# anterior durante una rotación. A diferencia de los otros bearer, no se borra al cambiar `base_url`.
SECRETOS_BASE = ("auth_hs256", "token_manifiesto", "llm_api_key", "token_canal", "token_avisos",
                 "token_avisos_anterior")
CAMPOS_SECRETOS = SECRETOS_BASE + tuple(c for cs in SECRETOS_CANAL.values() for c in cs)


def secretos_canal(config: Mapping) -> tuple[str, ...]:
    """Secretos del canal que aplican a esta config (`Sistema` ya validado o su JSON)."""
    return secretos_de(config.get("canal_mensajeria"))


@dataclass(frozen=True)
class EntradaRegistro:
    """Un sistema tal como lo entrega una fuente, antes de validar. `error` = la fuente ya no pudo leerlo
    (p. ej. un secreto que no descifra): queda en `errores` sin intentar validarlo."""

    clave: str  # id (o una etiqueta si ni siquiera lo tiene), para los mensajes de error
    config: Mapping | None = None
    secretos: Mapping[str, str] = field(default_factory=dict, repr=False)
    error: str | None = None


def validar_sistema(config: Mapping, secretos: Mapping[str, str]) -> Sistema:
    """La única validación: el modelo, más los secretos que exige un sistema habilitado."""
    sistema = Sistema.model_validate(config)
    if sistema.habilitado:
        faltan = []
        if sistema.auth.algoritmo == "HS256" and not secretos.get("auth_hs256"):
            faltan.append("auth_hs256")
        if not secretos.get("token_manifiesto"):
            faltan.append("token_manifiesto")
        if sistema.avisos and sistema.avisos.habilitado and not secretos.get("token_avisos"):
            faltan.append("token_avisos")
        if faltan:
            raise ValueError(f"faltan secretos: {', '.join(faltan)}")
    return sistema


def desde_yaml(entrada: Mapping, env: Mapping[str, str]) -> tuple[dict, dict[str, str]]:
    """Adaptador del YAML: traduce `*_env` a (config canónica, secretos). Las variables que faltan se
    reportan por nombre (nunca su valor)."""
    if "destructivas_aprobadas" in entrada:
        raise ValueError("destructivas_aprobadas solo se fija desde el panel, no desde el YAML")
    cfg = copy.deepcopy(dict(entrada))
    secretos: dict[str, str] = {}
    faltan: list[str] = []

    def valor(nombre: object) -> str | None:
        return env.get(nombre) or None if isinstance(nombre, str) else None

    auth = cfg.get("auth")
    if isinstance(auth, dict):
        if "secreto_env" in auth:
            if auth.get("algoritmo") != "HS256":
                raise ValueError("secreto_env solo es válido con HS256")
            nombre = auth.pop("secreto_env")
            if v := valor(nombre):
                secretos["auth_hs256"] = v
            else:
                faltan.append(str(nombre))
        if "clave_publica_env" in auth:
            nombre = auth.pop("clave_publica_env")
            if v := valor(nombre):
                auth["clave_publica"] = v
            else:
                faltan.append(str(nombre))
    conector = cfg.get("conector")
    if isinstance(conector, dict) and "token_manifiesto_env" in conector:
        nombre = conector.pop("token_manifiesto_env")
        if v := valor(nombre):
            secretos["token_manifiesto"] = v
        else:
            faltan.append(str(nombre))
    # Opcional: sin él el sistema no habilita el canal de mensajería (vinculación y token por mensaje).
    if isinstance(conector, dict) and (v := valor(conector.pop("token_canal_env", None))):
        secretos["token_canal"] = v
    avisos = cfg.get("avisos")
    if isinstance(avisos, dict):
        for campo in ("token_avisos", "token_avisos_anterior"):
            if v := valor(avisos.pop(f"{campo}_env", None)):
                secretos[campo] = v
    llm = cfg.get("llm")
    if isinstance(llm, dict):
        # Opcionales: sin variable se hereda de la configuración global.
        if "base_url_env" in llm and (v := valor(llm.pop("base_url_env"))):
            llm["base_url"] = v
        else:
            llm.pop("base_url_env", None)
        if "api_key_env" in llm and (v := valor(llm.pop("api_key_env"))):
            secretos["llm_api_key"] = v
        else:
            llm.pop("api_key_env", None)
    if faltan and cfg.get("habilitado", True):
        raise ValueError(f"faltan variables de entorno: {', '.join(faltan)}")
    return cfg, secretos


class RegistroSistemas:
    """Sistemas habilitados y válidos, indexados por id (= claim `iss`), y sus secretos."""

    def __init__(self) -> None:
        """Empieza vacío: lo llena `aplicar`, alimentado por la fuente BD (`registro_bd.FuenteBD`)."""
        self._sistemas: dict[str, Sistema] = {}
        self._secretos: dict[str, dict[str, SecretStr]] = {}
        # Sesiones OpenWA propias de TODO sistema válido, habilitado o no: deshabilitar al dueño no corta a sus
        # invitados (`whatsapp/openwa-sesion-compartida-plan.md`). Solo config del canal y secretos `owa_*`.
        self._sesiones_owa: dict[str, tuple[CanalOpenWAConfig, dict[str, SecretStr]]] = {}
        self._invitados: dict[str, tuple[str, ...]] = {}  # dueño → invitados habilitados y válidos
        self._suscriptores: list[Callable[[set[str]], None]] = []
        self.errores: dict[str, str] = {}
        self.fuente_bd = None  # `registro_bd.FuenteBD` que alimenta el registro

    async def recargar_async(self) -> None:
        """Relee el registro desde la BD (sin fuente, p. ej. en tests en memoria, no hace nada)."""
        if self.fuente_bd is not None:
            await self.fuente_bd.cargar()

    def suscribir(self, callback: Callable[[set[str]], None]) -> None:
        """`callback(ids)` se llama tras una recarga con los sistemas que cambiaron (o se quitaron):
        las cachés derivadas (manifiestos, JWKS) los descartan."""
        self._suscriptores.append(callback)

    def obtener(self, sistema_id: str) -> Sistema | None:
        return self._sistemas.get(sistema_id)

    def todos(self) -> list[Sistema]:
        return list(self._sistemas.values())

    def secreto(self, sistema_id: str, campo: str) -> str | None:
        """Valor en claro de un secreto del sistema. Solo se llama en el punto de uso."""
        valor = self._secretos.get(sistema_id, {}).get(campo)
        return valor.get_secret_value() if valor is not None else None

    # --- sesiones OpenWA compartidas ---

    def clave_sesion(self, sistema_id: str) -> str:
        """De qué sesión es el canal del sistema: el id del dueño si es invitado, si no el propio id. Es la clave de
        la deduplicación, los cupos de entrada y el candado por número."""
        s = self._sistemas.get(sistema_id)
        cm = s.canal_mensajeria if s else None
        return cm.sesion_de if isinstance(cm, CanalOpenWAConfig) and cm.sesion_de else sistema_id

    def sesion_owa(self, dueno: str) -> CanalOpenWAConfig | None:
        """Config de la sesión OpenWA propia de `dueno`, aunque esté deshabilitado."""
        ses = self._sesiones_owa.get(dueno)
        return ses[0] if ses else None

    def secreto_sesion(self, dueno: str, campo: str) -> str | None:
        ses = self._sesiones_owa.get(dueno)
        valor = ses[1].get(campo) if ses else None
        return valor.get_secret_value() if valor is not None else None

    def sesiones_openwa(self) -> list[dict]:
        """Sesiones OpenWA propias (de sistemas válidos, habilitados o no) a las que otro sistema puede unirse."""
        return [{"id": i, "prefijo": cfg.prefijo, "habilitado": i in self._sistemas}
                for i, (cfg, _) in sorted(self._sesiones_owa.items())]

    def invitados(self, dueno: str) -> tuple[str, ...]:
        return self._invitados.get(dueno, ())

    def miembros(self, dueno: str) -> list[Sistema]:
        """Sistemas habilitados que usan la sesión de `dueno`: el dueño (si está habilitado) y sus invitados."""
        ids = (dueno, *self.invitados(dueno))
        return [s for i in ids if (s := self._sistemas.get(i)) is not None]

    def aplicar(self, entradas: Iterable[EntradaRegistro]) -> set[str]:
        """Valida las entradas y reemplaza el registro de golpe. Devuelve los ids que cambiaron."""
        sistemas: dict[str, Sistema] = {}
        secretos: dict[str, dict[str, SecretStr]] = {}
        sesiones_owa: dict[str, tuple[CanalOpenWAConfig, dict[str, SecretStr]]] = {}
        errores: dict[str, str] = {}
        for e in entradas:
            if e.error is not None:
                errores[e.clave] = e.error
                log.error("sistema %s deshabilitado: %s", e.clave, e.error)
                continue
            try:
                sistema = validar_sistema(e.config or {}, e.secretos)
            except (ValidationError, ValueError) as ex:
                errores[e.clave] = str(ex)
                log.error("sistema %s deshabilitado por configuración inválida: %s", e.clave, ex)
                continue
            if sistema.id in sistemas or sistema.id in errores:
                errores[e.clave] = "id duplicado"
                sistemas.pop(sistema.id, None)
                secretos.pop(sistema.id, None)
                sesiones_owa.pop(sistema.id, None)
                log.error("id de sistema duplicado: %s; se deshabilitan ambos", sistema.id)
                continue
            cm = sistema.canal_mensajeria
            if isinstance(cm, CanalOpenWAConfig) and cm.propia:
                sesiones_owa[sistema.id] = (cm, {c: SecretStr(v) for c in SECRETOS_CANAL["openwa"]
                                                 if (v := e.secretos.get(c))})
            if sistema.habilitado:
                sistemas[sistema.id] = sistema
                secretos[sistema.id] = {k: SecretStr(v) for k, v in e.secretos.items() if v}
        invitados = _validar_invitados(sistemas, sesiones_owa, errores)
        for i in errores:
            secretos.pop(i, None)

        def plano(d: dict[str, dict[str, SecretStr]]) -> dict[str, dict[str, str]]:
            return {i: {k: v.get_secret_value() for k, v in m.items()} for i, m in d.items()}

        antes, despues = (self._sistemas, plano(self._secretos)), (sistemas, plano(secretos))
        cambiados = {
            i for i in set(antes[0]) | set(despues[0])
            if antes[0].get(i) != despues[0].get(i) or antes[1].get(i) != despues[1].get(i)
        }
        self._sistemas, self._secretos, self.errores = sistemas, secretos, errores
        self._sesiones_owa, self._invitados = sesiones_owa, invitados
        if cambiados:
            for cb in self._suscriptores:
                cb(cambiados)
        return cambiados


def _validar_invitados(sistemas: dict[str, Sistema], sesiones_owa: Mapping[str, tuple[CanalOpenWAConfig, dict]],
                       errores: dict[str, str]) -> dict[str, tuple[str, ...]]:
    """Segunda pasada: los invitados de una sesión OpenWA. Un invitado inválido se descarta (sale de `sistemas` y
    queda en `errores`); el dueño nunca, para que un error en la config de un invitado no corte a los demás."""
    por_dueno: dict[str, list[Sistema]] = {}
    for s in sistemas.values():
        cm = s.canal_mensajeria
        if isinstance(cm, CanalOpenWAConfig) and cm.sesion_de:
            por_dueno.setdefault(cm.sesion_de, []).append(s)
    resultado: dict[str, tuple[str, ...]] = {}
    for dueno, lista in por_dueno.items():
        ses = sesiones_owa.get(dueno)
        prefijo_dueno = ses[0].prefijo if ses else None
        cuenta = Counter(s.canal_mensajeria.prefijo for s in lista)  # type: ignore[union-attr]
        validos = []
        for s in lista:
            prefijo = s.canal_mensajeria.prefijo  # type: ignore[union-attr]
            if ses is None:
                motivo = f"sesion_de: {dueno!r} no existe o no tiene una sesión OpenWA propia"
            elif prefijo_dueno is None:
                motivo = f"sesion_de: el dueño {dueno!r} no tiene prefijo de vinculación"
            elif prefijo is None:
                motivo = "falta canal_mensajeria.prefijo (obligatorio en una sesión compartida)"
            elif prefijo == prefijo_dueno or cuenta[prefijo] > 1:
                motivo = f"prefijo {prefijo!r} repetido en la sesión de {dueno!r}"
            else:
                validos.append(s.id)
                continue
            errores[s.id] = motivo
            sistemas.pop(s.id, None)
            log.error("sistema %s deshabilitado: %s", s.id, motivo)
        if validos:
            resultado[dueno] = tuple(sorted(validos))
    return resultado


def entradas_desde_yaml(ruta: str | Path, env: Mapping[str, str] | None = None) -> list[EntradaRegistro]:
    """Lee el YAML y lo traduce con `desde_yaml`. Un archivo ilegible es una entrada con error."""
    ruta = Path(ruta)
    env = env if env is not None else os.environ
    try:
        crudo = yaml.safe_load(ruta.read_text(encoding="utf-8")) or {}
        entradas = crudo.get("sistemas") or []
        if not isinstance(entradas, list):
            raise TypeError("`sistemas` debe ser una lista")
    except (OSError, ValueError, TypeError, yaml.YAMLError) as e:
        log.error("registro de sistemas ilegible (%s): %s", ruta, e)
        return [EntradaRegistro("<archivo>", error=str(e))]

    salida = []
    for i, entrada in enumerate(entradas):
        clave = entrada.get("id") if isinstance(entrada, dict) else None
        clave = str(clave) if clave else f"<entrada {i}>"
        if not isinstance(entrada, dict):
            salida.append(EntradaRegistro(clave, error="la entrada debe ser un mapa"))
            continue
        try:
            config, secretos = desde_yaml(entrada, env)
        except ValueError as e:
            salida.append(EntradaRegistro(clave, error=str(e)))
            continue
        salida.append(EntradaRegistro(clave, config, secretos))
    return salida
