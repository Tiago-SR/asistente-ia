# SGAgro → WhatsApp (OpenWA): enviar avisos a números vinculados

Guía práctica para que SGAgro mande mensajes de WhatsApp a sus usuarios a través del asistente. El asistente hace solo
de **transporte**: recibe el aviso, lo encola, lo envía por OpenWA y devuelve su estado. No interpreta el texto ni pasa
por el modelo. Contrato completo: `contrato/AVISOS.md` (avisos) y `contrato/CANAL_WHATSAPP.md` (vinculación).

> **Importante:** no se puede escribir a cualquier número. Solo a números **vinculados** a un usuario de SGAgro (el
> usuario lo vincula una vez desde su sesión web, §2). Un número sin vínculo vigente devuelve `422 destinatario_invalido`.

> **Cada instancia es un sistema aparte.** En el asistente cada cliente de SGAgro (`patrinal`, `atipay`, `branol`, …)
> es un sistema distinto, con su propio `id`, sus propios tokens y su propio prefijo de vinculación. El código de
> SGAgro es uno solo: todo lo que cambia entre instancias sale del `.env` de cada una (§4.1). Los ejemplos de esta guía
> usan `patrinal`, la primera instancia que se conecta.

---

## 0. Aclaraciones antes de empezar

1. **«Números configurados» = números vinculados.** No existe una lista de números que se cargue a mano ni en SGAgro
   ni en el asistente. Cada usuario vincula su propio número con un código (§2). Los destinatarios posibles son
   exactamente los vínculos activos de la tabla de SGAgro, y cada aviso va a **un** número y **un** usuario. Para
   avisar a varios, se manda un aviso por destinatario, cada uno con su propio `id_evento`.
2. **El `usuario_ref` tiene que ser el dueño del vínculo.** Es el `sub` que SGAgro pone en sus JWT para ese usuario
   (el mismo que devuelve `/asistente/canal/token` para ese `wa_id`). Si no coincide → `422 destinatario_invalido`.
3. **Un número recién vinculado se puede usar enseguida.** Al vincular, el asistente pide un token a
   `/asistente/canal/token` y así aprende de qué usuario es el número. Si ese paso falla (p. ej. `/token` da error), el
   número todavía no recibe avisos hasta que el usuario escriba algo por WhatsApp.
4. **Los avisos no mantienen vivo el vínculo.** Un vínculo vence a los **30 días sin que el usuario escriba** o a los
   **90 días desde el alta**. Enviarle avisos no cuenta como uso. Si un usuario solo recibe avisos y nunca contesta, a
   los 30 días el aviso da `422` y hay que volver a vincular. SGAgro debería aplicar los mismos plazos en su tabla
   (y mostrar «vence el …» en la pantalla de números vinculados).
5. **Tipos de aviso.** Hoy solo se aceptan `refacturacion_pendiente` y `refacturacion_resultado`. Cualquier otro
   `tipo` (p. ej. `vencimiento_contrato`) primero lo tiene que agregar el operador a la lista del sistema; si no →
   `422 tipo_no_permitido`. El `tipo` también define la frase que queda en el historial del chat
   («Aviso enviado: refacturación pendiente, ref F-1234»).
6. **Aceptado no es entregado.** `202` solo significa que el aviso quedó guardado en la cola. La salida se espacia
   (8–20 s entre mensajes) y tiene topes diarios, así que puede tardar. El resultado real se ve con el `GET` (§3.3).
7. **Si el usuario contesta, le responde el asistente, no SGAgro.** La respuesta entra al chat del asistente con el
   contexto del aviso, y el asistente consulta los datos de SGAgro con sus tools (y, si están habilitadas, propone
   acciones con confirmación `1`/`2`). SGAgro no recibe la respuesta del WhatsApp directamente.
8. **Solo texto plano.** Sin adjuntos ni botones (por ahora). WhatsApp respeta los `*negrita*` y `_cursiva_` y los
   saltos de línea (`\n` en el JSON). Los enlaces salen tal cual: el asistente no los acorta ni los revisa.
