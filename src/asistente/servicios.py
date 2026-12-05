"""Cableado de dependencias. La API solo ve esta estructura, así los tests inyectan fakes."""

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from asistente.config import Settings
from asistente.core.adjuntos import AlmacenAdjuntos, NoGuarda
from asistente.core.llm.openai_compat import OpenAICompat
from asistente.core.ports import LLM, STT, TTS, Auditoria, Limites, Metricas
from asistente.core.prompts import Prompts
from asistente.core.red import ReglasRed, TransporteSeguro
from asistente.core.voz import catalogo
from asistente.core.voz.elevenlabs import TtsElevenLabs
from asistente.core.voz.elevenlabs_stt import SttElevenLabs
from asistente.core.voz.openai_compat import SttOpenAICompat
from asistente.core.web.directo import LectorDirecto
from asistente.core.web.respaldo import WebConRespaldo
from asistente.core.web.searxng import WebSearxng
from asistente.core.web.tavily import WebTavily
from asistente.limits import LimitesPostgres
from asistente.precios import Tarifas
from asistente.sistemas.auth import Autenticador
from asistente.sistemas.cifrado import Cifrador, ErrorCifrado
from asistente.sistemas.conector_http import ConectorHttp
from asistente.sistemas.manifiesto import CacheManifiestos
from asistente.sistemas.registro import RegistroSistemas, Sistema
from asistente.sistemas.registro_bd import FuenteBD
from asistente.store.acciones import AccionesSql
from asistente.store.admin import AdminSql
from asistente.store.archivos import ArchivosSql
from asistente.store.auditoria import AuditoriaSql
from asistente.store.avisos import AvisosSql
from asistente.store.canal import MensajesCanal, VinculosCanal
from asistente.store.canal_eventos import RegistroCanal
from asistente.store.memoria import MemoriaSql
from asistente.store.metricas import MetricasSql
from asistente.store.recientes import RecientesSql
from asistente.store.repo import Repo

log = logging.getLogger(__name__)


class LLMNoConfigurado(Exception):
    pass


@dataclass
class Servicios:
    settings: Settings
    registro: RegistroSistemas
    autenticador: Autenticador
    manifiestos: CacheManifiestos
    conector: ConectorHttp
    repo: Repo
    limites: Limites
    auditoria: Auditoria
    prompts: Prompts
    # (sistema) -> (adaptador, modelo); lanza LLMNoConfigurado
    llm_para: Callable[[Sistema], tuple[LLM, str]]
    sesiones: async_sessionmaker[AsyncSession] | None = None
    cierre: Callable[[], object] | None = None
    stt: STT | None = None  # None = dictado deshabilitado
    tts: TTS | None = None  # None = respuesta hablada solo con la voz del navegador
    voces: catalogo.CatalogoVoces = field(default_factory=catalogo.CatalogoVoces)  # voces que ofrece el widget
    acciones: AccionesSql | None = None  # None = sin acciones con confirmación
    recientes: RecientesSql | None = None  # None = sin la tool `consultas_recientes`
    memoria: MemoriaSql | None = None  # None = sin memoria por usuario
    web: WebConRespaldo | None = None  # None = sin búsqueda web (aunque el sistema la tenga habilitada)
    adjuntos: AlmacenAdjuntos = field(default_factory=NoGuarda)  # dónde se conservan las imágenes (hoy: en ningún lado)
    archivos: ArchivosSql | None = None  # None = sin Excel descargable
    admin: AdminSql | None = None  # usuarios, sesiones y auditoría del panel
    cifrador: Cifrador | None = None  # secretos de sistema (solo registro en BD); None = sin claves maestras
    metricas: Metricas | None = None  # None = sin métricas de uso (tests)
    canal_mensajes: MensajesCanal | None = None  # dedupe de entrantes del canal de mensajería
    canal_vinculos: VinculosCanal | None = None  # contactos vinculados por sistema
    avisos: AvisosSql | None = None  # cola de avisos salientes del anfitrión
    canal_eventos: RegistroCanal | None = None  # registro operativo del canal (panel → Mensajería), sin contenido
    http: httpx.AsyncClient | None = None  # cliente saliente compartido (canales de mensajería)


