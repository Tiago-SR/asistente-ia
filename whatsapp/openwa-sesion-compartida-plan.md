> **SUPERADO el 2026-12-06 por [`openwa-sesion-entidad-plan.md`](openwa-sesion-entidad-plan.md).** La sesión pasó a ser una
> entidad propia (`canal_sesion`), sin dueño ni invitados (`sesion_de` ya no existe). Se conserva solo como historia de las decisiones.

# Sesión de OpenWA compartida entre sistemas (implementado)

Estado: **implementado el 2026-12-05** (migración `0017`, `tests/test_sesion_compartida.py`) y probado de punta a punta
en dev con WhatsApp real: fiscalst como dueño y una instancia de prueba (`patrinal-prueba`, prefijo `SGAPAT`, el mock
con `MOCK_PREFIJO`) como invitada. Ver «Decisiones tomadas» al final, que ajusta el diseño. Pendiente para prod: los
pasos de «Orden de despliegue» y el semáforo de salida por sesión antes de sumar la tercera instancia. Reemplaza, para OpenWA, la propuesta de
`numero-compartido.md` (pensada para Meta, con un webhook global).

## Objetivo

- Que Patrinal (`patrinal`) use el **mismo número y la misma sesión de OpenWA** que fiscalST: vincular usuarios
  (`VINCULAR PAT-…`), chatear y enviar avisos (`contrato/AVISOS.md`).
- **fiscalST sigue igual**: el webhook registrado en OpenWA, sus vínculos, los códigos `FST-`, las confirmaciones
  `1`/`2`, los avisos y el Excel.
- Un sistema puede seguir teniendo su propia sesión (el modo actual).

### Contexto: no es un invitado, son hasta 12

En el registro hay 15 sistemas (2026-12-05): `fiscalst` y 14 instancias de SGAgro, que son el mismo código con una
`base_url` por cliente (`https://<cliente>.sgagro.uy/public`), 11 de ellas activas. **Patrinal es el primer intento**;
si funciona, se suman las demás instancias activas como invitados de la misma sesión. Lo que eso exige al diseño:

- **Un prefijo por instancia, no uno por producto.** Como SGAgro es un solo código, el prefijo del código de
  vinculación tiene que salir del entorno de cada instancia (p. ej. `ASISTENTE_CANAL_PREFIJO=PAT`), no estar fijo en
  el código. El operador asigna el prefijo y debe coincidir con `canal_mensajeria.prefijo` en el asistente.
  Propuesta: las 3–5 primeras letras del id (`PAT`, `ATI`, `BRA`, `CUL`, `GRI`, `IGD`, `IZI`, `MAR`, `PRO`, `UMP`,
  `UNI`).
- **El patrón del prefijo `^[A-Z]{2,5}$` alcanza.** La validación de unicidad entre los miembros de la sesión es la
  que evita choques.
- **`CAMBIAR` sin argumento puede listar varios sistemas** (un productor o un contador en 3 o 4 clientes). Se lista con
  el nombre del sistema y su comando, uno por línea, y se recorta a `MAX_RESPUESTA`.
- **Los topes de sesión dejan de ser opcionales.** Con 12 sistemas sobre un número, el espaciado sobre todos los
  miembros y `tope_diario_avisos_sesion` son obligatorios desde el primer invitado. Fijar
  `tope_diario_avisos_sesion` de forma conservadora (p. ej. 200) aunque sumados los topes por sistema den más.
- **El riesgo de baneo crece con cada instancia.** El semáforo de salida de chat por sesión (antibaneo S1, en «Se
  pospone») tiene que estar hecho **antes de sumar la tercera instancia**, no después.
- **Configurar 12 invitados a mano es justamente el problema de los grupos de sistemas** (`PENDIENTES.md`, «Grupos de
  sistemas»). Para Patrinal se hace a mano; para el resto conviene tener antes la acción masiva o el grupo.

## Decisión: modelo «dueño + invitado»

- **fiscalST es el dueño de la sesión.** Conserva su config (`base_url`, `session_id`), sus secretos `owa_*` y su
  webhook `/canal/fiscalst/webhook`. En OpenWA no se toca nada.
- **Patrinal es invitado.** Su config es `canal_mensajeria: {proveedor: openwa, sesion_de: fiscalst, prefijo: PAT}`,
  más sus `acciones` y `lecturas_bloqueadas`, sin `base_url`, `session_id` ni secretos de OpenWA. Solo tiene su
  `token_canal` (y `token_avisos`).