9. **Pruebas fuera de producción.** Si el asistente no corre en producción, cada mensaje sale con el prefijo `[DEV]`.
10. **Datos que da el operador del asistente** (no están en este documento):
    - la URL pública del asistente (`ASISTENTE_URL`);
    - el número de WhatsApp de la sesión de OpenWA, el que los usuarios agregan y al que mandan `VINCULAR …`;
    - el `id` de la instancia en el asistente (p. ej. `patrinal`; es el mismo `iss` de los JWT de esa instancia);
    - el prefijo de vinculación de la instancia (p. ej. `PAT`);
    - la confirmación de que el canal OpenWA y los avisos están habilitados para esa instancia, y los valores de los
      dos tokens (§4).
13. **El número de WhatsApp es compartido.** Las instancias de SGAgro y fiscalST van a usar el mismo número del
    asistente. Consecuencias para SGAgro:
    - **El prefijo del código es obligatorio y único por instancia** (2 a 8 letras mayúsculas). El asistente decide a qué
      instancia llamar según el prefijo de `VINCULAR PAT-…`. Un código sin prefijo, o con el de otra instancia, no llega
      a la tuya (salvo que la instancia sea la única de la sesión).
    - Si un mismo número está vinculado a varias instancias, el usuario elige con cuál habla escribiendo
      `CAMBIAR <PREFIJO>`. Las respuestas, y también los avisos, salen con `*[Nombre del sistema]*` delante.
    - Cuando tu aviso sale, tu instancia pasa a ser la activa para ese número, así que la respuesta te llega a vos.
      Si el usuario está conversando con otro sistema (actividad en los últimos 15 min), el aviso espera.
    - El espaciado y los topes diarios se cuentan sobre todo el número, no solo tu instancia: un aviso puede quedar
      más tiempo `pendiente`.
    - El número es una **sesión** del asistente y fiscalST y las instancias de SGAgro son miembros por igual (ninguno es
      «dueño»). Deshabilitar fiscalST no corta a las instancias de SGAgro; solo deshabilitar o perder la sesión de OpenWA
      afecta a todos. Con la sesión deshabilitada tus avisos no fallan: quedan `pendiente` y el asistente los reintenta
      cada 15 min hasta que vuelve (o vencen por `caducidad_h`).
11. **Nombres de variables de entorno.** Los documentos generales del contrato (`CANAL_WHATSAPP.md`, `AVISOS.md`)
    sugieren `STMGIS_CANAL_TOKEN` y `STMGIS_AVISOS_TOKEN` porque se escribieron con STMGIS, el primer sistema que se
    integró. **No es un requisito**: el asistente nunca lee el `.env` de SGAgro. En esta guía se usan nombres
    `ASISTENTE_*` (§4.1), pero SGAgro puede usar los que quiera (p. ej. `SGAGRO_ASISTENTE_AVISOS_TOKEN`).
12. **OpenWA no es la API oficial.** Es una sesión de WhatsApp Web autoalojada. WhatsApp puede bloquear el número si
    detecta envíos masivos. Por eso existen los topes (§3.6). Si el número se bloquea, los avisos quedan `pendiente`
    y después `fallido`, pero los vínculos siguen vigentes.

---

## 1. Resumen

| Paso | Quién | Qué |
|---|---|---|
| 1 | Operador del asistente | Da de alta la instancia (p. ej. `patrinal`) con canal OpenWA, habilita `avisos` y genera los dos tokens (§4). |
| 2 | SGAgro | Implementa la vinculación: `POST /asistente/canal/codigo`, `/vincular`, `/token` (§2). |
| 3 | Usuario | Desde SGAgro pide un código y envía `VINCULAR <código>` al número de WhatsApp del asistente. |
| 4 | SGAgro | Llama a `POST {ASISTENTE_URL}/sistemas/patrinal/avisos` cuando quiere avisar (§3). |
| 5 | SGAgro | Consulta el estado con `GET {ASISTENTE_URL}/sistemas/patrinal/avisos/{id_evento}`. |

---

## 2. Vincular un número (lo implementa SGAgro)

Rutas relativas a la `base` del manifiesto de SGAgro (igual que `/asistente/token`).

