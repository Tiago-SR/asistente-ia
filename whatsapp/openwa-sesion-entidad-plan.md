# Sesión de mensajería como entidad propia (plan)

Estado: **plan aprobado el 2026-12-05** (revisado con el `asesor` tres veces), pendiente de implementación. Sucede al modelo
«dueño + invitado» de [`openwa-sesion-compartida-plan.md`](openwa-sesion-compartida-plan.md): la sesión de OpenWA deja
de vivir dentro de un sistema y pasa a ser una entidad a la que los sistemas se unen por igual, cada uno con su prefijo.

## Por qué

Hoy la sesión vive en la config de fiscalst (`base_url`, `session_id`, `tope_avisos_sesion`, secretos `owa_*`) y los
demás se unen con `sesion_de: fiscalst`. Eso ata la sesión al ciclo de vida de fiscalst: no se le puede quitar el canal
ni moverlo mientras tenga invitados, si su config se rompe todos pierden el canal, y la sesión se nombra y se cuenta con
el id de un sistema. Se vienen 11 instancias de SGAgro.

## Decisiones

| # | Tema | Decisión |
|---|---|---|
| 1 | Referencia sistema → sesión | Columna `sistema.canal_sesion_id`, FK `ON DELETE RESTRICT`. El prefijo es columna (`sistema.canal_prefijo`) con índice único. |
| 2 | Webhook | Ruta canónica `/canal/sesion/{id}/webhook`. La vieja `/canal/{id}/webhook` queda para los sistemas Meta y para la **ruta heredada** de la sesión migrada (`/canal/fiscalst/webhook` → `principal`). En OpenWA no se toca nada al desplegar; cambiarlo a la ruta canónica es opcional y posterior. |
| 3 | Migración | Alembic `0019`, SQL más un paso en Python. La sesión de fiscalst se crea **con id nuevo** (decisión 7), así que sus secretos `owa_*` se re-cifran con el AAD nuevo usando `ASISTENTE_CLAVES_MAESTRAS` del entorno (el contenedor ya las tiene; sin ellas la app tampoco descifra ningún secreto). Las claves solo se piden si hay `owa_*` que mover. Las demás sesiones migradas, si las hubiera, también se renombran. `importar-yaml` no se usa; no se le agregan sesiones. |
| 4 | Prefijo | Obligatorio en todo sistema con OpenWA, `^[A-Z]{2,8}$`, **único entre todos los sistemas**. |
| 5 | Membresía inválida al cargar | El sistema sigue habilitado (web incluida), sin canal, con una advertencia visible. |
| 6 | Mover un sistema de sesión | Se desactivan sus vínculos (volver a vincular desde el número nuevo). |
| 7 | Sesión migrada | id **`principal`** (confirmado; inmutable), nombre «WhatsApp principal» (editable). Para no romper nada, la migración traslada al id nuevo todas las claves del canal que hoy usan `fiscalst` (ver «Renombre de la sesión de fiscalst») y la sesión conserva `/canal/fiscalst/webhook` como **ruta heredada** hasta que se reconfigure OpenWA. |
| 8 | Avisos con la sesión deshabilitada | Se difieren (`sesion_deshabilitada`) y vencen solo con `caducidad_h`. |
| 9 | Contratos | Prefijo de 2 a 8. Al terminar implementación y pruebas, revisar **todos** los contratos contra la realidad, escritos para que un LLM los implemente en el otro sistema. |
| 10 | Rotación de `owa_webhook_secret` | Sin `_anterior`: se documenta el procedimiento y su ventana de 403. |
| 11 | Meta → sesión OpenWA | También desactiva los vínculos (es un cambio de número, como la decisión 6). Hoy no hay ningún caso previsto. |
| 12 | Ids de sesión y de sistema | No pueden coincidir, en ningún sentido (409 `id_en_uso`); las rutas heredadas cuentan como ids. **Única excepción controlada:** la ruta heredada `fiscalst` coincide con el sistema `fiscalst` por construcción; la ruta resuelve a Meta solo si el sistema es Meta, `fiscalst` no puede pasar a Meta mientras exista la ruta, y las ediciones del propio sistema `fiscalst` no se rechazan por ella. |

Además, del asesor: **un solo camino de entrada**. Todo mensaje de una sesión OpenWA pasa por `enrutar` con las claves
de la sesión, tenga uno o varios miembros. Hoy, sin invitados, va directo a `procesar` con las claves del sistema; con
una sesión de id propio eso separaría el candado del turno del de los avisos y cambiaría las claves al sumar un miembro.

Por qué 12: sesiones y sistemas comparten el espacio de claves del canal (PK de `canal_mensajes`, índice único de
`canal_eventos (sesion_id, mensaje_id)`, `canal_firmas_invalidas`, cupos, candado y el selector de Mensajería). Un
sistema Meta `x` y una sesión `x` mezclarían sus datos.

## Modelo de datos

### Tablas nuevas

```
canal_sesion
  id               varchar(64) PK          -- ^[a-z0-9][a-z0-9_-]{0,63}$, inmutable
  nombre           varchar(200) NOT NULL
  proveedor        varchar(16)  NOT NULL   -- CHECK proveedor = 'openwa'
  habilitada       boolean      NOT NULL DEFAULT true
  config           jsonb        NOT NULL   -- {base_url, session_id, tope_avisos_sesion?}
  ruta_heredada    varchar(64)  NULL UNIQUE -- `fiscalst`: /canal/fiscalst/webhook sigue llegando aquí
  version          integer      NOT NULL DEFAULT 1
  actualizado_en   timestamptz  NOT NULL DEFAULT now()
  actualizado_por  varchar(200)

canal_sesion_secreto                         -- igual a sistema_secreto
  sesion_id        varchar(64) FK canal_sesion(id) ON DELETE CASCADE
  campo            varchar(64)               -- owa_api_key | owa_webhook_secret
  kid, nonce, cifrado, huella, actualizado_en NOT NULL, actualizado_por
  PK (sesion_id, campo)
```

