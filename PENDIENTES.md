# Pendientes

Documento central de pendientes (revisión de Producto: 2026-11-04). El detalle de investigación y los planes de
Producto están en [`PLAN_PRODUCTO.md`](PLAN_PRODUCTO.md); son propuestas, no funcionalidades implementadas.
Las otras secciones conservan la revisión del 2026-10-19 y pueden requerir comprobar su vigencia.
Reglas del proyecto: responder en español, no hacer `git commit` (sugerir el mensaje), consultar al `asesor` antes de
decisiones de API pública o difíciles de revertir.

## Producto

- **Deshacer acciones (`reversible_con`).** Plan de implementación y pruebas en `PLAN_PRODUCTO.md`, sección 1.
  Requiere contrato de compensación con el anfitrión, resultado persistido y una nueva confirmación con token propio.
- **Conservar imágenes de referencia.** Decidido: conservarlas hasta crear una nueva conversación para ese usuario;
  en ese momento borrar las anteriores. Plan de persistencia, recuperación, borrado y pruebas en `PLAN_PRODUCTO.md`,
  sección 2. Aislamiento por sistema y usuario; el texto de conversaciones anteriores no se borra por esta regla.
- **Manifiesto por rol de usuario.** Investigación y alternativas en `PLAN_PRODUCTO.md`, sección 3. Propuesta inicial:
  catálogo global más capacidades efectivas emitidas por el anfitrión; los permisos siguen validándose al ejecutar.
- **Formulario pedido por una tool del sistema.** Hoy `pedir_datos` solo lo llama el modelo; que `crear_comprobante` devuelva un
  borrador estructurado y el widget lo dibuje exige un cambio de contrato. Detalle y contexto en `PLAN_CREAR_COMPROBANTE.md`
  de fiscalST (punto 3). Consultar al `asesor` antes.
- **Fase 6, proactivo (parcial).** Investigación en `PLAN_PRODUCTO.md`, sección 4. **Hecho (2026-11-09, fases A1–A3 del plan de
  fiscalST `PLAN_NOTIFICAR_WHATSAPP.md`):** avisos salientes del anfitrión por WhatsApp/OpenWA (`contrato/AVISOS.md`, tabla `avisos`,
  worker con lease, topes y espaciado, turno de contexto mínimo). Falta: **A4** adjunto PDF inline (nivel de tope de cuerpo
  intermedio en `tope_cuerpo.py`; hoy `adjunto` solo admite `null`); bandeja de avisos en el widget; programaciones y otros
  canales (Meta exigiría plantillas aprobadas); preferencias/baja por usuario. Atajos conocidos del worker: el espaciado y los topes
  salen de la tabla, pero los topes son «blandos» con varias réplicas (dos workers podrían pasarse por uno), no hay tope de
  intentos fallidos de autenticación por IP en `/sistemas/{id}/avisos` y `Meta` no está soportado para avisos.
## Modo voz continuo en el celular (spike sin probar)

Hoy el modo voz usa `SpeechRecognition` del navegador (y, con `voz-motor="servidor"`, captura por turno con VAD por
energía). Nada de lo siguiente existe; el spike previo se retiró y nunca se midió en un Android real.

- Captura con `AudioWorklet` a 16 kHz mono; VAD por energía con histéresis y pre-roll (Silero WASM solo si falla).
- STT por lotes por frase (`scribe_v2`) primero; tiempo real solo si la espera de 1,4-2,3 s se siente lenta. El tiempo
  real exigiría `POST /v1/voz/token-stt` (cambio de contrato, pedir confirmación).
- Palabra de activación: empezar sin ella («tocar para abrir la sesión» + silenciar); luego transcribir cada frase y
  buscarla, avisando de que el audio ambiente se envía.
- Subir o separar `ASISTENTE_VOZ_MAX_POR_MIN` (hoy 10; la voz continua con ruido lo roza y da 429).
- Como modo opcional («escucha continua»), nunca reemplazo de «tocar para hablar».
- Medir en un Android real: eco con parlante, ruido sostenido (tope 15 s), frases partidas, batería, pantalla apagada o
  pestaña en segundo plano, datos móviles, privacidad (`enable_logging`) y qué proveedor/costo se acepta.

## Apps cliente (escritorio y móvil): solo análisis, sin código

Se retoma con el panel cerrado (ya lo está). Objetivo: app instalable de escritorio (Win/macOS/Linux) y móvil
(Android/iOS); el widget web sigue igual para quien lo incruste.

- **Voz fuera del navegador:** Web Speech no funciona en WebView. Móvil: reconocimiento nativo por plugin. Escritorio:
  STT del servidor (hoy solo «tocar»; «libres» necesitaría VAD en cliente).
- **Shell (sin decidir):** recomendación provisional un cliente web con Capacitor (móvil) y Tauri 2 (escritorio)
  cargando `<asistente-chat>`. Alternativas: Tauri solo, RN/Expo + Electron, Flutter.
- **Login y JWT (el mayor riesgo; decisión de API pública, consultar al asesor):** el widget pide el token con cookies
  de la página del sistema (`credentials: same-origin`); una app no las tiene. Falta un flujo: login del sistema →
  deep link con código de un solo uso → canje por `{token, expira}` + renovación (Keychain/Keystore o BFF). Choca con
  «token solo en memoria» (CONTRATO §7). ZetaSoftware (auth por empresa, sin usuarios) no encaja.
- **CORS:** `origenes_permitidos` es por sistema; las apps usan orígenes compartidos (`capacitor://localhost`,
  `https://localhost`, `tauri://localhost`) → lista global de «orígenes de plataforma»; lo que separa empresas pasa a
  ser `iss`/`aud`.