| Endpoint (en SGAgro) | Lo llama | Credencial |
|---|---|---|
| `POST /asistente/canal/codigo` | el navegador del usuario | sesión normal de SGAgro |
| `POST /asistente/canal/vincular` | el asistente | `Authorization: Bearer <ASISTENTE_CANAL_TOKEN>` |
| `POST /asistente/canal/token` | el asistente, en cada mensaje entrante | `Authorization: Bearer <ASISTENTE_CANAL_TOKEN>` |
| Pantalla «Números vinculados» con botón Revocar | usuario / admin | sesión normal |

El asistente además envía `X-Asistente-Contrato: 1` y `Content-Type: application/json`, y corta a los **10 s**.

### 2.1 `POST /asistente/canal/codigo` (sesión del usuario)

Respuesta:

```json
{ "codigo": "PAT-7K2M9QXD", "expira": "2026-12-05T15:10:00Z" }
```

- `<PREFIJO>-<8 caracteres>` en base32 sin `0 O 1 I L`. El **prefijo es obligatorio** y es el de la instancia
  (`ASISTENTE_CANAL_PREFIJO`, §4.1): sin él el asistente no sabe a qué instancia mandar el código. Un solo uso, vive
  10 min, se guarda **hasheado**; pedir otro invalida el anterior.
- La pantalla muestra: «Enviá por WhatsApp al número del asistente: `VINCULAR PAT-7K2M9QXD`». El número te lo da el
  operador (es el de la sesión de OpenWA).

### 2.2 `POST /asistente/canal/vincular` (lo llama el asistente)

```json
{ "canal": "whatsapp", "wa_id": "59899123456", "codigo": "PAT-7K2M9QXD" }
```

| Respuesta | Cuándo |
|---|---|
| `200 {"ok": true, "nombre": "Ana"}` | Vinculado. Consume el código y guarda `wa_id ↔ usuario`. |
| `400` | `wa_id` que no son 8–15 dígitos. |
| `403` | Token de canal ausente o incorrecto (comparar en tiempo constante). |
| `404` | Código inexistente, vencido, usado o ajeno (**sin distinguir**). |
| `429` | Más de 5 fallos por `wa_id` en 1 h o tope global por minuto. |

- Código sin distinguir mayúsculas ni espacios en los bordes (`vincular pat-7k2m9qxd` debe servir).
- Un `wa_id` pertenece a **un solo usuario** (si ya era de otro, se reemplaza y se avisa al anterior). Un usuario puede
  tener varios números. Avisar al usuario en cada alta y revocación.

### 2.3 `POST /asistente/canal/token` (lo llama el asistente)

```json
{ "canal": "whatsapp", "wa_id": "59899123456" }
```

Respuesta `200` igual que `GET /asistente/token` (`{ "token": "<jwt>", "expira": "..." }`), con los claims de siempre
**más** `"canal": "whatsapp"`. El `sub` del JWT es el `usuario_ref` que después usarás en los avisos.

- `404` **solo** si no hay vínculo activo (sin vínculo, revocado, caducado o usuario inactivo). El asistente toma
  cualquier `404` como «no vinculado» y desactiva el vínculo de su lado: errores propios → `5xx`, nunca `404`.
- Caducidad del vínculo: 90 días desde el alta o 30 días sin uso. Actualizar `ultimo_uso` en cada emisión.

### 2.4 Tabla sugerida

`vinculos_canal`: `canal`, `wa_id` (texto, único por canal), `usuario_id`, `creado_en`, `ultimo_uso`, `revocado_en`.
`codigos_canal`: `hash`, `usuario_id`, `expira`, `usado_en`.

---

## 3. Enviar avisos (lo implementa el asistente; SGAgro es el cliente)

Base: la URL pública del asistente (`ASISTENTE_URL`), **no** la de SGAgro. `patrinal` es el `id` de la instancia en
el registro del asistente (el mismo `iss` de sus JWT). Cada instancia usa el suyo: `ASISTENTE_SISTEMA_ID` (§4.1).

Cabeceras en ambos endpoints:

```
Authorization: Bearer <ASISTENTE_AVISOS_TOKEN>
Content-Type: application/json
```

### 3.1 `POST {ASISTENTE_URL}/sistemas/patrinal/avisos`

