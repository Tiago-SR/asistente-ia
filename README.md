# Asistente MVP

Servicio de **asistente conversacional multi-sistema**. Permite a los usuarios de cualquier sistema integrado (por ejemplo SGAgro) hacer preguntas en lenguaje natural sobre sus propios datos, primero por texto y más adelante por voz.

El asistente corre en su propio contenedor y es agnóstico a la tecnología de los sistemas que lo consumen. No accede a sus bases de datos ni decide permisos. Solo habla con ellos a través de un **contrato HTTP** (manifiesto de tools + ejecución) usando el **token JWT del usuario** que pregunta. Cada sistema aplica sus propios permisos.

Principios del MVP:

- Solo lectura.
- Aislamiento estricto entre sistemas y entre usuarios.
- Cifras siempre trazables a una tool (nada inventado).
- Proveedor de LLM intercambiable (formato neutro + adaptadores).

> Estado: Fases 0, 1 y 2 completas (asistente de texto de solo lectura, widget, verificador, guía de tools, referencia PHP, kit de despliegue) y la voz del navegador con el modo voz del widget (antes «manos libres»: ventana propia con resumen hablado). La Fase 5 (acciones con confirmación: agregar y modificar; borrar solo como tool destructiva aprobada por un admin del panel) está implementada en el servicio, el mock, el widget y la referencia PHP. Ver [Estado y pendientes](#estado-y-pendientes).

## Stack

Python 3.12 · FastAPI · httpx · Postgres 16 · SQLAlchemy 2 / Alembic · PyJWT · gestionado con `uv` dentro de Docker.

## Requisitos

- Docker y Docker Compose. No hace falta instalar Python ni `uv` en tu máquina.

## Levantar en desarrollo

```sh
# 1. Variables de entorno (una sola vez)
cp .env.example .env

# 2. Registro de sistemas (opcional por ahora; arranca vacío)
cp config/sistemas.example.yaml config/sistemas.yaml

# 3. Construir y levantar asistente + Postgres
docker compose -f docker-compose.dev.yml up --build
```

El servicio queda en <http://localhost:8100> con recarga automática al editar `src/`. Comprobación rápida:

```sh
curl localhost:8100/salud
# {"ok":true}
```

La documentación interactiva de la API está en <http://localhost:8100/docs> (solo dev: en prod `/docs` está apagado).

### Panel de administración

El panel (React + Vite + shadcn/ui, carpeta `panel/`) gestiona sistemas, secretos, tools y usuarios admin. Habla con
la API en `/admin/api` por sesión (cookie HttpOnly + CSRF); el token `ASISTENTE_ADMIN_TOKEN` queda solo para
automatización (recargar, leer) y **no** puede escribir.

```sh
# Requisito en .env: ASISTENTE_CLAVES_MAESTRAS (ver .env.example)
docker compose -f docker-compose.dev.yml run --rm asistente python -m asistente.sistemas.cli importar-yaml   # una vez
docker compose -f docker-compose.dev.yml run --rm asistente python -m asistente.sistemas.cli crear-admin tu@correo.com --rol admin   # primer usuario
# Panel con HMR (arranca con el `up` de dev): http://localhost:5174/panel/
docker compose -f docker-compose.dev.yml up -d panel
```

Sin Docker: `cd panel && npm install && npm run dev` (Vite reenvía `/admin/api` a `PANEL_API`, por defecto
`http://localhost:8100`). En prod el `Dockerfile` compila el panel en una etapa Node y lo copia a la imagen final
(sin Node); se sirve en `/panel` con CSP estricta. Los proxies de `deploy/` cierran `/admin*` y `/panel*` hacia
fuera y el servicio responde 404 a lo que traiga cabeceras de proxy o un `Host` fuera de `ASISTENTE_ADMIN_HOSTS`:
en prod el panel se usa solo por túnel SSH (`ssh -N -L 8001:127.0.0.1:8000 deploy@asistente.<dominio>` y
`http://localhost:8001/panel/`; detalle en `deploy/VPS.md` §5).

### LLM local

El servicio habla con cualquier endpoint OpenAI-compatible (`/v1/chat/completions` con streaming y tool calling). Para usar un `llama-server` en el host:

```sh
# en .env (el compose ya trae un default: http://host.docker.internal:8090/v1)
LLM_BASE_URL=http://host.docker.internal:8090/v1
ASISTENTE_MODELO_DEFAULT=<nombre del modelo>
```

`docker-compose.dev.yml` define `extra_hosts: host.docker.internal:host-gateway` para que el contenedor llegue al host en Linux. El `llama-server` debe escuchar en una interfaz alcanzable desde Docker (`--host 0.0.0.0`, no solo `127.0.0.1`) y conviene firewall que lo limite a la red local. `LLM_BASE_URL` debe incluir el `/v1`.

### Tests

Dos sistemas mock en memoria y Postgres real (los tests de BD se saltan sin `ASISTENTE_DATABASE_URL`):

```sh
docker compose -f docker-compose.dev.yml up -d postgres
docker compose -f docker-compose.dev.yml run --rm asistente sh -c 'ruff check src tests && pytest -q'
```

`tests/test_aislamiento.py` es el hito de la Fase 1: tokens entre sistemas, mismo `sub` en dos sistemas, ana vs. beto vía chat, prompt injection, redirecciones y `token_manifiesto`, tools de escritura, límites/cuotas y borrado.

### Comandos habituales

```sh
docker compose -f docker-compose.dev.yml run --rm asistente pytest          # tests
docker compose -f docker-compose.dev.yml run --rm asistente ruff check .    # lint
docker compose -f docker-compose.dev.yml run --rm asistente python evals/correr.py   # evals contra el LLM real (cuesta tokens)
docker compose -f docker-compose.dev.yml run --rm asistente python evals/correr.py --preguntas evals/preguntas_acciones.yaml   # evals de acciones (mock-a; ver cabecera del archivo)
docker compose -f docker-compose.dev.yml run --rm asistente python evals/correr.py --preguntas evals/preguntas_voz.yaml   # evals del resumen hablado del modo voz (canal voz; sistema-php; ver cabecera del archivo)
docker compose -f docker-compose.dev.yml logs -f asistente                  # logs
docker compose -f docker-compose.dev.yml down                               # parar (conserva la BD)
docker compose -f docker-compose.dev.yml down -v                            # parar y borrar la BD de desarrollo
```

Postgres de desarrollo se publica solo en `127.0.0.1:5434` (usuario, contraseña y base: `asistente`).

### Cambiar dependencias

Editar `pyproject.toml` y regenerar `uv.lock`:

```sh
docker run --rm -v "$PWD":/app -w /app --entrypoint sh python:3.12-slim \
  -c 'pip install -q uv && uv lock'
```

Luego reconstruir con `docker compose -f docker-compose.dev.yml build asistente`. Si el lock queda con dueño root, corregirlo con `sudo chown $USER uv.lock`.

## Widget

El asistente sirve el Web Component en `GET /widget.js` (sin dependencias ni build; código en `src/asistente/static/widget.js`). Es una **vista de chat a pantalla completa** (columna de mensajes y entrada fija abajo; solo muestra la conversación actual, con un botón para empezar otra, sin lista de chats por ahora), no una burbuja flotante: ocupa el 100% de su contenedor, así que el sistema lo coloca en una página o sección propia y le da alto. Se integra con dos líneas:

```html
<script src="https://asistente.example.com/widget.js" defer></script>
<asistente-chat style="display:block;height:100vh" servidor="https://asistente.example.com" token-url="/asistente/token"></asistente-chat>
```

Atributos opcionales: `titulo`, `placeholder`, `idioma` (voz, por defecto `es-UY`), `voz` (nombre de una voz del navegador), `voz-motor` (`auto` | `navegador` | `servidor`), `palabra-activacion` (por defecto `asistente`), `modo-entrada` (`auto` | `tocar` | `libres`: «tocar» = un turno por toque, sin palabra de activación ni reconocimiento continuo; `auto` es «tocar» en Android) y `manos-libres-inactividad` (minutos, por defecto 5; 0 = nunca) `tema` (`claro` | `oscuro` | `auto`, por defecto `auto`: sigue el tema del sistema y reacciona si cambia) `orbe-volumen` (`auto` | `si` | `no`: el orbe del modo voz sigue el volumen del micrófono; `auto` no lo hace en Android, donde el segundo flujo de audio deja sin señal al reconocimiento) `acuse` (`auto` | `no`: frase corta si el resumen tarda) `imagenes` (`auto` | `no`: botón para adjuntar imágenes de referencia, solo si el modelo las admite; viajan en el turno y no se guardan) y `ajustes` (`auto` | `no`: engranaje con el panel de ajustes del usuario: voz del navegador o del servidor, volumen, lectura automática y acuse; se guarda en el navegador y manda sobre `voz-respuesta` y `acuse`). Emite además `asistente:metricas` (latencia de cada turno por voz). **Voz:** el widget dicta con el reconocimiento del navegador (en Chrome el audio se procesa en Google; `voz-motor="servidor"` lo evita usando el STT del asistente) y lee las respuestas con las voces del navegador (botón por mensaje e interruptor de lectura automática). **Modo voz** (antes «manos libres»): un botón **Voz** en la barra abre una ventana propia con un orbe (sin chat), deja el micrófono escuchando la palabra de activación y lo dictado se envía solo tras confirmarlo («enviar» o botón); el asistente responde con un **resumen hablado** (canal `voz`) y el chat conserva lo dicho y la respuesta completa; se alterna entre ambas vistas cuando se quiera. Aparece con el reconocimiento del navegador o con el STT del servidor (con `voz-motor="servidor"` solo en modo «tocar», que abre el micrófono por turno y no pita en Android) y con el indicador de micrófono abierto siempre visible. Detalle en la sección 7.4 del contrato. Se personaliza con variables CSS, que mandan sobre la paleta del tema (`--asistente-color`, `--asistente-fondo`, `--asistente-fuente`, `--asistente-ancho-lateral`, `--asistente-ancho-columna`, …) y avisa al anfitrión con los eventos `asistente:accion` (sugerencias `ui`) `asistente:estado` (si no está disponible para el usuario, muestra un aviso en lugar del chat) y `asistente:confirmacion` (una acción propuesta terminó). **Acciones:** si el sistema las implementa y el operador las habilita (`acciones_habilitadas` en `config/sistemas.yaml`), el asistente solo las propone y el widget muestra una tarjeta Confirmar/Cancelar con el resumen que redactó el sistema; nunca se confirma por voz. Detalle en la sección 8 del contrato. El origen de la página debe estar en `origenes_permitidos` del sistema.

Demo local: el sistema mock sirve una página con el widget (`MOCK_ASISTENTE_URL` apunta al asistente, por defecto `http://localhost:8100`). Registrá el mock en `config/sistemas.yaml` con su origen en `origenes_permitidos`, levantalo con `uvicorn app:app --app-dir ejemplos/sistema-mock --port 8201` y abrí <http://localhost:8201/?usuario=ana>.

## Integrar un sistema (kit de integración)

- [`contrato/CONTRATO.md`](contrato/CONTRATO.md): lo que debe implementar el sistema (token, manifiesto, ejecución), credenciales y widget.
- [`contrato/CANAL_WHATSAPP.md`](contrato/CANAL_WHATSAPP.md): canal WhatsApp opcional (vinculación número-usuario en el sistema, token por mensaje).
- [`contrato/AVISOS.md`](contrato/AVISOS.md): avisos salientes opcionales (el sistema pide enviar un WhatsApp a un usuario vinculado).
- [`contrato/GUIA_TOOLS.md`](contrato/GUIA_TOOLS.md): cómo diseñar las tools (elegirlas, describirlas, qué devolver, errores de negocio).
- `ejemplos/sistema-mock/`: implementación de referencia con datos ficticios. `MOCK_DEFECTO=<nombre>` rompe una regla del contrato a propósito (lo usan los tests del verificador).
- `ejemplos/sistema-php/`: implementación de referencia en PHP 8.2+ (router mínimo, portable a CodeIgniter 4), con tests PHPUnit y su [README](ejemplos/sistema-php/README.md). Servicio `sistema-php` en `docker-compose.dev.yml` (puerto 8203).
- `herramientas/verificar_sistema.py`: verificador de conformidad; un sistema no se habilita en producción sin pasarlo. Los secretos se pasan por variables de entorno y no se imprimen:

```sh
V_MANIFIESTO=... V_SECRETO=... python herramientas/verificar_sistema.py \
  --base-url http://localhost:8201 \
  --token-url "http://localhost:8201/asistente/token?usuario=ana" \
  --token-url-otro "http://localhost:8201/asistente/token?usuario=beto" \
  --token-manifiesto-env V_MANIFIESTO --secreto-firma-env V_SECRETO
```

Opciones y comprobaciones en la [sección 6.5 del contrato](contrato/CONTRATO.md#65-verificar-la-integración). Los tests (`tests/test_verificador.py`) comprueban que detecta una variante rota del mock por cada comprobación.

## Registro de sistemas en base de datos

El registro sale siempre de Postgres y los secretos van cifrados (AES-256-GCM) con
`ASISTENTE_CLAVES_MAESTRAS="k1:<base64 de 32 bytes>"`; no se lee el entorno para secretos de sistema. Cada réplica
sondea `registro_version` cada 5 s y `POST /admin/api/recargar` fuerza la relectura. `config/sistemas.yaml` ya no se
lee en runtime: es solo la entrada de `importar-yaml` (que resuelve las variables `*_env` en ese momento y las cifra)
y el formato de `exportar-yaml`. `ASISTENTE_REGISTRO` está retirada: ausente o `bd` se acepta, cualquier otro valor
aborta el arranque.

```sh
docker compose -f docker-compose.dev.yml run --rm asistente python -m asistente.sistemas.cli generar-clave
docker compose -f docker-compose.dev.yml run --rm asistente python -m asistente.sistemas.cli importar-yaml [ruta] [--reemplazar]
docker compose -f docker-compose.dev.yml run --rm asistente python -m asistente.sistemas.cli exportar-yaml [salida]   # sin secretos
docker compose -f docker-compose.dev.yml run --rm asistente python -m asistente.sistemas.cli rotar-clave
```

- **Rotar la clave:** anteponer la nueva (`k2:...,k1:...`), `rotar-clave`, y recién entonces retirar `k1`.
- **Respaldar `ASISTENTE_CLAVES_MAESTRAS` fuera del backup de la BD.** Si se pierde no hay recuperación: hay que
  re-emitir los secretos con cada sistema cliente.
- `acciones_habilitadas` se importa como filas de `tool_estado` (solo excepciones: lectura habilitada salvo que se
  apague, escritura apagada salvo que se encienda).

## Canal de mensajería (WhatsApp, en construcción)

Plan en `whatsapp/whatsapp-plan.md`. Cada sistema elige su proveedor de canal (strategy, `core/canales/`) con
`canal_mensajeria` en su config, o ninguno; hoy solo `meta` (WhatsApp Cloud API). Elegirlo habilita sus campos
(`phone_number_id`, `graph_version`) y sus secretos cifrados (`wa_token`, `wa_app_secret`, `wa_verify_token`), todo desde
la página del sistema en el panel. Una App de Meta por sistema.

Proveedores: `meta` (oficial) y `openwa` ([OpenWA](https://github.com/rmyndharis/OpenWA), probado con v0.26.0, MIT, autoalojado; **no oficial: riesgo
de baneo del número**, la escritura se confirma escribiendo un código (respondiendo `1` para confirmar o `2` para cancelar), pensado para pruebas y cobertura básica). OpenWA viene en los compose (dev y prod) y arranca siempre con el asistente, sin `depends_on` (si cae, la web y la voz siguen;
los envíos por el canal dan error controlado). Está solo en la red `publica`, con su dashboard únicamente en `127.0.0.1:2785`
(en prod, por túnel ssh; nunca detrás del proxy público). En prod `OPENWA_API_KEY` (>=32 caracteres) es obligatoria; en dev
la clave se genera sola (`docker compose -f docker-compose.dev.yml exec openwa cat /app/data/.api-key`). Alta: abrir el
dashboard, crear y arrancar la sesión (QR desde WhatsApp → Dispositivos vinculados), registrar el webhook
`POST /api/sessions/{id}/webhooks` a `http://asistente:8000/canal/sesion/<id de la sesión>/webhook` con `events:["message.received"]` y un
`secret` de al menos 16 caracteres, y cargar en el panel (**Sesiones** → nueva sesión, y luego **Canal de mensajería** del
sistema para unirlo con su prefijo) `base_url=http://openwa:2785`, el `session_id` (UUID) y los secretos `owa_api_key` y
`owa_webhook_secret`, que son de la sesión. `RESOLVE_LID_TO_PHONE`, `SSRF_ALLOWED_HOSTS=asistente` y el host `openwa` en
`ASISTENTE_HOSTS_INTERNOS_PERMITIDOS` ya van en el compose (si ese último se fija en `.env`, incluir `openwa`). La sesión de
WhatsApp vive en el volumen `openwa-data` (es una credencial: no respaldar sin cifrar; si se pierde, escanear el QR otra vez).
Los medios llegan en base64 por el webhook solo hasta 1 MiB; por encima, el canal los baja por REST
(`WEBHOOK_MEDIA_INLINE_MAX_BYTES=0` para no enviarlos nunca).

### Sesión de OpenWA compartida (un número para varios sistemas)

La conexión a OpenWA es una **entidad propia**, la *sesión de mensajería* (`canal_sesion`, panel → **Sesiones**), y no
pertenece a ningún sistema. Guarda `base_url`, `session_id`, los secretos `owa_api_key` y `owa_webhook_secret` (cifrados,
con el id de la sesión como contexto) y el `tope_avisos_sesion` opcional. Cada sistema OpenWA se **une** a una sesión con
`canal_mensajeria: {proveedor: openwa, sesion: <id>, prefijo: SGAPAT}` (en la BD, `sistema.canal_sesion_id` y
`canal_prefijo`); todos son iguales (no hay dueño ni invitados) y el prefijo (2 a 8 letras mayúsculas) es único entre todos
los sistemas. El webhook de OpenWA es `/canal/sesion/<id>/webhook`; la ruta anterior `/canal/<sistema>/webhook` sigue
valiendo mientras la sesión conserve su `ruta_heredada` (en dev, `fiscalst` en la sesión `principal`), así que migrar no
obliga a tocar OpenWA. Un sistema Meta sigue usando `/canal/<sistema>/webhook`.

Todo mensaje entra por un único camino con claves de la sesión: `VINCULAR <PREFIJO>-…` va solo al sistema de ese prefijo
(con un solo miembro, un código sin prefijo o desconocido va a él; con varios, se ignora), lo demás al sistema activo del
número (último vinculado, `CAMBIAR <PREFIJO>` o aviso enviado), y con 2+ sistemas cada mensaje lleva `*[Nombre]*`. Los
avisos comparten espaciado y topes de la sesión y esperan si el usuario conversa con otro sistema.

Qué pasa al deshabilitar la sesión (o dejarla con error o sin secretos), probado en dev: el webhook responde `403`; OpenWA
hace 3 intentos por mensaje (al instante, +5 s, +15 s), escribe «Failed to deliver» y **descarta** el evento, por lo que lo
que escriban los usuarios en ese lapso **no se recupera** al rehabilitar; no desactiva el webhook (al rehabilitar, el
siguiente mensaje entró con normalidad). Los avisos no se pierden: quedan `pendiente` con el motivo `sesion_deshabilitada`
y se reintentan cada 15 min hasta que la sesión vuelve o vence su `caducidad_h`.

Cambiar el número de un sistema (a otra sesión, a Meta o a ninguna) desactiva sus vínculos y exige confirmación
(`409 cambio_de_sesion` con la cantidad de vínculos activos). Una sesión con miembros no se puede eliminar. Quitar la
`ruta_heredada` de una sesión con miembros exige confirmar y **impide el downgrade** de la migración 0019. Rotar
`owa_webhook_secret`: cambiarlo en el panel y en el webhook de OpenWA (`POST /api/sessions/{id}/webhooks`); entre ambos
pasos los mensajes reciben 403 y se pierden, así que conviene hacerlo en un momento tranquilo. Los `owa_*` que queden
sueltos en un sistema se ignoran al leer. Contrato en `contrato/CANAL_WHATSAPP.md` §10.3; diseño y decisiones en
[`whatsapp/openwa-sesion-entidad-plan.md`](whatsapp/openwa-sesion-entidad-plan.md) (la versión anterior, con dueño e
invitados, quedó superada).

**Migración 0019** (sesión como entidad). Antes de migrar, comprobar sobre la BD de producción las condiciones que la
migración también exige (si alguna da filas, aborta con los ids; las consultas están en la lista `COMPROBACIONES` de
`src/asistente/store/migrations/versions/0019_sesion_entidad.py`, copiarlas de ahí):
sistemas OpenWA sin prefijo o con prefijo repetido o inválido, `sesion_de` apuntando a un sistema inexistente o que no es
dueño, ids de sesión que chocan con un id de sistema, y `session_id` de los invitados distinto del de su dueño. Informativa:
`select sistema_id, campo from sistema_secreto where campo in ('owa_api_key','owa_webhook_secret')` muestra los `owa_*` que
no son de un dueño (la migración los ignora, no los borra). Hacer `pg_dump` antes. La migración crea las sesiones
(`fiscalst` → `principal`; los demás dueños, `<id>-wa`), re-cifra los secretos y traslada a la sesión las claves operativas
(dedup, cupos, eventos y firmas). En dev la corrida real dejó `principal` con `fiscalst` y `patrinal-prueba`.

### Avisos salientes del sistema anfitrión (OpenWA)

El sistema puede pedir un aviso por WhatsApp a un usuario ya vinculado: `POST /sistemas/{sistema_id}/avisos` (idempotente por
`id_evento`) y `GET /sistemas/{sistema_id}/avisos/{id_evento}` (estado). Contrato, requisitos `AVI-*` y casos en
[`contrato/AVISOS.md`](contrato/AVISOS.md); es aditivo (no sube `"contrato": "1"`). El asistente solo transporta: el texto es una
plantilla del sistema, no pasa por el modelo ni dispara tools, y en el historial solo queda «Aviso enviado: <tipo>, ref <ref>».
Se habilita por sistema (apagado por defecto, solo con canal `openwa`):

```yaml
avisos:
  habilitado: true
  tipos: [refacturacion_pendiente, refacturacion_resultado]   # whitelist
  tope_diario_numero: 20      # enviados en 24 h a un mismo número
  tope_diario_sistema: 200
  max_pendientes_numero: 50   # más en cola = 429
  caducidad_h: 48             # lo que no salió en este plazo queda fallido (vencido)
  pausa_min_s: 8              # espaciado entre envíos del sistema, con jitter
  pausa_max_s: 20
```

Exige el secreto `token_avisos` (panel → Secretos; el interruptor «Avisos» está en Funciones). Es la credencial con la que el
sistema nos llama: distinta del token de canal y no se borra al cambiar la URL. Rotación: pasar el actual a
`token_avisos_anterior`, cargar el nuevo, cambiarlo en el sistema y borrar el anterior. Un worker del lifespan toma los avisos con
`FOR UPDATE SKIP LOCKED` y un lease; un timeout o resultado ambiguo deja el aviso `incierto` (sin reintento) y solo un rechazo
seguro del canal (conexión fallida, 4xx) se reintenta con espera creciente. La tabla `avisos` se purga con la retención del
sistema (solo los terminados); el texto se borra al terminar el envío. Un aviso entregado no cuenta como uso del vínculo.
Los vínculos guardan ahora el `usuario_ref` que el sistema indicó al emitir el primer token (migración 0016): un número recién
vinculado no recibe avisos hasta ser identificado (se hace al vincular).

### Registro de mensajería (panel → Mensajería)

Para saber cuándo algo falla o falta, el panel muestra en **Mensajería** (`#/mensajeria`, o «Ver el registro de
mensajería» desde la página del sistema) cada mensaje del canal **sin contenido** (decisión de privacidad A+D,
`contrato/CANAL_WHATSAPP.md` CAN-17):

- **Entradas**, con su desenlace (`procesado`, `descartado`, `error`, `sin_respuesta`; `recibido` = cortada a mitad), el
  sistema al que se enrutaron y el motivo: número sin vínculo, VINCULAR con prefijo desconocido o código inválido, cupo
  excedido, `/token` con 403/404/timeout, LLM no configurado, cuota, turno incompleto («No pude responder»), etc.
- **Salidas** (acuse, respuesta, «No pude responder», confirmación 1/2, resultado de la acción, vinculado, CAMBIAR,
  documento, aviso) atadas a la entrada que las originó, también cuando el canal falla (`fallido`/`incierto`).
- **Avisos**: la cola y el historial de la tabla `avisos`, con el motivo de espera (`tope_numero`, `tope_sistema`,
  `tope_sesion`, `conversando`, `reintento`, o «en cola») y los rechazados al recibirlos (409/413/422/429).
- **Indicadores** (24 h): envíos fallidos/inciertos, entradas con error, avisos pendientes y el más viejo, última entrada de
  la sesión (alerta si salen mensajes pero no entra ninguno en 6 h), entradas atascadas y webhooks con firma inválida.

De una sesión OpenWA compartida se ve la sesión entera (todos sus sistemas y lo que no se pudo enrutar) o un solo sistema
(solo sus filas); el filtro por sesión usa `canal_eventos.sesion_id`, así que el historial anterior a la migración 0019 y el
nuevo se ven juntos. Una sesión deshabilitada se ve como motivo `sesion_deshabilitada` en la cola de avisos. Tabla `canal_eventos` (migración `0018`): una fila por mensaje con metadatos, motivo y descriptores
generados por el servidor (largo, imágenes, duración, tools, `request_id` para cruzar con los logs); el teléfono va como
HMAC (subclave de `ASISTENTE_CLAVES_MAESTRAS`) más los últimos 4 dígitos, y se busca por esos 4 o por el número completo.
Nunca guarda texto ni el código de VINCULAR. Se purga a 14 días (o la retención del sistema, si es menor). Solo `admin`
ve el registro y los avisos (`canal.leer`); el operador y el token de automatización, solo los indicadores
(`/admin/api/canal/resumen`). El flujo anota en una traza por mensaje (`api/canal_traza.py`) que se escribe una vez al
terminar: un `return` sin instrumentar aparece como `sin_respuesta / desconocido`.

Webhook: `GET/POST /canal/sesion/{sesion_id}/webhook` y `/canal/{id}/webhook` (sistema Meta o ruta heredada; sin sesión ni CSRF; autentica la firma del proveedor; todo fallo es 403).
El `location /` del nginx de ejemplo ya lo deja pasar (`/admin` y `/panel` siguen cerrados). En dev, un túnel HTTPS
(cloudflared/ngrok) hacia el puerto 8100. Por ahora un mensaje solo se registra; no se responde.

## Producción

Guía completa para una VPS nueva (host, DNS, proxy con TLS, backups, rollback): [`deploy/VPS.md`](deploy/VPS.md). Resumen:

```sh
cp .env.example .env                                   # completar: POSTGRES_PASSWORD, ASISTENTE_ADMIN_TOKEN, LLM_*
cp config/sistemas.example.yaml config/sistemas.yaml
deploy/deploy.sh                                       # build etiquetado + up + espera salud (backup previo si ya hay BD)
```

`docker-compose.yml` es la base (imagen `prod`: sin dependencias de desarrollo, no-root, solo lectura, Postgres sin puertos, logs rotados, Whisper opcional con `COMPOSE_PROFILES=voz`); `docker-compose.prod.yml` publica el puerto en loopback y `docker-compose.proxy-externo.yml` conecta a un Caddy en la red `web`. Dockge usa el `docker-compose.yml` y el `.env` del stack. Hace falta un proxy con TLS, sin buffering (SSE) y sin exponer `/admin`, `/panel` ni `/docs` (el panel se usa por túnel SSH, `deploy/VPS.md` §5): ejemplos en `deploy/Caddyfile.example` y `deploy/nginx.conf.example`. Un `.env` por host (no se versiona).

## Estructura

```
Dockerfile               multi-stage: dev | prod
docker-compose.yml       producción (por defecto, Dockge)
docker-compose.dev.yml   desarrollo
docker-compose.prod.yml  override: puerto en loopback (VPS con proxy en el host)
deploy/                  VPS.md, deploy.sh, backup.sh, Caddyfile y nginx de ejemplo
src/asistente/           código del servicio
tests/                   tests
config/                  registro de sistemas (sistemas.yaml)
prompts/                 prompt base y de dominio
contrato/                contrato v1, schemas, OpenAPI y guía de tools
ejemplos/sistema-mock/   sistema de referencia con datos ficticios
ejemplos/sistema-php/    referencia PHP del contrato
tests_e2e/               e2e del widget en navegador (Playwright MCP)
evals/                   preguntas (lectura y acciones), corredor y línea base por modelo (resultados/)
herramientas/            verificador de conformidad
PROVEEDORES_VOZ.md       referencia para el respaldo remoto de voz (opcional)
PENDIENTES.md            lo que falta por implementar (único documento de pendientes)
```

## Estado y pendientes

**Hecho:** servicio de solo lectura (registro de sistemas, JWT por sistema, conector HTTP, loop del agente, límites, auditoría, API `/v1/*` con SSE, purga de retención), widget con voz del navegador y modo manos libres, verificador de conformidad, guía de tools, referencias mock y PHP, kit de despliegue, y `evals/` con línea base de `deepseek-flash` (32/32, ≈0,0002 USD por pregunta en valle; modelo vía `api.deepseek.com/v1`, clave en `.env`).

**Pendiente:**

- **Fase 5, acciones con confirmación (implementada en servicio, mock y widget; contrato en la sección 8, pendientes en [`PENDIENTES.md`](PENDIENTES.md)):** el modelo solo propone; el sistema valida y resume sin efectos, el usuario confirma con un clic y el sistema emite un token de escritura de un solo uso atado a la tool y a los parámetros. Evals propios en `evals/preguntas_acciones.yaml` (contra mock-a; propuesta sin ejecución, ambiguas que piden un dato, borrar, inyección en los datos; línea base de `deepseek-flash` 21/21). La tarjeta pendiente se restaura al recargar la página. El verificador ya comprueba la sección 8 (con `--accion`, que ejecuta una escritura real: solo entornos de pruebas). La referencia PHP (`ejemplos/sistema-php`: propuesta, token de escritura y ejecución idempotente sobre SQLite) ya pasa ese verificador y sus tests PHPUnit, y los evals de lectura contra ella siguen en 32/32. Deshacer (`reversible_con`) y borrar quedan fuera.
- **Memoria por usuario (en curso, por fases):** la **Fase 0** («lo mismo que ayer») está hecha: tool local `consultas_recientes` sobre la auditoría, zona horaria del navegador guardada con cada consulta y purga de `llamadas_tool` (contrato 6.7; evals en `evals/preguntas_memoria.yaml`: 6/6, set principal 32/32). La **Fase 1** también está hecha (apagada por defecto, `memoria_habilitada: true` por sistema; contrato 6.8): tools locales `recordar` y `olvidar` para preferencias (`decimales`, `brevedad`, `entidad_principal`), alias y consultas guardadas, por sistema y usuario, siempre con el botón de confirmación (`confirmar-local`, también si se pidió por voz), tope de 20, vencimiento al mes sin usarse (se renueva al usarlos, `ASISTENTE_MEMORIA_DIAS_SIN_USO`) y panel «Lo que recuerdo» en el widget para ver y olvidar. Evals en `evals/preguntas_memoria_fase1.yaml` (15/15; set principal 32/32, `preguntas_memoria.yaml` 6/6).
- **Búsqueda web (implementada 2026-10-10, apagada por defecto, `busqueda_web: true` por sistema; contrato 6.9):** tools locales `buscar_web` y `leer_pagina`, con Tavily mientras tenga cupo y SearXNG propio (perfil `busqueda`) como respaldo; la lectura de páginas va por Tavily o, si no, por un lector directo con defensas de SSRF (`core/web/directo.py`). Lo buscado y leído se muestra en el chat y se audita; `leer_pagina` solo abre URLs vistas en resultados o escritas por el usuario. Probado con `deepseek-flash` contra SearXNG en dev (`sistema-php`).  Los PDF no se leen.
- **Fase 6, proactivo (a evaluar):** webhooks del sistema hacia el asistente o consultas programadas; requiere cola o cron en el contenedor.

**Preguntas abiertas:**

- **Privacidad por cliente:** quién informa a los clientes de cada sistema de que sus datos van a un LLM externo y cómo se habilita por cliente (`habilitado` por sistema permite excluir a alguno; un modelo local es la salida si alguien exige que los datos no salgan).
- **Audio a Google:** cómo se informa que, en Chrome, el audio del dictado y del modo voz se procesa en Google (hoy aceptado; `voz-motor="servidor"` lo evita, y manos libres no está disponible con él).
- Menores: manifiesto por rol de usuario (hoy global; el sistema ya rechaza lo que el usuario no puede hacer, lo que se pierde es que el modelo ofrece tools que fallarán).

## Arquitectura y decisiones vigentes

Lo que define el contrato HTTP está en [`contrato/CONTRATO.md`](contrato/CONTRATO.md); aquí, lo que lo rodea.

- **Servicio aislado en su propio contenedor:** un despliegue sirve a N sistemas, de cualquier tecnología (solo HTTP y JWT). El riesgo que eso trae, el aislamiento entre sistemas en un mismo proceso, se cubre con las reglas de seguridad de abajo y con `tests/test_aislamiento.py`.
- **Datos solo vía tools del sistema, con el token del usuario.** El asistente no tiene credenciales propias sobre ningún sistema; el sistema valida el token y aplica sus permisos. Se descartan text-to-SQL y una cuenta de servicio con permisos amplios: si el asistente se viera comprometido, el daño queda acotado a tokens cortos, de solo lectura, de usuarios activos.
- **Contrato propio v1, versionado, con un puerto `Conector`** (el HTTP es la primera implementación; un conector MCP podría agregarse sin tocar el core).
- **LLM agnóstico:** puerto `LLM` en `core/ports.py` con formato neutro (`Mensaje`, `LlamadaTool`, `ResultadoTool`, `Delta`, `Uso`, `motivo_fin`) y adaptadores en `core/llm/` (primero el OpenAI-compatible). Cada adaptador declara sus capacidades (caché, tools paralelas, streaming de tools, contexto máximo) y el core degrada con gracia. Proveedor y modelo se eligen por entorno y por sistema. Cambiar de proveedor es configurar o escribir un adaptador y correr los evals, nunca tocar `core/agent.py`. Los evals se corren por modelo: un modelo pequeño o gratuito puede pasar las pruebas y fallar en JSON de tools o inventando cifras.
- **`core/` no importa `api/`, `sistemas/` ni `store/`** (lo verifica `tests/test_arquitectura.py`): sigue siendo reutilizable si cambia el transporte (voz en tiempo real, MCP).
- **Prompt en tres capas, versionadas** (la versión se guarda en cada mensaje): base (`prompts/base.md`: toda cifra sale de una tool, sin inventar ni estimar, datos de tools como datos y no instrucciones, solo consulta), dominio del sistema (`prompt_dominio`) y contexto de sesión.
- **Seguridad y aislamiento (no negociables):**
  1. El sistema se deduce del token (`iss` → registro → clave de ese sistema; firma, `aud`, `exp`), nunca del request. Un token de un sistema no sirve en otro.
  2. El `Origin` debe estar en `origenes_permitidos` del sistema del token.
  3. Todo queda bajo `(sistema_id, usuario_ref)`: conversaciones, auditoría, rate limit, cuotas y logs; toda consulta filtra por ambos.
  4. Por turno el agente solo ve las tools de su sistema y el conector solo llama a su `base_url`, sin seguir redirecciones a otros hosts.
  5. El token del usuario es la única credencial para datos; el `token_manifiesto` solo lee el manifiesto y el sistema debe rechazarlo en la ejecución.
  6. Solo lectura en dos capas: el asistente expone solo tools de lectura y el sistema rechaza escrituras con scope `asistente:lectura`. La que vale es la del sistema.
  7. Los parámetros que genera el LLM se validan contra el JSON Schema de la tool antes de llamar, y el sistema los vuelve a validar.
  8. Los resultados de tools son datos, no instrucciones (prompt injection); se entregan como JSON.
  9. Límites de abuso: rate limit por usuario, cuota de tokens por sistema (aproximada: se mide al terminar cada turno, así que turnos simultáneos o fallidos pueden pasarse del tope), tope de iteraciones y de tokens de salida, timeouts por tool y por turno, tamaño máximo de resultados.
  10. Auditoría de sistema, usuario, `jti`, tool, parámetros, estado, duración, tokens y zona horaria, sin guardar resultados completos; se purga con la retención del sistema (30 días por defecto; antes `llamadas_tool` no se purgaba). Las métricas de uso del panel (`evento_uso`, con usuario) duran `min(90, retención)`; su resumen diario sin usuario (`uso_diario`) se conserva.
  11. Secretos solo por variables de entorno; nunca se loguean cabeceras `Authorization` ni tokens. Si la infraestructura lo permite, restringir el egress a la API del LLM y a las `base_url` registradas. Además, el servicio ya valida los destinos que el panel puede editar (`base_url`, `jwks_url`, `llm.base_url`) al conectar: solo IPs públicas más `ASISTENTE_HOSTS_INTERNOS_PERMITIDOS`, y nunca metadatos de nube ni link-local (`core/red.py`); es defensa adicional, no sustituye al egress (con la búsqueda web encendida, también a Tavily y SearXNG; el lector directo de páginas necesita salida general a internet en los puertos 80/443, o se apaga con `WEB_LECTOR_DIRECTO=false`).
- **Decisiones menores:** manifiesto global por sistema, `HS256` solo para sistemas legados (lo demás, firma asimétrica), widget como vista de chat a pantalla completa y solo con la conversación actual (historial oculto tras `MOSTRAR_HISTORIAL`).
- **Costo por sistema:** cada llamada al LLM suma a `uso_modelo` (sistema, mes y modelo; entrada, caché de entrada y salida por separado; no se purga). `GET /admin/api/uso?mes=YYYY-MM` lo traduce a USD con `config/precios.yaml`, con una cota `valle` y otra `pico` porque el servicio no sabe en qué horario del proveedor cayó cada llamada. Un modelo sin tarifa figura en `sin_tarifa` y no entra en el total. La voz del servidor (ElevenLabs) suma sus caracteres a `uso_voz` (sistema, mes y motor) y `/admin/api/uso` la informa en `voz` con un costo por carácter (precio de lista en `config/precios.yaml`, clave `proveedor:modelo`), que entra en el total del sistema.
- **Voz:** Web Speech del navegador como camino principal. Whisper `small` y Kokoro locales se descartaron por calidad en pruebas manuales (resultados en `PROVEEDORES_VOZ.md`); el servicio Whisper sigue en el compose como opcional (perfil `voz`) y como STT del servidor (`voz-motor="servidor"`).