- **AAD `sesion:<sesion_id>:<campo>`** (`cifrado.py` suma `cifrar_sesion`/`descifrar_sesion`, o un parámetro de
  ámbito). Con el prefijo `sesion:` un texto cifrado no puede pasar de `sistema_secreto` a `canal_sesion_secreto` ni al
  revés aunque alguna vez coincidieran id y campo. El docstring de `cifrado.py` lo explica.
- `ruta_heredada`: solo la escribe la migración; el panel permite **quitarla** (con confirmación: «OpenWA tiene que estar
  llamando ya a `/canal/sesion/<id>/webhook`»), no ponerla.
- `SesionOpenWAConfig` (`extra="forbid"`): `proveedor: "openwa"`, `base_url` (la regla de hoy), `session_id`
  (`^[A-Za-z0-9_-]{1,64}$`), `tope_avisos_sesion` (1–10000, `None` = 200). Si la config guardada no valida, la sesión
  carga **en error** (no es una excepción al cargar el registro).

### Columnas nuevas en `sistema`

```
canal_sesion_id  varchar(64) NULL  FK canal_sesion(id) ON DELETE RESTRICT
canal_prefijo    varchar(8)  NULL
CHECK ck_sistema_canal_prefijo   (canal_prefijo ~ '^[A-Z]{2,8}$')
CHECK ck_sistema_canal_ambos     ((canal_sesion_id IS NULL) = (canal_prefijo IS NULL))
CHECK ck_sistema_canal_openwa    ((canal_sesion_id IS NOT NULL)
                                  = coalesce(config->'canal_mensajeria'->>'proveedor' = 'openwa', false))
UNIQUE INDEX ux_sistema_canal_prefijo (canal_prefijo) WHERE canal_prefijo IS NOT NULL
INDEX ix_sistema_canal_sesion (canal_sesion_id)
```

- La BD garantiza que la sesión existe, que no se borra con miembros, que todo sistema OpenWA tiene sesión y prefijo y
  que el prefijo no se repite. Se va la carrera de `_verificar_sesion` (valida contra el registro en memoria).
- `models.py` declara todo esto (FK con `ondelete="RESTRICT"`, los tres CHECK y el índice parcial): los tests crean el
  esquema con `create_all` y deben correr con las restricciones reales.

### Locks

- La FK toma `FOR KEY SHARE` sobre la sesión al escribir un sistema. Editar una sesión o sus secretos toma
  **`FOR NO KEY UPDATE`** (el id es inmutable), que no choca con él.
- `eliminar_sesion` toma `FOR UPDATE` y puede chocar con una edición de sistema en orden inverso: un deadlock (`40P01`)
  o la violación de RESTRICT se traducen a 409 `sesion_con_miembros`, nunca a 500.

### En el modelo `Sistema`

- `CanalOpenWAConfig` queda `{proveedor: "openwa", sesion: str, prefijo: str, acciones, lecturas_bloqueadas}`. Se van
  `base_url`, `session_id`, `sesion_de`, `tope_avisos_sesion` y `propia`.
- `sesion` y `prefijo` viven en las columnas, no en el JSONB. Un solo helper **`config_de_fila(fila)`** arma la config
  canónica (JSONB + `id`, `nombre`, `habilitado` + `canal_mensajeria.{sesion, prefijo}` desde las columnas). Lo usan
  `leer_registro`, `_config_visible` (GET del panel, auditoría, `borrar_secreto`), `listar` y `exportar_yaml`.
  `config_json` excluye `canal_mensajeria.{sesion, prefijo}` (exclude anidado) y la escritura los pasa a las columnas.
  Así el GET→PUT del panel sin cambios es idempotente.
- `SECRETOS_CANAL["openwa"] = ()` para el sistema; los `owa_*` pasan a `SECRETOS_SESION`. `CAMPOS_SECRETOS` deja de
  incluirlos: `guardar_secreto` de un sistema los rechaza.
- `openwa.CanalOpenWA.crear` recibe `SesionOpenWAConfig` y lee sus secretos de `SECRETOS_SESION` (hoy usa
  `SECRETOS_CANAL["openwa"]`, que quedaría vacío). `canal_de_sesion` construye `CanalOpenWA` directo, sin
  `canales.para`.
- Meta no cambia.

## Registro en memoria (`sistemas/registro.py`)

- `leer_registro` lee `canal_sesion` y `canal_sesion_secreto` **en la misma transacción REPEATABLE READ**. `aplicar`
  recibe las sesiones como parámetro opcional (los tests en memoria pasan un helper `sesion_en_memoria(...)`).
- Estructuras que reemplazan a `_sesiones_owa` e `_invitados`:
  - `_sesiones: dict[str, SesionCargada]`: config, secretos, `habilitada` y su error (config inválida, secreto que no
    descifra o falta). El error es de la sesión: no deshabilita a ningún sistema.
  - `_miembros_todos: dict[sesion, tuple[ids]]`: **todos** los sistemas con esa `canal_sesion_id`, calculado desde las
    columnas (incluye deshabilitados y los que están en `errores`): sus envíos cuentan para el espaciado y los topes.
  - `advertencias: dict[sistema_id, str]`: sistemas cargados sin canal (decisión 5). **El `Sistema` no se toca**
    (`canal_mensajeria` sigue como está, así `_avisos_con_openwa` y `acciones` no cambian): es estado del registro que
    consultan `canal_de` y `miembros`.