```json
{
  "id_evento": "refact:1234:7",
  "tipo": "refacturacion_pendiente",
  "destinatario": { "usuario_ref": "7", "wa_id": "59899123456" },
  "texto": "Entró la factura F-1234 de ACME SA por $ 12.340. Respondé por acá si querés refacturarla.",
  "contexto": { "ref": "F-1234", "comprobante_id": 1234 },
  "adjunto": null
}
```

| Campo | Regla |
|---|---|
| `id_evento` | `^[A-Za-z0-9._:-]{1,128}$`. **Estable** por hecho de negocio y destinatario (p. ej. `refact:<comprobante>:<usuario>`). Es la clave de idempotencia. |
| `tipo` | Debe estar en la lista permitida del sistema. Por defecto: `refacturacion_pendiente`, `refacturacion_resultado`. Otros tipos → pedirle al operador que los agregue. |
| `destinatario.usuario_ref` | El `sub` del usuario en SGAgro (1–256 caracteres). Debe ser el dueño del vínculo de ese `wa_id`. |
| `destinatario.wa_id` | **String** de 8–15 dígitos, formato internacional sin `+`, espacios ni `@c.us` (`"59899123456"`). Nunca número. |
| `texto` | Obligatorio, 1–1000 caracteres (ampliable a 4000 por el operador). Texto plano; sale tal cual. No se trunca: si se pasa, `422`. |
| `contexto.ref` | `^[A-Za-z0-9._:-]{1,40}$`. Es lo único que queda en el historial del chat («Aviso enviado: refacturación pendiente, ref F-1234»). |
| `contexto.comprobante_id` | Opcional, opaco (el asistente lo ignora). |
| `adjunto` | `null` u omitido (los adjuntos todavía no se soportan). |

Cuerpo máximo 16 KB. **Campos desconocidos → `422`.**

### 3.2 Respuestas

`202` (nuevo) y `200` (repetido idéntico) devuelven:

```json
{ "id_evento": "refact:1234:7", "tipo": "refacturacion_pendiente", "estado": "pendiente", "intentos": 0,
  "error": null, "creado_en": "2026-12-05T15:00:00+00:00", "actualizado_en": "2026-12-05T15:00:00+00:00",
  "enviado_en": null }
```

Los errores vienen como `{"error": "<codigo>"}` (en `solicitud_invalida` también `"campos": [...]`, solo nombres).

| Código | `error` | Qué hacer |
|---|---|---|
| `202` | — | Aceptado y persistido. **No** significa entregado. |
| `200` | — | Ya existía con el mismo contenido: es el estado guardado. |
| `403` | `no_autorizado` | Token incorrecto, sistema inexistente o avisos deshabilitados (indistinguibles). Revisar config. |
| `409` | `id_evento_conflicto` | Mismo `id_evento` con contenido distinto. Error tuyo: no reintentar igual. |
| `413` | `cuerpo_demasiado_grande` | Cuerpo > 16 KB. |
| `422` | `solicitud_invalida` | Formato inválido; mirar `campos`. |
| `422` | `tipo_no_permitido` / `texto_demasiado_largo` / `adjunto_no_soportado` | Corregir el aviso. |
| `422` | `destinatario_invalido` | El número no está vinculado, el vínculo caducó/se revocó, o `usuario_ref` no es su dueño. |
| `429` | `demasiados_pendientes` | Demasiados avisos en cola para ese número. Reintentar tras `Retry-After` (300 s) con el **mismo** `id_evento`. |
| `503` | — | Asistente sin base de datos. Reintentar con el mismo `id_evento`. |

### 3.3 `GET {ASISTENTE_URL}/sistemas/patrinal/avisos/{id_evento}`

`200` con el mismo cuerpo de §3.2, o `404 {"error": "aviso_inexistente"}`.

| `estado` | Significado |
|---|---|
| `pendiente` | En cola (espaciado entre envíos, topes diarios o reintento). |
| `enviando` | Se está enviando ahora. |
| `enviado` | OpenWA aceptó el mensaje (no implica que se haya leído). |
| `fallido` | No salió y no se reintenta. `error`: `vencido`, `vinculo_no_vigente`, `avisos_deshabilitados`, `canal_no_disponible`, `no_enviado:<http>`. |
| `incierto` | Pudo haber salido (timeout, 5xx). **No se reintenta solo**: SGAgro decide si reenvía con **otro** `id_evento`. |