def reglas_red(settings: Settings) -> ReglasRed:
    """Destinos a los que puede conectarse el servicio: públicos, más los de ASISTENTE_HOSTS_INTERNOS_PERMITIDOS
    y el host de LLM_BASE_URL (lo fija el operador)."""
    llm_global = urlsplit(settings.llm_base_url or "").hostname
    return ReglasRed.desde_texto(settings.hosts_internos_permitidos, extra_nombres=[llm_global or ""])


def _cliente_saliente(settings: Settings) -> httpx.AsyncClient:
    """Cliente para lo que apunta una URL editable desde el panel (conector, manifiesto, JWKS, LLM por sistema):
    conecta solo a los destinos de `reglas_red`, y a la IP ya validada."""
    return httpx.AsyncClient(transport=TransporteSeguro(reglas_red(settings)), follow_redirects=False)


def _fabrica_llm(settings: Settings, registro: RegistroSistemas,
                 cliente: httpx.AsyncClient | None = None) -> Callable[[Sistema], tuple[LLM, str]]:
    cliente = cliente or httpx.AsyncClient(follow_redirects=False)
    cache: dict[tuple[str, str | None, bool], LLM] = {}

    def llm_para(sistema: Sistema) -> tuple[LLM, str]:
        cfg = sistema.llm
        proveedor = (cfg.proveedor if cfg else None) or settings.llm_proveedor
        modelo = (cfg.modelo if cfg else None) or settings.modelo_default
        base_url = (cfg.base_url if cfg else None) or settings.llm_base_url
        api_key = registro.secreto(sistema.id, "llm_api_key")
        if not (cfg and cfg.base_url):
            # La clave global solo acompaña a la URL global: con una URL propia del sistema saldría hacia
            # un servidor que no controla el operador.
            api_key = api_key or settings.llm_api_key
        if proveedor != "openai_compat":
            raise LLMNoConfigurado(f"proveedor no soportado: {proveedor}")
        if not base_url or not modelo:
            raise LLMNoConfigurado("falta base_url o modelo del LLM")
        imagenes = cfg.imagenes if cfg and cfg.imagenes is not None else settings.llm_imagenes
        clave = (base_url, api_key, imagenes)
        if clave not in cache:
            cache[clave] = OpenAICompat(base_url, api_key, cliente=cliente, soporta_imagenes=imagenes)
        return cache[clave], modelo

    return llm_para


def _fabrica_stt(settings: Settings) -> STT | None:
    if not settings.stt_proveedor:
        return None
    if settings.stt_proveedor == "elevenlabs":
        if not settings.stt_api_key or not settings.stt_modelo:
            raise ValueError("STT_PROVEEDOR=elevenlabs requiere STT_API_KEY y STT_MODELO")
        return SttElevenLabs(settings.stt_api_key, settings.stt_modelo)
    if settings.stt_proveedor != "openai_compat":
        raise ValueError(f"STT_PROVEEDOR no soportado: {settings.stt_proveedor}")
    if not settings.stt_base_url or not settings.stt_modelo:
        raise ValueError("STT_PROVEEDOR requiere STT_BASE_URL y STT_MODELO")
    return SttOpenAICompat(settings.stt_base_url, settings.stt_modelo, settings.stt_api_key)


def _fabrica_voces(settings: Settings) -> catalogo.CatalogoVoces:
    return catalogo.cargar(settings.voces_path, settings.tts_voz_id)


def _fabrica_tts(settings: Settings, voces: catalogo.CatalogoVoces | None = None) -> TTS | None:
    if not settings.tts_proveedor:
        return None
    if settings.tts_proveedor != "elevenlabs":
        raise ValueError(f"TTS_PROVEEDOR no soportado: {settings.tts_proveedor}")
    voces = _fabrica_voces(settings) if voces is None else voces
    voz = voces.resolver(None)
    if not settings.tts_api_key or not voz or not settings.tts_modelo:
        raise ValueError("TTS_PROVEEDOR=elevenlabs requiere TTS_API_KEY, TTS_MODELO y al menos una voz "
                         "(TTS_VOZ_ID o config/voces.yaml con algún voice_id)")
    return TtsElevenLabs(settings.tts_api_key, voz.voz_id, settings.tts_modelo)