- API:
  - `clave_sesion(sistema_id) -> str | None`: el valor de la columna (también con advertencia); `None` sin OpenWA. Los
    consumidores que necesitan un id para Meta usan `clave_sesion(x) or x` (`_alcance`, `api/avisos.py:122`,
    `_Registrando._evento`). Los demás llamadores (`avisos_flujo.py:76,138`, `_sesiones_canal`) solo ven sistemas
    OpenWA; el retorno tipado `str | None` hace que mypy marque cualquier uso sin el `or`.
  - `_alcance` (Mensajería) traduce una sesión que sea `ruta_heredada` a su sesión: un marcador viejo
    `#/mensajeria/fiscalst` sigue mostrando el historial (ahora bajo `principal`).
  - `sesion(id)`, `secreto_sesion(id, campo)`.
  - `miembros(id)`: habilitados, sin advertencia, ordenados por id (para enrutar).
  - `miembros_todos(id)`.
  - `sesiones()` para el panel.
  - Se borran `sesion_owa`, `sesiones_openwa`, `invitados` y `_validar_invitados`.
- Al cargar, una membresía inválida (sesión ausente del registro o prefijo repetido; solo posible saltándose las
  restricciones, p. ej. en tests de `aplicar`) deja a los sistemas afectados habilitados y con advertencia, todos los que
  chocan, sin precedencia.

## Canal y webhook (`api/canal.py`)

- `canal_de(svc, sistema_id, *, habilitado=True)`: Meta como hoy; OpenWA, el canal de su sesión si el sistema no tiene
  advertencia y la sesión existe, está habilitada, sin error y con secretos; si no, `None`.
- `canal_de_sesion(svc, sesion_id)`: `CanalOpenWA` con la config y los secretos de la sesión. Lo usan el webhook,
  `probar` y `canal_de`.
- Rutas:
  - `GET/POST /canal/sesion/{sesion_id}/webhook`: la sesión.
  - `GET/POST /canal/{id}/webhook`: si `id` es un sistema habilitado con Meta, Meta como hoy; si no, la sesión cuya
    `ruta_heredada` es `id` (solo `fiscalst` → `principal`); si no, 403. Una sesión nueva solo entra por la ruta canónica.
  - La unicidad de ids (decisión 12) incluye las rutas heredadas: el sistema `fiscalst` no puede pasar a Meta mientras la
    sesión conserve `ruta_heredada = fiscalst`.
- Una sesión acepta el webhook si existe, está habilitada, sin error y tiene **al menos un miembro habilitado**. Si no,
  403 (hoy: dueño deshabilitado sin invitados → 403). Toda falla es la misma 403.
- Para la sesión, `registrar_entrada`, `firma_invalida` y `reenvio` usan el **id de la sesión**. Siempre
  `enrutar(svc, sesion_id, canal, m)`.
- Docstring: «una ruta por sistema (Meta) o por sesión (OpenWA)».

## Enrutado (`api/canal_flujo.py`)

- `enrutar` corre siempre para OpenWA, con las claves de la sesión (cupo `entrada`, cupo `vincular`, candado, traza).
- **Destino en la traza**: si la sesión tiene un solo miembro habilitado, `t.destino(miembro)` al empezar, así los
  descartes (`sin_vinculo`, `cupo_entrada`) siguen con `canal_eventos.sistema_id` y aparecen en el registro por sistema,
  como hoy.
- **`VINCULAR`** (el prefijo es único en todo el registro):
  - prefijo de un sistema existente → solo a ese sistema si es miembro habilitado de **esta** sesión; si no, silencio;
  - sin prefijo, o con uno que no es de ningún sistema → al único miembro habilitado si hay uno solo (comportamiento de
    hoy sin invitados, `CANAL_WHATSAPP.md` §3.1); con 2 o más, silencio.
  - Así el código nunca llega a un sistema ajeno: `VINCULAR SGAPAT-…` con SGAgro deshabilitado no termina en fiscalST.
- El resto como hoy (vínculos activos entre los miembros habilitados, `CAMBIAR` y `ConNombre` con 2 o más vínculos).
- `procesar(..., sesion=None)` queda solo para Meta.
- `_clave`: Meta → `wa_app_secret`; OpenWA → `owa_webhook_secret` de la sesión (solo habilita `escribe`; el `1`/`2` no
  lleva firma).
- `canal_mensajes.registrar_salida` sigue con el sistema real; los estados de envío de OpenWA (hoy no se parsean) se
  posponen.

### Claves: qué pasa con fiscalST

| Clave | Hoy | Después | Cómo se mantiene la continuidad |
|---|---|---|---|
| Deduplicación `canal_mensajes` (entradas) | `sistema_id='fiscalst'` | `'principal'` | La migración mueve las filas `direccion='entrada'`. Las salidas quedan con el sistema real (`fiscalst`). |
| Cupos `entrada`/`vincular` (`contadores_uso`) | `sistema_id='fiscalst'`, ref `sha256("fiscalst:<num>")[:32]` | `'principal'`, ref `sha256("principal:<num>")[:32]` | La migración recalcula cada ref con `sha256()` de Postgres, tomando los números de las entradas de `canal_mensajes` (8 días: cubre las ventanas de minuto y día). Solo filas con `usuario_ref` que empieza con `entrada\x1f` o `vincular\x1f`; los contadores propios del sistema fiscalst (web, tokens) no se tocan. |
| Candado del número | `("fiscalst", num)` | `("principal", num)` | En memoria: el reinicio del despliegue lo vacía de todos modos. |
| `canal_eventos.sesion_id`, `canal_firmas_invalidas` | `fiscalst` | `principal` | La migración los actualiza: Mensajería ve el historial completo bajo la sesión nueva. |
| `canal_eventos.sistema_id` de un descarte (fiscalST solo) | `fiscalst` | `fiscalst` | Destino fijado con un solo miembro. |
| `conv_id_de`, `canal_vinculos`, acciones pendientes, cupo `opcion` | sistema destino | sistema destino | No cambian. |
| Firma (`_clave`) | `owa_webhook_secret` de fiscalst | el mismo valor | Re-cifrado con el AAD nuevo; el valor no cambia. |
| Webhook en OpenWA | `/canal/fiscalst/webhook` | el mismo | `ruta_heredada`. |
| Espaciado y topes de avisos | filas de `avisos` de los miembros | ídem | No dependen del id de la sesión. |