### 3.4 Ejemplos

```sh
curl -sS -X POST "$ASISTENTE_URL/sistemas/patrinal/avisos" \
  -H "Authorization: Bearer $ASISTENTE_AVISOS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"id_evento":"refact:1234:7","tipo":"refacturacion_pendiente",
       "destinatario":{"usuario_ref":"7","wa_id":"59899123456"},
       "texto":"Entró la factura F-1234 de ACME SA por $ 12.340.",
       "contexto":{"ref":"F-1234"},"adjunto":null}'

curl -sS "$ASISTENTE_URL/sistemas/patrinal/avisos/refact:1234:7" \
  -H "Authorization: Bearer $ASISTENTE_AVISOS_TOKEN"
```

PHP (CodeIgniter 4):

```php
$cliente = \Config\Services::curlrequest(['timeout' => 10]);
$resp = $cliente->post(rtrim(getenv('ASISTENTE_URL'), '/') . '/sistemas/' . getenv('ASISTENTE_SISTEMA_ID') . '/avisos', [
    'headers' => ['Authorization' => 'Bearer ' . getenv('ASISTENTE_AVISOS_TOKEN')],
    'json' => [
        'id_evento'    => "refact:{$comprobanteId}:{$usuarioId}",
        'tipo'         => 'refacturacion_pendiente',
        'destinatario' => ['usuario_ref' => (string) $usuarioId, 'wa_id' => (string) $waId],
        'texto'        => $texto,
        'contexto'     => ['ref' => $refComprobante],
        'adjunto'      => null,
    ],
    'http_errors' => false,
]);
$codigo = $resp->getStatusCode(); // 200/202 = aceptado; 409/422 = no reintentar igual; 429/5xx/timeout = reintentar mismo id_evento
```

### 3.5 Cómo integrarlo bien

1. Guardar el aviso en una tabla propia (*outbox*) **en la misma transacción** que el hecho de negocio, con su
   `id_evento` estable.
2. Un proceso (cron/worker) envía lo pendiente. Ante timeout, `5xx` o `429` reintenta con el **mismo** `id_evento`
   (es idempotente). `200`/`202` = hecho; `409`/`422` = error a corregir.
3. Consultar el `GET` para saber si salió. Ante `incierto`, decidir por negocio.
4. Armar `texto` con una plantilla fija; no meter instrucciones para el asistente.
5. Los `wa_id` a los que se puede escribir son los de la tabla de vínculos activos de SGAgro, con su `usuario_id`
   como `usuario_ref`.

### 3.6 Límites del lado del asistente (los ajusta el operador)

| Parámetro | Defecto |
|---|---|
| Pausa entre envíos del sistema | 8–20 s con jitter |
| Enviados por número en 24 h | 20 |
| Enviados por sistema en 24 h | 200 |
| Pendientes por número (más → `429`) | 50 |
| Caducidad de un aviso que no salió | 48 h (luego `fallido: vencido`) |
| Largo máximo de `texto` | 1000 (hasta 4000) |

OpenWA no es oficial: estos topes protegen el número de un bloqueo. Lo que no entra espera en cola.

---

## 4. Variables de entorno y configuración

### 4.1 En SGAgro (`.env`, nunca en el repo)

Los nombres son sugeridos (ver §0, punto 11); usá los que encajen en tu `.env`. Lo que importa es el **valor**.