def _fabrica_web(settings: Settings) -> WebConRespaldo | None:
    """Tavily primero (mientras tenga cupo), después SearXNG; para leer páginas, el lector directo al final."""
    cliente = httpx.AsyncClient(follow_redirects=False)
    proveedores: list = []
    if settings.web_tavily_api_key:
        proveedores.append(WebTavily(settings.web_tavily_api_key, cliente=cliente))
    if settings.web_searxng_url:
        if not settings.web_searxng_url.startswith(("http://", "https://")):
            raise ValueError("WEB_SEARXNG_URL debe ser http(s)")
        proveedores.append(WebSearxng(settings.web_searxng_url, cliente=cliente))
    if not proveedores:
        return None  # el lector directo solo no alcanza: sin búsqueda no hay URLs que leer
    if settings.web_lector_directo:
        proveedores.append(LectorDirecto(cliente=httpx.AsyncClient(follow_redirects=False)))
    return WebConRespaldo(proveedores, pausa_cupo_s=settings.web_pausa_cupo_s)


def _clave_contactos(cifrador: Cifrador | None) -> bytes:
    """Clave del HMAC de los teléfonos del registro del canal. Sin claves maestras, una al azar por proceso: el registro
    sigue funcionando, pero la búsqueda por número completo no encuentra lo escrito antes de reiniciar."""
    if cifrador is not None:
        return cifrador.derivar("canal-contactos")
    log.warning("sin claves maestras: el registro del canal usa una clave efímera para los teléfonos")
    return os.urandom(32)


def _cerrar(motor, saliente: httpx.AsyncClient):
    async def cierre() -> None:
        await saliente.aclose()
        await motor.dispose()
    return cierre


def construir(settings: Settings) -> Servicios:
    motor = create_async_engine(settings.database_url, pool_pre_ping=True)
    sesiones = async_sessionmaker(motor, expire_on_commit=False)
    registro = RegistroSistemas()
    try:
        cifrador: Cifrador | None = Cifrador.desde_entorno()
    except ErrorCifrado as e:  # sin clave los sistemas con secretos quedan en `errores`
        log.error("claves maestras no utilizables: %s", e)
        cifrador = None
    FuenteBD(registro, sesiones, cifrador)
    voces = _fabrica_voces(settings)
    saliente = _cliente_saliente(settings)
    manifiestos = CacheManifiestos(registro, saliente)
    autenticador = Autenticador(registro, saliente)

    def _descartar_cachés(ids: set[str]) -> None:
        for i in ids:
            manifiestos.invalidar(i)
            autenticador.invalidar_jwks(i)

    registro.suscribir(_descartar_cachés)
    return Servicios(
        settings=settings,
        registro=registro,
        autenticador=autenticador,
        manifiestos=manifiestos,
        conector=ConectorHttp(registro, manifiestos, saliente),
        repo=Repo(sesiones),
        limites=LimitesPostgres(sesiones),
        auditoria=AuditoriaSql(sesiones),
        prompts=Prompts(settings.prompts_dir),
        llm_para=_fabrica_llm(settings, registro, saliente),
        sesiones=sesiones,
        cierre=_cerrar(motor, saliente),
        stt=_fabrica_stt(settings),
        tts=_fabrica_tts(settings, voces),
        voces=voces,
        acciones=AccionesSql(sesiones, settings.acciones_max_por_hora),
        recientes=RecientesSql(sesiones),
        archivos=ArchivosSql(sesiones, settings.archivos_ttl_horas, settings.excel_max_por_dia,
                              settings.excel_max_por_dia_sistema),
        memoria=MemoriaSql(sesiones, settings.memoria_dias_sin_uso),
        web=_fabrica_web(settings),
        admin=AdminSql(sesiones),
        cifrador=cifrador,
        metricas=MetricasSql(sesiones, Tarifas(settings.precios_path)),
        canal_mensajes=MensajesCanal(sesiones),
        canal_vinculos=VinculosCanal(sesiones),
        avisos=AvisosSql(sesiones),
        canal_eventos=RegistroCanal(sesiones, _clave_contactos(cifrador)),
        http=saliente,
    )