Diferencia menor y buscada: si en prod fiscalST hoy no tiene invitados, su `VINCULAR` pasa a correr dentro del candado
del número (con invitados ya es así).

## Avisos (`api/avisos_flujo.py`, `api/avisos.py`)

- `procesar_uno`:
  - Sistema OpenWA cuya sesión existe pero está deshabilitada, en error o sin secretos: `diferir` 15 min con
    `motivo_espera = "sesion_deshabilitada"`; vence solo con `caducidad_h`.
  - `canal_no_disponible` queda para config rota: sistema con advertencia o sin canal OpenWA.
  - Espaciado y tope por número: **siempre** sobre `miembros_todos(sesion)` (con un solo miembro es idéntico a hoy).
  - `tope_avisos_sesion` (de la sesión) con `len(miembros_todos) >= 2`.
  - `_hablando_con_otro`, `ConNombre` y `elegir` tras enviar: con 2 o más miembros **habilitados**.
- `_enviar`: `candado(clave_sesion(sistema_id), wa_id)`, el mismo que `enrutar`.
- `api/avisos.py:122` (aviso rechazado): `sesion=clave_sesion(sistema_id) or sistema_id`.
- Panel: el motivo `sesion_deshabilitada` en la cola de avisos de Mensajería.

## Escrituras

### Sesión (`sistemas/escritura_sesion.py`, nuevo; mismo patrón que la de sistemas)

- `crear_sesion(id, nombre, config, secretos?)`: id con `ID_RE`, inmutable; 409 `sesion_existente`; 409 `id_en_uso` si
  hay un sistema con ese id (decisión 12).
- `actualizar_sesion(id, cuerpo, version, *, confirmar, secretos?)`: `FOR NO KEY UPDATE`, versión optimista, valida
  `SesionOpenWAConfig`, incrementa `registro_version`, audita.
  - Cambiar `base_url` **borra `owa_api_key`** salvo que venga nueva; habilitada y sin la nueva → 409
    `base_url_requiere_token` (el mismo código y estado que los sistemas).
  - Con https salvo hosts internos permitidos (`_verificar_destinos`).
  - Con miembros, cambiar `base_url`/`session_id` o deshabilitar exige `confirmar=true` (409 `sesion_con_miembros` con
    la lista).
- `guardar_secreto_sesion` / `borrar_secreto_sesion`: `owa_webhook_secret` de 16 caracteres o más; versión optimista.
  Borrar un secreto de una sesión habilitada con miembros exige `confirmar` (409 `sesion_con_miembros`).
- `eliminar_sesion(id, version)`: solo sin miembros (SELECT previo para el mensaje; RESTRICT/`40P01` → 409).
- Auditoría: `sesion_crear`, `sesion_actualizar`, `sesion_secreto`, `sesion_secreto_borrar`, `sesion_eliminar`,
  `sesion_probar`; objetivo `sesion:<id>`; config sin secretos y, de los secretos, solo qué campos cambiaron.

### Sistema (`sistemas/escritura.py`)

- `crear_sistema` / `actualizar_sistema` escriben `canal_sesion_id` y `canal_prefijo` desde `canal_mensajeria`.
  - **Errores con nombre**: antes de escribir, un SELECT en la misma transacción da el mensaje (`sesion_inexistente`
    422; `prefijo_repetido` 409 con el sistema que lo usa; `id_en_uso` 409 si el id de un sistema nuevo es el de una
    sesión, o si un sistema pasa a Meta con el id de una sesión). Después, `flush()` explícito y un `IntegrityError`
    se traduce **por nombre de restricción** (PK → `sistema_existente`, FK → `sesion_inexistente`, índice único →
    `prefijo_repetido`, CHECK → 422 `config_invalida`). Hoy `crear_sistema` traduce cualquier `IntegrityError` a
    `sistema_existente` (`escritura.py:197`) y `actualizar_sistema` no captura nada.
  - **Cambio de número** (exige `confirmar=true`; sin él, 409 `cambio_de_sesion` con `vinculos_activos: n`): pasar de
    la sesión X a otra cosa (otra sesión, Meta o ninguno) o de Meta a una sesión (decisión 11). En la misma transacción,
    `UPDATE canal_vinculos SET activo=false WHERE sistema_id = …`, auditado con la cantidad. Sus avisos pendientes
    fallan solos al enviarse (`vinculo_no_vigente`). Unirse desde «sin canal» no desactiva nada.
  - Cambiar el prefijo se permite; el panel advierte que el anfitrión debe emitir códigos con el nuevo.
- Las filas tocadas incrementan `sistema.version`.
- `_vista` deja de listar `owa_*`.
- `rotar_clave` re-cifra también `canal_sesion_secreto`, en la misma transacción.
- `importar-yaml` rechaza `canal_mensajeria` con OpenWA («configurar desde el panel»); `exportar-yaml` emite
  `canal_mensajeria: {proveedor: openwa, sesion, prefijo, …}` sin la sesión y lo dice en la ayuda del comando.

## API de admin (`api/admin.py`)

| Método y ruta | Permiso | Qué hace |
|---|---|---|
| `GET /admin/api/sesiones` | `sistemas.leer` (admin y token) | Lista: id, nombre, habilitada, estado (`ok`, `incompleta`, `error`), miembros `{id, nombre, prefijo, habilitado}`, ruta del webhook. |
| `GET /admin/api/sesiones/{id}` | `sistemas.leer` | Además config, versión y secretos (`configurado`, huella, fecha). |
| `POST /admin/api/sesiones` | `sistemas.escribir` | Crear. |
| `PUT /admin/api/sesiones/{id}` | `sistemas.escribir` | `nombre`, `habilitada`, `config`, `version`, `confirmar`, secretos opcionales. |
| `PUT/DELETE /admin/api/sesiones/{id}/secretos/{campo}` | `sistemas.escribir` | `owa_api_key` / `owa_webhook_secret` (`DELETE` con `confirmar`). |
| `DELETE /admin/api/sesiones/{id}?version=` | `sistemas.escribir` | Solo sin miembros. |
| `POST /admin/api/sesiones/{id}/probar` | `sistemas.escribir` | «Probar conexión», auditado. |