- **El webhook del dueño es la entrada única de la sesión.** Deduplica igual que hoy y, si hay invitados, decide a
  qué sistema va cada mensaje.

Por qué así:

- **fiscalST queda igual por construcción.** La clave de la sesión es su propio id, así que no cambian la
  deduplicación (`registrar_entrada`), los cupos (`_cupo`), el candado, `conv_id_de` ni las confirmaciones
  pendientes. Sin invitados, el enrutador pasa directo a `procesar` como hoy.
- **Un solo punto a cambiar.** `canal_de` (`api/canal.py`) ya construye el canal para el webhook, el worker de
  avisos y «Probar conexión»: si para un invitado usa la config y los secretos del dueño, el resto funciona.
- **Descartado por ahora:**
  - una entidad global «sesión OpenWA» (tabla, CRUD y secretos propios): pasar a ese modelo más adelante es mecánico;
  - una ruta global `/canal/whatsapp/webhook`: obligaría a reconfigurar OpenWA y a mantener dos entradas;
  - duplicar la config de la sesión en cada sistema: secretos repetidos y rotación desincronizada;
  - un menú numerado para cambiar de sistema: choca con el `1`/`2` de las confirmaciones.

## Cómo funciona para el usuario

| Situación | Qué pasa |
|---|---|
| `VINCULAR FST-XXXX` | Solo se llama a `/asistente/canal/vincular` de fiscalST (igual que hoy). |
| `VINCULAR PAT-XXXX` | Solo se llama al de Patrinal. **Nunca** se manda el código a los dos sistemas. |
| `VINCULAR` sin prefijo o con un prefijo desconocido | Silencio, sin llamadas a ningún sistema (si fiscalST emite códigos sin prefijo, ver la pregunta 1). |
| Mensaje de un número vinculado a un solo sistema | Va a ese sistema y sale sin prefijo. Un usuario de fiscalST no ve diferencias. |
| Número vinculado a los dos sistemas | Va al **sistema activo**: el último elegido (`elegido_en`); si empatan, el de `ultimo_uso` más reciente. Cada respuesta lleva `*[Nombre]*` delante. |
| `CAMBIAR` (con 2 o más vínculos) | Lista los sistemas del número con su comando: `CAMBIAR FST`, `CAMBIAR PAT`. |
| `CAMBIAR PAT` | Patrinal pasa a ser el sistema activo y se confirma. Con 0 o 1 vínculo, o un prefijo ajeno: el mensaje sigue su curso normal y no se revela nada. |
| Aviso de Patrinal enviado | Patrinal pasa a ser el sistema activo para ese número, así que la respuesta del usuario le llega a Patrinal. |
| Aviso de Patrinal mientras el usuario habla con fiscalST (uso en los últimos 15 min) | El aviso **se difiere**, para que un `1` pensado para fiscalST no termine en Patrinal. |

## Cambios

### 1. Config (`core/canales/config.py`, `sistemas/registro.py`)

- Agregar a la config de OpenWA:
  - `sesion_de: str | None`;
  - `prefijo: str | None`, con el patrón `^[A-Z]{2,5}$`.
- Validador: o `base_url` + `session_id`, o `sesion_de`, nunca los dos.
- Se mantiene `proveedor: openwa`, así siguen valiendo `_avisos_con_openwa` y el chequeo de `avisos_flujo`.
- `secretos_canal()`: a un invitado no se le exigen `owa_*`.
- `admin.py`:
  - en `:365` se lee `canal.get("base_url")`: debe aceptar un invitado sin ese campo;
  - en `:839`, «Probar conexión» de un invitado prueba la sesión del dueño.
- Validación cruzada, en una segunda pasada de `RegistroSistemas.aplicar`:
  - el dueño existe (habilitado o no) y tiene sesión propia (no hay cadenas de invitados);
  - los prefijos son únicos entre los miembros de la sesión, sin distinguir mayúsculas;
  - el dueño tiene `prefijo` si tiene invitados.
- **Ante un error se deshabilita solo al invitado, nunca al dueño.** No copiar la regla de «id duplicado», que
  deshabilita a ambos. Validarlo también al guardar desde el panel.

### 2. Canal (`api/canal.py`)

- `canal_de(svc, patrinal)`: `canales.para(dueño.canal_mensajeria, secretos del dueño, http)`. Devuelve `None` solo
  si el dueño no está en el registro; estar deshabilitado no alcanza (ver «Decisiones tomadas»).