- **Push:** no hay nada en el backend; confirmar antes si hace falta (APNs/FCM).
- **Distribución:** Apple Developer y Google Play, firma Windows/macOS (notarización), CI con matriz, updater de Tauri;
  Apple 4.2 rechaza webs envueltas sin funciones nativas.
- **Versionado de contratos:** solo v1; definir política antes de abrir más clientes.
- **Roles configurables del panel** y **baja de empresas** (hoy solo `habilitado=false`, sin `DELETE`).
- **Orden para validar barato:** (1) login/token en papel con el asesor y prototipo contra STMGIS (`localhost:8201`);
  (2) Tauri con voz del servidor; (3) Capacitor con voz nativa en iPhone y Android reales; (4) orígenes de plataforma,
  push, firma; (5) preguntar a 1-2 clientes si exigen instalador y push.

## Privacidad y proveedores

- Quién informa a los clientes de cada sistema de que sus datos van a un LLM externo y cómo se habilita por cliente
  (`habilitado` por sistema permite excluir; un modelo local es la salida si lo exigen).
- Cómo se informa que en Chrome el audio del dictado y del modo voz se procesa en Google (aceptado hoy;
  `voz-motor="servidor"` lo evita).
- Respaldo remoto de voz (opcional): medir ElevenLabs, OpenAI y Deepgram (ver `PROVEEDORES_VOZ.md`).

## Panel de administración

- **Sesión de OpenWA como entidad (hecho 2026-12-06; README, «Sesión de OpenWA compartida»).** Reemplaza el modelo de dueño e
  invitados. **Lo siguiente es Grupos de sistemas** (abajo), que ahora parte de sesiones ya iguales.

- **Grupos de sistemas (idea, 2026-12-05; consultar al `asesor` antes). Es lo siguiente.** Hay 15 sistemas y 14 son instancias de SGAgro:
  mismo código y mismo manifiesto (13 tools), solo cambian `id`, `nombre`, `base_url` (`https://<cliente>.sgagro.uy/public`),
  orígenes y secretos. Hoy cada cambio común (LLM, funciones, acciones, tools por WhatsApp, avisos, zona horaria,
  `prompt_dominio`, sesión OpenWA compartida) se repite a mano 11–14 veces y es fácil que las instancias diverjan.
  - **Qué se quiere:** agrupar sistemas (p. ej. grupo `sgagro`) y configurar en grupo: ver el grupo, aplicar un cambio a
    todos sus miembros, habilitar o deshabilitar en bloque, releer manifiestos en bloque, crear una instancia nueva desde
    el grupo pidiendo solo `id`, `nombre`, `base_url` y secretos.
  - **Opción A, acción masiva (más simple, primero):** un grupo es solo una etiqueta (`sistema.grupo`). El panel permite
    elegir campos y aplicarlos a todos los miembros, o a los seleccionados, como N guardados normales: misma validación,
    misma auditoría por sistema, concurrencia optimista por `version`, informe de cuáles fallaron. No cambia cómo se
    resuelve la config en runtime.
  - **Opción B, herencia:** el grupo tiene una config base y cada sistema guarda solo sus diferencias. Así las instancias
    no divergen, pero hay que resolver la config efectiva al cargar el registro, mostrar en el panel qué es heredado y qué
    es propio, y decidir qué pasa con `exportar-yaml` e `importar-yaml`. Más cara; hacerla solo si A no alcanza.
  - **Lo que nunca se comparte:** los secretos (`auth_hs256` o la clave pública, `token_manifiesto`, `token_canal`,
    `token_avisos`). Son por instancia, para aislar a los clientes. Tampoco el prefijo de vinculación, que es único por
    instancia (`whatsapp/openwa-sesion-entidad-plan.md`). Una acción masiva puede *pedir* cargar un secreto en cada
    miembro, pero cada uno con su propio valor.
  - **Relación con OpenWA:** sumar las instancias de SGAgro como miembros de la sesión `principal` es el primer caso de
    uso (prefijo, sesión, tools por WhatsApp y avisos en 11 sistemas). Patrinal se hace a mano; conviene tener la
    opción A antes de sumar el resto.
  - **Extras:** en la lista de Sistemas, filtrar y agrupar por grupo, y mostrar las diferencias de cada miembro respecto
    al resto del grupo (detectar instancias que divergieron). Métricas por grupo.

- **Registro de mensajería (hecho 2026-12-05; README, «Registro de mensajería»).** Opción de privacidad elegida: A+D
  (metadatos, motivo y descriptores, sin contenido; operador solo indicadores). Queda para después, si hace falta:
  - **B, ver la conversación desde el registro:** cambia el modelo de confianza (el admin vería resultados de tools con
    datos de negocio), exige guardar `usuario_ref` en el evento, cambiar `CONTRATO.md`/`CANAL_WHATSAPP.md` y auditar cada
    vista con motivo. Si se hace: por sistema, apagado por defecto y consultando al `asesor`.
  - El estado de entrega del proveedor (Meta `delivered`/`failed`) no se cruza todavía con el registro (vive en
    `canal_mensajes`, 8 días); OpenWA no informa entregas.
  - Alertas fuera del panel (p. ej. sondear `/admin/api/canal/resumen` con el token de automatización).

Sin otros pendientes de implementación (roles, retención de `admin_auditoria` y cambio de contraseña propia están hechos).
Menores: e2e de sistemas/login/cuenta (solo existe `tests_e2e/panel-metricas.e2e.js`); la Fase 4 (métricas) no tuvo
prueba manual con datos reales ni evals.