- `_Actualizar` (sistema) suma `confirmar: bool = False` (es `extra="forbid"`).
- `_verificar_destinos` mira el `base_url` de la sesión, no el de `canal_mensajeria`. Se borra `_verificar_sesion`.
- `GET /sistemas/{id}`: `sesiones` (id, nombre) para el selector, `vinculos_activos` (para el diálogo) y `advertencia`;
  se van `sesiones_openwa` e `invitados`. `GET /sistemas`: muestra la advertencia de canal.
- `POST /sistemas/{id}/canal/probar`: con OpenWA prueba su sesión.
- `/canal/*` mantienen sus permisos (`/canal/sesiones` y el resumen, también operador y token). `_sesiones_canal` arma
  las sesiones desde la entidad con `miembros_todos` (el historial de un miembro deshabilitado no desaparece) y sin rol
  «dueño»; un sistema Meta sigue siendo su propia «sesión». `_alcance` usa `clave_sesion(x) or x`.

## Panel

- **Página nueva `Sesiones`** (`#/sesiones`, `#/sesiones/<id>`; botón en la barra, solo admin): lista (nombre, estado,
  miembros, webhook) y detalle (nombre, habilitada, `base_url`, `session_id`, `tope_avisos_sesion`, secretos, «Probar
  conexión», miembros con enlace, «Eliminar» solo sin miembros). Confirmaciones al cambiar `base_url`/`session_id`,
  deshabilitar o borrar un secreto con miembros. Ayuda: el webhook a registrar en OpenWA y la rotación de
  `owa_webhook_secret` (cargarlo aquí y en OpenWA casi a la vez; en el medio, 403).
- **`Sistema.tsx`, canal OpenWA**: selector de sesión, `prefijo` obligatorio («2 a 8 letras, único entre sistemas; el
  anfitrión debe emitir `VINCULAR <PREFIJO>-…`»), `acciones` y lecturas. Se van `base_url`, `session_id`,
  `tope_avisos_sesion`, «sesión propia» y los secretos `owa_*`. Al cambiar de número, diálogo con `vinculos_activos` y
  reenvío con `confirmar`. Muestra la advertencia.
- **`Mensajeria.tsx`**: el selector con el nombre de la sesión; se va «dueño/invitado».
- **`lib/api.ts`**: tipos y endpoints de sesiones, `confirmar`, códigos `sesion_con_miembros`, `sesion_inexistente`,
  `prefijo_repetido`, `cambio_de_sesion`, `id_en_uso`, `sesion_existente` (se va `sesion_con_invitados`).
- `npx tsc -b` y `npm run lint` en el contenedor `panel`, sin advertencias nuevas.

## Migración `0019` (alembic, SQL crudo; claves solo para re-cifrar `owa_*`)

No importa nada de la app (ni modelos ni `cifrado.py`), para que cambios futuros no alteren lo que hace: lee
`ASISTENTE_CLAVES_MAESTRAS` con el mismo formato `kid:base64,…` y usa AES-GCM de `cryptography` directamente. Corre al
arrancar el contenedor, antes de servir: no hay tráfico en medio.

### Renombre de la sesión de fiscalst

- Nombre del id nuevo: `principal` (confirmado). Regla general para cualquier otra sesión propia que exista en prod:
  `left(<id del dueño>, 61) || '-wa'`. Las comprobaciones previas abortan si ya existe un sistema con el id nuevo.
- Pasos, dentro de la misma transacción del upgrade (después de crear la sesión), **en este orden** y calculados en
  Python (la migración ya corre Python para cifrar):
  1. `contadores_uso`: se leen los números de las entradas de `canal_mensajes` con `sistema_id = 'fiscalst'` y, para
     cada fila con `left(usuario_ref, 8)` igual a `'entrada' + '\x1f'` o `left(usuario_ref, 9)` igual a
     `'vincular' + '\x1f'`, el ref viejo se mapea al nuevo con `hashlib.sha256(f"principal:{num}".encode())
     .hexdigest()[:32]` (la misma fórmula que `_cupo`, sin una segunda implementación en SQL). Las globales (`…\x1f*`)
     cambian solo de `sistema_id`; las que no se pudieron mapear se borran (no tenían actividad en la ventana; las
     ventanas son de minuto y día y `canal_mensajes` guarda 8 días). Los contadores web y de tokens de fiscalst no se
     tocan (un `sub` web no puede llevar `\x1f`).
  2. `UPDATE canal_mensajes SET sistema_id = 'principal' WHERE sistema_id = 'fiscalst' AND direccion = 'entrada'`.
  3. `UPDATE canal_eventos SET sesion_id = 'principal' WHERE sesion_id = 'fiscalst'` y lo mismo en
     `canal_firmas_invalidas.sistema_id`.
  4. `ruta_heredada = 'fiscalst'`.
- Re-cifrado: se descifra cada `owa_*` con AAD `fiscalst:<campo>` y se cifra con `sesion:principal:<campo>` (clave
  activa; la `huella` queda igual porque el valor no cambia). AES-GCM se reimplementa en la migración (unas líneas con
  `cryptography`) para que un cambio futuro de `cifrado.py` no cambie su significado. El cifrador se crea **solo si
  hay `owa_*` que mover**: una BD sin OpenWA migra sin claves. Si hay secretos y falta la clave o uno no descifra, la
  migración aborta (la app tampoco podría usarlo).