- `/canal/<invitado>/webhook` devuelve 403: hay una sola entrada por sesión.
- **Bug a corregir:** `_clave(svc, "patrinal")` (`canal_flujo.py:192`) devolvería `None`, porque Patrinal no tiene
  `owa_webhook_secret`. Entonces `escribe=False` (`:410`) y Patrinal nunca podría proponer acciones. Hay que resolver
  la clave a través del dueño.

### 3. Enrutador (nuevo, en `api/canal.py` antes de `procesar`)

1. La deduplicación de la entrada queda con la clave del dueño, como hoy. Se llama a **un solo** `procesar` por
   mensaje.
2. Los cupos `entrada` y `vincular` se cuentan por sesión, con la clave del dueño (lo mismo que se cuenta hoy).
   `procesar` no debe volver a descontar la entrada cuando el destino es el dueño (pasarle un flag), o a fiscalST
   le bajaría el límite a la mitad. Así, alternar `FST-` y `PAT-` no multiplica los intentos de fuerza bruta.
3. Todo el enrutado corre **dentro de `candado(clave_sesion, contacto)`**, para que `CAMBIAR PAT` seguido de `hola`
   no se resuelvan en paralelo.
4. `VINCULAR <PREFIJO>-…`: el prefijo es lo que va antes del primer `-`, sin distinguir mayúsculas. Se llama a
   `_vincular` de ese sistema; si vincula, `elegido_en = now()`.
5. Otros mensajes: se buscan los vínculos activos del número entre los miembros de la sesión. Con 0, silencio; con 1,
   ese sistema; con 2 o más, el activo. `CAMBIAR` como en la tabla de arriba.
6. Con 2 o más vínculos activos, lo que sale lleva `*[Nombre]*\n` delante. Se agrega con un envoltorio del canal,
   sin tocar `_turno`, y se recorta a `MAX_RESPUESTA` después de agregarlo.

### 4. Candado (`canal_flujo.candado`)

- Se usa `candado(clave_sesion, contacto)` también en `avisos_flujo._enviar`. Para un sistema con sesión propia la
  clave es su id: no cambia nada.
- Sigue en memoria de un solo proceso (ver la pregunta 3).

### 5. Avisos (`api/avisos_flujo.py`, `store/avisos.py`)

- Aviso enviado con éxito: `elegido_en = now()` para ese sistema y ese número, **sin tocar `ultimo_uso`**. Un aviso
  no alarga la vigencia del vínculo (`AVI-16`).
- Diferir el aviso de B si el sistema activo del número es otro y tuvo uso en los últimos 15 min (`PAUSA_ACUSE`).
- Topes en una sesión compartida:
  - **espaciado:** `ultimo_envio` sobre todos los miembros (`sistema_id IN miembros`); si no, la sesión envía al doble
    de ritmo;
  - **tope por número en 24 h:** se suma entre los miembros;
  - **tope total de la sesión:** campo opcional nuevo en la config del dueño, `tope_diario_avisos_sesion`;
  - los topes por sistema siguen como están.
- Estos topes **solo difieren** el aviso. `max_pendientes_numero` (el 429) y el 422 de `vigente` siguen **por
  sistema**: hacerlos por sesión le filtraría a Patrinal información de la cola o de los vínculos de fiscalST.

### 6. Migración `0017` (solo aditiva)

- `canal_vinculos.elegido_en timestamptz NULL`, sin default: no reescribe la tabla.
- Índice `ix_canal_vinculos_contacto (contacto)`, porque la PK `(sistema_id, contacto)` no sirve para buscar por
  número.
- `canal_mensajes` y `avisos` no cambian. Las entradas de usuarios de Patrinal quedan registradas bajo el dueño (solo
  metadatos; la entrada es «de la sesión»). Las salidas se registran con el sistema real.

### 7. Panel (`panel/src/pages/Sistema.tsx`)

- En el canal OpenWA: «Sesión propia» o «Usar la sesión de [selector de dueños]», más el campo `prefijo`.
- A un invitado no se le piden los secretos `owa_*`, solo `token_canal`.
- En el dueño: lista de invitados (solo lectura), `tope_diario_avisos_sesion` y el aviso «La sesión la usan también:
  …. Deshabilitar este sistema no los corta; perder la sesión, sí».
- En un invitado, «Probar conexión» aclara que prueba la sesión del dueño.

### 8. Contratos