| Variable | Valor | Para qué |
|---|---|---|
| `ASISTENTE_URL` | URL pública del asistente, sin `/` final (la da el operador) | Base de los endpoints de avisos. |
| `ASISTENTE_SISTEMA_ID` | id de la instancia: `patrinal`, `atipay`, … (lo da el operador) | `{sistema_id}` en la ruta (= `iss` de tus JWT). |
| `ASISTENTE_CANAL_PREFIJO` | prefijo de la instancia: `PAT`, `ATI`, … (lo da el operador; 2–8 letras mayúsculas) | Va delante de cada código de vinculación. Debe coincidir con el que tiene cargado el asistente. |
| `ASISTENTE_CANAL_TOKEN` | `openssl rand -hex 32` | Lo que el asistente manda a `/asistente/canal/vincular` y `/token`. SGAgro lo **valida**. |
| `ASISTENTE_CANAL_TOKEN_ANTERIOR` | opcional | Solo durante una rotación (aceptar actual y anterior). |
| `ASISTENTE_AVISOS_TOKEN` | `openssl rand -hex 32`, **distinto** del de canal | Lo que SGAgro **envía** como Bearer en los avisos. |
| `WHATSAPP_NUMERO_ASISTENTE` | número de la sesión OpenWA (lo da el operador) | Para mostrarlo en la pantalla «Vincular WhatsApp». |

Además siguen las de la integración base (clave de firma de los JWT y token de manifiesto).

**Quién genera cada token:** cualquiera de las dos partes puede generarlo con `openssl rand -hex 32`, pero el **mismo
valor** tiene que quedar en los dos lados (SGAgro y el panel del asistente). Pasarlo por un canal seguro, nunca por
el mismo chat o correo que este documento.

### 4.2 En el asistente (lo hace el operador)

En el panel, en el sistema de la instancia (p. ej. `patrinal`):

- **Canal de mensajería:** proveedor `openwa`, **sesión** = la sesión de WhatsApp compartida (se elige en la lista; los
  secretos de OpenWA son de la sesión, no de la instancia), **prefijo** = `ASISTENTE_CANAL_PREFIJO`, y el secreto
  `token_canal` = el mismo valor que `ASISTENTE_CANAL_TOKEN`.
- **Funciones → Avisos:** encendido.
- **Secretos → `token_avisos`:** el mismo valor que `ASISTENTE_AVISOS_TOKEN` (y `token_avisos_anterior` al rotar).
- Si se necesitan otros `tipo` además de `refacturacion_pendiente` / `refacturacion_resultado`, agregarlos a la lista.

Equivalente en `config/sistemas.yaml` (entrada de `importar-yaml`):

```yaml
avisos:
  habilitado: true
  token_avisos_env: SGAGRO_AVISOS_TOKEN
  tipos: [refacturacion_pendiente, refacturacion_resultado]
  # max_texto: 1000
  # tope_diario_numero: 20
  # tope_diario_sistema: 200
  # max_pendientes_numero: 50
  # caducidad_h: 48
  # pausa_min_s: 8
  # pausa_max_s: 20
```

### 4.3 Rotar un token sin corte

- **Avisos:** el operador pasa el actual a `token_avisos_anterior` y carga el nuevo como `token_avisos` → SGAgro cambia
  `ASISTENTE_AVISOS_TOKEN` → se borra el anterior.
- **Canal:** SGAgro acepta el actual y el anterior → el operador carga el nuevo en el asistente → SGAgro retira el viejo.

---

## 5. Seguridad (no negociable)

- Los tokens de canal y de avisos son **distintos** entre sí y de cualquier otra credencial. Compararlos en tiempo
  constante (`hash_equals`).
- No loguear `wa_id` completos, códigos ni tokens (solo los últimos 4 dígitos).
- `wa_id` siempre como **texto exacto**: no convertir a entero ni reformatear.
- Dar de baja a un usuario deja inactivos sus vínculos; revocar un vínculo corta tanto el chat como los avisos.

## 6. Checklist de prueba

- [ ] Sin `Authorization` o con el token de canal en lugar del de avisos → `403`.
- [ ] Número no vinculado o `usuario_ref` de otro usuario → `422 destinatario_invalido`.
- [ ] `wa_id` con `+`, espacios, 7 o 16 dígitos, o enviado como número → `422`.
- [ ] Mismo aviso dos veces → `202` y luego `200`; mismo `id_evento` con otro texto → `409`.
- [ ] `tipo` no permitido, `texto` > 1000 o `adjunto` no nulo → `422`.
- [ ] Aviso a un número vinculado → `GET` pasa a `enviado` y llega el WhatsApp.