### upgrade

1. Comprobaciones que **abortan** con un mensaje que lista los ids (sobre **todas** las filas, deshabilitadas
   incluidas; misma semántica de null de JSON que el bloque `psql` previo, `->>'campo' IS NOT NULL`):
   - OpenWA sin `prefijo` o con uno fuera de `^[A-Z]{2,8}$`;
   - prefijos repetidos;
   - `sesion_de` a un sistema inexistente, a sí mismo, a otro invitado (cadena) o a uno sin `base_url`;
   - OpenWA con `base_url` y `sesion_de` a la vez, o sin ninguno.
2. Crear `canal_sesion` y `canal_sesion_secreto`; agregar las columnas de `sistema` **sin** los CHECK ni el índice.
3. Por cada sistema con OpenWA propio (`base_url`):
   - `INSERT canal_sesion`: id nuevo (arriba), `nombre` = «WhatsApp principal» para `fiscalst` y
     `left('WhatsApp de ' || nombre, 200)` para otros, `ruta_heredada` = id del dueño, `habilitada` true, config
     `{proveedor, base_url, session_id, tope_avisos_sesion si está}`;
   - `INSERT canal_sesion_secreto` con los `owa_*` re-cifrados y `DELETE` de esos campos en `sistema_secreto`;
   - el traslado de claves de «Renombre de la sesión de fiscalst».
4. Un solo `UPDATE` por sistema OpenWA: `canal_sesion_id` (la sesión nueva de su dueño), `canal_prefijo`, el JSONB sin
   `base_url`, `session_id`, `sesion_de`, `tope_avisos_sesion` ni `prefijo`, y `version = version + 1`.
5. Crear los CHECK, la FK y el índice único (validan los datos ya movidos).
6. Incrementar `registro_version`.

### downgrade

- **Falla explícitamente** si hay algo que el modelo viejo no representa: una sesión sin `ruta_heredada` o cuya
  `ruta_heredada` no es un miembro (el «dueño»), una sesión sin miembros, o una sesión deshabilitada.
- Si no: devuelve `base_url`, `session_id`, `tope_avisos_sesion` y `prefijo` al JSONB del dueño y `sesion_de` + `prefijo`
  al de los demás; re-cifra los `owa_*` de vuelta con AAD `<dueño>:<campo>`; deshace el traslado de claves (entradas de
  `canal_mensajes`, `contadores_uso` con el ref recalculado, `canal_eventos`, firmas); borra CHECK, índices y columnas de
  `sistema` **antes** que las tablas; incrementa `version` y `registro_version`. Los vínculos desactivados no se
  reactivan.

## Despliegue sin corte para fiscalST

1. **Antes, en prod, con el código viejo:** correr las comprobaciones del paso 1 del upgrade (bloque `psql` listo para
   copiar, en el PR). Si fiscalst no tiene `prefijo`, ponerle `FST` desde el panel (el código viejo lo acepta).
   Comprobar que el anfitrión de fiscalST emite `VINCULAR FST-…` (sin eso, cuando la sesión tenga un segundo miembro su
   vinculación queda muda).
2. `deploy/deploy.sh` (sin argumentos: pull de `main`, backup previo, build con el hash de HEAD, `up -d`). El contenedor
   nuevo migra `0019` y arranca; es el corte de reinicio de cualquier despliegue. OpenWA sigue llamando a
   `/canal/fiscalst/webhook` (ruta heredada).
3. Comprobar en prod: un mensaje de un usuario de fiscalST, una confirmación `1`/`2` y un aviso; en Mensajería, el
   historial viejo y las entradas nuevas juntos bajo «WhatsApp principal»; en el panel, la sesión con sus miembros.
4. **Más adelante, cuando convenga** (no es necesario para nada): cambiar en OpenWA el webhook a
   `/canal/sesion/principal/webhook`, comprobar que entran mensajes por la ruta nueva y quitar la ruta heredada desde el
   panel. Mientras tanto `/canal/fiscalst/webhook` sigue funcionando.
5. Recién después del paso 3, sumar instancias de SGAgro (cada una se une a `principal` con su prefijo).

- **Si la migración aborta**: la cadena corre en una sola transacción (`migrations/env.py`), así que la BD queda en
  `0018`. Pero `up -d` ya reemplazó el contenedor viejo: **es un corte** hasta `deploy/deploy.sh rollback <tag
  anterior>` (manual). Por eso las comprobaciones del paso 1 son obligatorias.
- **Rollback después de migrar**: `deploy/deploy.sh rollback <tag anterior>` baja `0019` (pide confirmación). Solo es
  posible mientras no haya otra sesión, una deshabilitada o una sin «dueño»; después, el downgrade falla y se arregla
  hacia adelante. El downgrade corre con `exec` en el contenedor nuevo, que sigue atendiendo: las pocas entradas que
  lleguen durante o después del traslado inverso quedan bajo `principal` y, con la imagen vieja, un reenvío de ellas se
  respondería dos veces (ventana mínima, aceptada).

## Cambios por archivo