- `contrato/CANAL_WHATSAPP.md` §3.1:
  - el prefijo pasa a ser **obligatorio**: lo asigna el operador, tiene de 2 a 5 letras y es único entre sistemas;
  - borrar el «antes se usaba para enrutar»;
  - el asistente solo envía el código al sistema de ese prefijo;
  - un número puede estar vinculado a varios sistemas: el usuario ve `[Nombre]` y usa `CAMBIAR`;
  - un 404 de `/token` afecta solo al vínculo con ese sistema.
- `contrato/AVISOS.md` y `contrato/SGAGRO_AVISOS_WHATSAPP.md`:
  - el texto puede salir con `[Nombre]` delante;
  - el espaciado y los topes pueden ser de la sesión (un aviso puede quedar más tiempo `pendiente`);
  - un aviso se difiere si el usuario está conversando con otro sistema;
  - la respuesta del usuario va al sistema que mandó el aviso;
  - el 429 sigue siendo por sistema.

## Orden de despliegue (sin corte para fiscalST)

1. Migración `0017`. El código viejo la ignora.
2. Desplegar el código nuevo. Sin invitados, fiscalST pasa directo al flujo actual. Comprobar en prod: un mensaje,
   una confirmación `1`/`2` y un aviso.
3. Poner `prefijo: FST` en fiscalST, después de confirmar que emite `FST-`.
4. Dar de alta `patrinal` con `sesion_de` y `token_canal`, con los avisos **apagados**. Probar con un usuario interno:
   `VINCULAR PAT-…`, chat, `CAMBIAR` y `1`/`2`.
5. Encender los avisos de `patrinal` y cargar su `token_avisos`.

- **No repartir códigos `PAT-` hasta que todas las réplicas corran el código nuevo.** El código viejo mandaría ese
  `VINCULAR` al `/vincular` de fiscalST y le revelaría un número de Patrinal. El código viejo rechaza `sesion_de`
  (`extra="forbid"`) y deshabilita a Patrinal, pero no conviene depender de eso.
- **Rollback:** deshabilitar `patrinal`. fiscalST no se entera: no cambian `conv_id` ni las claves de deduplicación,
  cupo y candado.

## Casos de prueba

1. **No-regresión de fiscalST sin invitados:** las mismas claves de deduplicación, cupo y candado, y las mismas
   llamadas HTTP que hoy (mock que las registra).
2. `VINCULAR PAT-…` llama solo a Patrinal y `FST-` solo a fiscalST. Sin prefijo o con uno desconocido: ninguna llamada
   HTTP.
3. Intentos alternando `FST-` y `PAT-` comparten el cupo `vincular` del número.
4. Un webhook reenviado (mismo id) después de un `CAMBIAR` se procesa una sola vez.
5. Número con dos vínculos: cada respuesta lleva `[Nombre]` y `CAMBIAR PAT` cambia de sistema. `CAMBIAR XYZ`, o
   `CAMBIAR` con un solo vínculo, no revela nada.
6. Número solo de fiscalST: sale sin prefijo, y `CAMBIAR` va al modelo como cualquier texto.
7. `1`/`2` se resuelve en el sistema activo. Un aviso de B con A activo y usado hace menos de 15 min queda diferido.
8. Aviso de Patrinal enviado: la respuesta siguiente va a Patrinal, `elegido_en` cambia y `ultimo_uso` no.
9. El espaciado se respeta entre avisos de los dos sistemas y el tope por número se suma. El 429 y el 422 a Patrinal no
   dependen de datos de fiscalST.
10. Un invitado con dueño inexistente o con prefijo duplicado queda deshabilitado; fiscalST sigue habilitado.
11. `/canal/patrinal/webhook` devuelve 403. Con la clave resuelta por el dueño, Patrinal puede proponer acciones.
12. `CAMBIAR PAT` y un mensaje en paralelo no corren dos turnos a la vez, y un aviso y un turno del mismo número no
    se intercalan.

## Riesgos aceptados

- **Baneo:** dos sistemas duplican el tráfico de chat en un solo número. Todavía no hay semáforo de salida por
  sesión (hueco 1 de `openwa-antibaneo.md`). Es el riesgo de fondo más grande y el siguiente paso recomendado.
- **Un solo punto de falla:** si se cae la sesión de OpenWA, los dos sistemas se quedan sin canal (aceptado).
  Deshabilitar fiscalST no afecta a Patrinal (ver «El dueño deshabilitado sigue prestando la sesión»).
- **Mismo nombre y foto de WhatsApp** para los dos sistemas.

## Se pospone