| Archivo | Cambio |
|---|---|
| `store/migrations/versions/0019_sesion_entidad.py` | Nuevo (arriba). |
| `store/models.py` | `CanalSesion`, `CanalSesionSecreto`; columnas, FK, CHECK e índice de `SistemaRegistro`. |
| `core/canales/config.py` | `CanalOpenWAConfig` nuevo, `SesionOpenWAConfig`, `SECRETOS_SESION`; `secretos_de` sin el caso invitado. |
| `core/canales/openwa.py` | `crear` recibe `SesionOpenWAConfig` y usa `SECRETOS_SESION`. |
| `sistemas/cifrado.py` | Docstring del AAD. |
| `sistemas/registro.py` | Sesiones, `miembros`, `miembros_todos`, `advertencias`; fuera lo del modelo dueño/invitado. |
| `sistemas/registro_bd.py` | `config_de_fila`; leer sesiones; `config_json` con exclude anidado; `rotar_clave`; YAML. |
| `sistemas/escritura.py` | `config_de_fila` en `_config_visible`/`listar`; columnas de canal; cambio de número con `confirmar`; errores por restricción. |
| `sistemas/escritura_sesion.py` | Nuevo. |
| `sistemas/cli.py` | Mensajes de `importar-yaml`/`exportar-yaml`. |
| `api/canal.py` | Rutas, `canal_de`, `canal_de_sesion`, `_canal`, siempre `enrutar` para OpenWA. |
| `api/canal_flujo.py` | `enrutar` (destino con un miembro, regla de `VINCULAR`), `_clave`, `_Registrando._evento`. |
| `api/avisos_flujo.py` | `sesion_deshabilitada`, `miembros_todos`, tope de la sesión. |
| `api/avisos.py` | `clave_sesion(x) or x` en el rechazo. |
| `retencion.py`, `store/canal_eventos.py` | Las filas de una sesión sin sistema (CAMBIAR, prefijo desconocido, sin vínculo con 2+ miembros) se purgan a `min(14, retencion_dias)` del miembro con menor retención (hoy lo hacía la retención del dueño); `purgar_viejos` sigue como tope. |
| `api/admin.py` | Endpoints de sesiones; `confirmar`; vista y lista de sistemas; `probar_canal`; `_sesiones_canal`, `_alcance`; fuera `_verificar_sesion`. |
| `panel/src/pages/Sesiones.tsx`, `Sesion.tsx` | Nuevos. |
| `panel/src/App.tsx`, `lib/api.ts`, `pages/Sistema.tsx`, `pages/Mensajeria.tsx` | Arriba. |
| `tests/conftest.py` | Helper de sesiones en memoria para `aplicar`. |
| `tests/test_caracterizacion_fiscalst.py` | Nuevo, **escrito y en verde antes del refactor** (ver pruebas 1–6). |
| `tests/test_migracion_0019.py` | Nuevo: harness alembic sobre una BD aparte. |
| `tests/test_sesion_entidad.py` | Nuevo. `test_sesion_compartida.py` se adapta; `test_canal_registro.py` y los que usan `sesion_de`/`base_url` en OpenWA ajustan fixtures. |
| `README.md`, `PENDIENTES.md`, `whatsapp/openwa-sesion-compartida-plan.md` | Al final (Fase 3). |
| `contrato/*.md` | Al final: revisión completa (decisión 9). |

## Casos de prueba

### Caracterización de fiscalST (se escriben primero, con literales fijos)

1. Claves de hoy: dedup `("fiscalst", mid)`; cupo con `sistema_id="fiscalst"` y ref `sha256("fiscalst:<num>")[:32]`;
   candado `("fiscalst", num)`; `canal_eventos.sesion_id="fiscalst"` y `sistema_id="fiscalst"` en un descarte;
   `conv_id_de("fiscalst", ref, num)`. Después del cambio, el mismo test con las claves `principal` (salvo `conv_id` y
   `sistema_id` del descarte, que siguen en `fiscalst`).
2. Llamadas HTTP (mock que las registra), iguales a las de hoy: un mensaje, `VINCULAR FST-…` y `VINCULAR` sin prefijo con
   un solo miembro (va a fiscalST).
3. Filas sembradas con las claves que escribe el código viejo (acción `pendiente` con su `conv_id`): el código nuevo la
   confirma con `1`.
4. Fila sembrada en `canal_mensajes` con `sistema_id='fiscalst'`: el mismo id que llega por el webhook se descarta como
   reenvío.
5. Un aviso de fiscalST sale con el mismo espaciado y topes.
6. `/canal/fiscalst/webhook` acepta la firma con el mismo `owa_webhook_secret`.

### Migración (harness: BD aparte, `alembic upgrade 0018`, sembrar, `upgrade 0019`, `downgrade 0018`)

7. Con fiscalst (propia, `FST`) y patrinal-prueba (`sesion_de`, `SGAPAT`): la sesión `principal` «WhatsApp principal»
   con `ruta_heredada='fiscalst'`, los `owa_*` re-cifrados (mismo valor y huella, AAD `sesion:principal:…`) y borrados
   del sistema, `version` sube.
7b. Continuidad del renombre, sembrando datos con el formato viejo: una entrada de `canal_mensajes` reenviada después
   de migrar se descarta como reenvío; un número con 3 intentos de `VINCULAR` en el minuto sigue bloqueado después de
   migrar (cupo recalculado); los contadores web y de tokens de fiscalst quedan intactos; Mensajería muestra los
   eventos viejos bajo `principal`; `/canal/fiscalst/webhook` llega a la sesión.
8. Variantes: dueño deshabilitado, sin secretos, sin `tope_avisos_sesion`, nombre de 200 caracteres; BD sin OpenWA y
   **sin claves maestras** → migra; con `owa_*` y sin claves → aborta; ya existe un sistema `principal` → aborta.
9. Aborta con los ids que fallan: OpenWA sin prefijo, prefijo inválido, repetido, `sesion_de` inexistente, a sí mismo o
   encadenado.
10. Ida y vuelta upgrade → downgrade → upgrade: los secretos descifran al mismo valor y conservan la `huella` (el texto
    cifrado cambia: el nonce es aleatorio), y el traslado de claves vuelve a su estado; el downgrade falla con una sesión
    sin «dueño», sin miembros o deshabilitada.

### Entidad y ciclo de vida

11. Sesión de id propio con un miembro: el turno y el aviso comparten el candado `(sesion, num)`; cupo y traza con el id
    de la sesión; al sumar un segundo miembro las claves no cambian.
12. `VINCULAR`: con un miembro y sin prefijo va a él; con dos y sin prefijo, silencio sin llamadas; con el prefijo de un
    miembro deshabilitado o de un sistema de otra sesión, silencio aunque haya un solo miembro habilitado.
13. Sesión deshabilitada: webhook 403; avisos `pendiente` con `sesion_deshabilitada`; al rehabilitar salen con
    espaciado.
14. Sesión sin miembros habilitados: 403.
15. Deshabilitar un miembro no corta a los demás y sus envíos de 24 h siguen contando para el espaciado y
    `tope_avisos_sesion`; su historial sigue en Mensajería.
16. Borrar una sesión con miembros: 409; sin miembros: se borra con sus secretos.
17. Cambio de número (sesión→sesión, sesión→Meta, sesión→ninguno, Meta→sesión): sin `confirmar` 409 con la cantidad;
    con `confirmar`, vínculos inactivos y avisos pendientes `vinculo_no_vigente`. Unirse desde «sin canal» no desactiva.
18. GET→PUT sin cambios de un sistema OpenWA: 200, sin `cambio_de_sesion`. Borrar `token_canal` de un sistema OpenWA
    habilitado funciona.
19. Prefijo: repetido en `crear_sistema` y en `actualizar_sistema` → 409 `prefijo_repetido`; dos PUT concurrentes con el
    mismo prefijo → uno 409, ninguno 500; fuera de `^[A-Z]{2,8}$` → 422; OpenWA sin prefijo → 422.
20. Membresía inválida en `aplicar` (prefijo repetido inyectado en memoria): ambos habilitados, sin canal, con
    advertencia, la web sigue; uno con avisos habilitados no queda deshabilitado.
21. Sesión con config inválida o un secreto que no descifra: la sesión en error, sus miembros sin canal, el resto intacto.
22. Cambiar `base_url` de la sesión borra `owa_api_key` salvo nueva (409 `base_url_requiere_token` si habilitada); con
    miembros exige `confirmar`; `http` a host no interno → 422. Borrar un secreto con miembros exige `confirmar`.
23. `guardar_secreto` de un sistema con `owa_api_key`: rechazado.
24. Rutas: `/canal/sesion/x/webhook` llega a la sesión `x` y `/canal/x/webhook` no (403), salvo la ruta heredada;
    crear una sesión con el id de un sistema o de una ruta heredada (o un sistema con el id de una sesión) → 409
    `id_en_uso`; `fiscalst` no puede pasar a Meta mientras exista la ruta heredada; quitar la ruta heredada exige
    `confirmar` y después `/canal/fiscalst/webhook` da 403. Toda falla, la misma 403.
25. `rotar_clave` re-cifra los secretos de sesiones.
26. Aviso rechazado (409/422/429) de un sistema de una sesión con id propio: se registra con el id de la sesión.
27. Permisos: operador sin `/admin/api/sesiones`, con `/canal/sesiones`; el token lee, no escribe. Auditoría con objetivo
    `sesion:<id>`, incluido `probar`.
28. Borrar una sesión mientras se edita un miembro: 409, nunca 500.
29. Los casos vigentes de `test_sesion_compartida.py` (enrutado, `CAMBIAR`, `[Nombre]`, avisos diferidos por
    conversación, tope de la sesión) pasan sobre la entidad.

### Prueba real en dev (Fase 3)

- Migrar la BD de dev (fiscalst + patrinal-prueba): fiscalST responde, `1`/`2` y aviso; patrinal-prueba vincula
  (`VINCULAR SGAPAT-…`), conversa y recibe avisos.
- Deshabilitar la sesión un rato y ver qué hace OpenWA con los 403 sostenidos (¿reintenta?, ¿desactiva el webhook?). Si
  lo desactiva, avisarlo en el panel junto al interruptor.

## Orden de implementación

1. Tests de caracterización de fiscalST (1–6) en verde con el código actual.
2. Modelos y migración `0019` con su harness (7–10).
3. Registro, canal, enrutado y avisos (11–15, 20–21, 26, 29).
4. Escrituras y API de admin (16–19, 22–25, 27–28).
5. Panel.
6. Prueba real en dev, documentación y revisión de contratos.

## Riesgos

- **La migración aborta en prod** → corte hasta el rollback manual. Mitigación: comprobaciones previas obligatorias
  (paso 1 del despliegue) con las mismas consultas que la migración.
- **Rollback acotado**: con otra sesión, una deshabilitada o sin «dueño», el downgrade falla; se arregla hacia adelante.
- **Cambiar de número obliga a volver a vincular** (buscado). El diálogo muestra cuántos vínculos se desactivan.
- **El renombre toca datos operativos** (entradas de `canal_mensajes`, `contadores_uso`, `canal_eventos`, firmas). Un
  error ahí no corta el servicio pero sí la deduplicación o los cupos por un día: lo cubren las pruebas 7b y 10 (ida y
  vuelta). La migración necesita `ASISTENTE_CLAVES_MAESTRAS` (ya presente en el contenedor).
- **Ruta heredada**: hasta reconfigurar OpenWA, `fiscalst` sigue siendo una ruta de webhook y el sistema `fiscalst` no
  puede pasar a Meta. Quitarla antes de cambiar OpenWA corta el canal: el panel lo advierte.
- **Baneo**: sigue siendo el riesgo de fondo; el semáforo de salida por sesión va antes de la tercera instancia.
- **Prefijo del lado de SGAgro**: no sabemos si valida 2–5 letras; `SGAPAT` (6) podría rechazarse allá. Se resuelve en la
  revisión de contratos y se verifica con la primera instancia real.

## Se pospone

- Estados de entrega por sesión (OpenWA no los informa).
- `owa_webhook_secret_anterior`.
- Espaciado de avisos propio de la sesión (hoy sale de `pausa_min_s`/`pausa_max_s` del sistema del aviso).
- Sesiones con Meta.
- Grupos de sistemas (después de esto, `PENDIENTES.md`).