- Enrutar acks y estados (OpenWA no los procesa hoy: `parsear` devuelve `[]`).
- El semáforo de salida por sesión.
- Candados entre réplicas (hoy hay un solo contenedor).
- Reprocesar el mensaje original después de un `CAMBIAR`.
- El número compartido con Meta.
- La entidad «sesión OpenWA» independiente de un sistema. No hace falta para la decisión 2. Se justificaría si
  algún día hay que **eliminar** a fiscalST sin cortar a Patrinal: hoy eso obliga a mover antes la sesión a otro dueño.

## Decisiones tomadas (2026-12-05)

1. **fiscalST siempre emite `FST-`** y su id es `fiscalst` (visto en el panel). Un `VINCULAR` sin prefijo o con un
   prefijo desconocido queda en silencio. **El primer invitado es `patrinal`**, con el prefijo `PAT`.
2. **Deshabilitar fiscalST no debe dejar a Patrinal sin WhatsApp.** Si se cae la sesión de OpenWA, se aceptan los dos
   sin servicio. Esto cambia el diseño (ver la sección siguiente).
3. **Hay una sola réplica** (un contenedor). El candado en memoria alcanza. Si algún día se escala, hay que pasar a
   `pg_advisory_xact_lock`.

### El dueño deshabilitado sigue prestando la sesión

Para cumplir la decisión 2 no hace falta la entidad global «sesión OpenWA». El registro ya conserva los sistemas
deshabilitados con su config y sus secretos (`RegistroSistemas.obtener`, `secreto`), y `canal_de` ya acepta
`habilitado=False`. Distinguimos entonces dos cosas:

- **El sistema fiscalST habilitado o no** decide si fiscalST atiende a **sus** usuarios.
- **La sesión** sigue funcionando mientras fiscalST esté en el registro, aunque esté deshabilitado.

Cambios respecto de lo anterior:

- **Webhook del dueño** (`api/canal.py`, `recibir` y `verificar`): si el dueño tiene invitados, se obtiene el canal
  con `canal_de(..., habilitado=False)`. La firma se sigue validando con el `owa_webhook_secret` del dueño. Sin
  invitados, todo queda como hoy: deshabilitado da 403.
- **Enrutador:** solo entrega a miembros **habilitados**. Con fiscalST deshabilitado:
  - `VINCULAR FST-…` queda en silencio y no se llama a fiscalST;
  - un número vinculado solo a fiscalST queda en silencio;
  - un número vinculado a los dos va a Patrinal, aunque el último elegido fuera fiscalST, y sale sin `[Nombre]`
    porque solo queda un sistema habilitado;
  - la deduplicación y los cupos siguen con la clave de fiscalST: son de la sesión, no del sistema.
- **`canal_de` de un invitado:** exige que el dueño **exista** en el registro, no que esté habilitado.
- **Validación cruzada:** el dueño existe y tiene sesión propia; puede estar deshabilitado.
- **Avisos del dueño deshabilitado:** se comportan como hoy (`canal_de` con `habilitado=True` da `None`, así que
  quedan `fallido: canal_no_disponible`). Los de Patrinal siguen saliendo.
- **Panel y API de admin:** mientras tenga invitados, no se puede eliminar al dueño, quitarle el canal, pasarlo a otra
  sesión ni cambiarle `base_url` o `session_id` sin confirmar. El error dice «la sesión la usan: …».
- **Riesgo que queda:** si la config del dueño se vuelve inválida, el registro lo descarta y los invitados pierden el
  canal. La validación al guardar desde el panel lo evita. Cubrirlo con un test: fiscalST deshabilitado →
  Patrinal sigue recibiendo y enviando.

Casos de prueba que se agregan:

13. fiscalST deshabilitado con Patrinal de invitado: el webhook acepta, un número de Patrinal recibe respuesta, `FST-…` y
    los números solo de fiscalST quedan en silencio, y los avisos de Patrinal salen.
14. fiscalST deshabilitado sin invitados: el webhook da 403, como hoy.
15. Eliminar a fiscalST con invitados, o quitarle el canal, se rechaza.

## Cómo ver el id de un sistema

- **Panel:** Sistemas. La primera columna (en monoespaciado) es el `id`; también aparece en la URL `#/sistemas/<id>`.
- **OpenWA:** el webhook que tiene registrado la sesión es `/canal/<id>/webhook`.
- **Base de datos** (en el servidor):

  ```sh
  docker compose -f docker-compose.yml -f docker-compose.prod.yml exec postgres \
    psql -U asistente -d asistente -c "select id, nombre, habilitado from sistema order by id;"
  ```

- También es el `iss` de los JWT que emite fiscalST.
