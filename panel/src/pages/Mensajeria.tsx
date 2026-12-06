import { Fragment, useEffect, useMemo, useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select } from '@/components/ui/select'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api, mensaje, type Yo } from '@/lib/api'

// Registro de la mensajería por WhatsApp (sin contenido): qué entró, qué salió, qué se descartó y por qué.
// El operador ve solo los indicadores; el registro fila por fila es de los administradores.

type Miembro = { id: string; nombre: string; habilitado: boolean }
// Una sesión de mensajería (OpenWA) con todos sus sistemas, o un sistema Meta como su propia «sesión».
type SesionCanal = {
  id: string
  nombre: string
  habilitado: boolean
  proveedor: 'openwa' | 'meta'
  ruta_heredada: string | null // un marcador viejo `#/mensajeria/<ruta>` lleva a esta sesión
  compartida: boolean
  miembros: Miembro[]
}
type Resumen = {
  salidas_fallidas: number
  salidas_inciertas: number
  avisos_rechazados: number
  entradas: number
  entradas_error: number
  entradas_descartadas: number
  atascadas: number
  avisos_fallidos: number
  avisos_inciertos: number
  avisos_pendientes: number
  pendiente_mas_viejo: string | null
  ultima_entrada: string | null
  ultima_salida: string | null
  silencio: boolean
  firmas_invalidas: number
}
type Evento = {
  id: number
  cuando: string
  actualizado: string | null
  sistema: string | null
  sistema_nombre: string | null
  numero: string | null
  direccion: 'entrada' | 'salida'
  tipo: string
  medio: string | null
  resultado: string
  motivo: string | null
  codigo: string | null
  mensaje_id: string | null
  respuesta_a: string | null
  aviso_id: number | null
  request_id: string | null
  reenvios: number
  detalle: Record<string, unknown> | null
}
type Espera = { estado: 'en_espera' | 'en_cola'; hasta: string | null; motivo: string | null }
type AvisoFila = {
  id: number
  sistema: string
  sistema_nombre: string | null
  id_evento: string
  tipo: string
  ref: string | null
  numero: string
  estado: string
  intentos: number
  error: string | null
  espera: Espera | null
  creado_en: string
  enviado_en: string | null
  caduca_en: string
}

const MOTIVOS: Record<string, string> = {
  sin_vinculo: 'Número sin vínculo',
  prefijo_desconocido: 'VINCULAR con prefijo desconocido',
  cupo_entrada: 'Cupo de mensajes excedido',
  cupo_vincular: 'Cupo de VINCULAR excedido',
  codigo_invalido: 'Código de vinculación inválido',
  sistema_no_disponible: 'El sistema no respondió al vincular',
  token_404: 'El sistema no reconoce el vínculo (404)',
  token_403: 'El sistema rechazó el token de canal (403)',
  token_timeout: 'El sistema no respondió a /token (timeout)',
  token_error: 'Error al pedir /token al sistema',
  token_invalido: 'El token emitido por el sistema no es válido',
  sin_token_canal: 'Falta el secreto token_canal',
  sistema_ajeno: 'Token emitido por otro sistema',
  boton_invalido: 'Botón con firma inválida',
  sin_sistema: 'Sistema no disponible',
  medio_no_soportado: 'Tipo de mensaje no soportado (se avisó)',
  mensaje_largo: 'Mensaje demasiado largo (se avisó)',
  sin_imagenes: 'El sistema no lee imágenes (se avisó)',
  medio_invalido: 'No se pudo leer el archivo (se avisó)',
  llm_no_configurado: 'LLM no configurado',
  cuota: 'Cuota de tokens agotada',
  turno_incompleto: 'El turno no terminó',
  propuesta_vencida: 'Propuesta vencida',
  no_confirmada: 'No se pudo confirmar la acción',
  accion_fallida: 'La acción falló en el sistema',
  archivo_no_disponible: 'Archivo no disponible',
  documento_sin_confirmar: 'Envío de documento sin confirmar',
  error_envio: 'Error del canal al enviar',
  error_inesperado: 'Error inesperado (ver logs)',
  desconocido: 'Sin desenlace registrado',
  otro: 'Otro',
  destinatario_invalido: 'Destinatario sin vínculo vigente',
  demasiados_pendientes: 'Demasiados avisos pendientes (429)',
  id_evento_conflicto: 'id_evento repetido con otro contenido',
  tipo_no_permitido: 'Tipo de aviso no permitido',
  texto_demasiado_largo: 'Texto demasiado largo',
  adjunto_no_soportado: 'Adjunto no soportado',
  solicitud_invalida: 'Solicitud inválida',
  cuerpo_demasiado_grande: 'Cuerpo demasiado grande',
}
const TIPOS: Record<string, string> = {
  mensaje: 'Mensaje',
  vincular: 'VINCULAR',
  cambiar: 'CAMBIAR',
  opcion: 'Opción 1/2',
  boton: 'Botón',
  acuse: 'Acuse',
  respuesta: 'Respuesta',
  fallo: '«No pude responder»',
  info: 'Mensaje informativo',
  confirmacion: 'Confirmación 1/2',
  resultado_accion: 'Resultado de la acción',
  vinculado: 'Vinculado',
  documento: 'Documento',
  aviso: 'Aviso',
}
const ESPERAS: Record<string, string> = {
  tope_numero: 'tope diario del número',
  tope_sistema: 'tope diario del sistema',
  tope_sesion: 'tope diario de la sesión',
  conversando: 'conversando con otro sistema',
  reintento: 'reintento tras un error del canal',
  sesion_deshabilitada: 'la sesión de WhatsApp está deshabilitada o sin conexión (vence con la caducidad del aviso)',
}
const ERRORES_AVISO: Record<string, string> = {
  vencido: 'Venció sin poder salir',
  vinculo_no_vigente: 'El vínculo dejó de estar vigente antes de enviar',
  avisos_deshabilitados: 'Avisos deshabilitados en el sistema',
  canal_no_disponible: 'Canal no disponible',
  lease_vencido: 'El proceso se cortó a mitad del envío',
  error_inesperado: 'Error inesperado (ver logs)',
  no_enviado: 'El canal lo rechazó',
  sin_confirmar: 'Sin confirmación del canal',
}

function errorAviso(e: string | null): string {
  if (!e) return '—'
  const [clave, codigo] = e.split(':', 2)
  return (ERRORES_AVISO[clave] ?? e) + (codigo && ERRORES_AVISO[clave] ? ` (${codigo})` : '')
}

const hora = (iso: string | null) => (iso ? new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '—')

const RESULTADOS = ['recibido', 'procesado', 'descartado', 'sin_respuesta', 'error', 'enviado', 'fallido', 'incierto', 'rechazado']
const ESTADOS_AVISO = ['pendiente', 'enviando', 'enviado', 'fallido', 'incierto']

const fecha = (iso: string | null) => (iso ? new Date(iso).toLocaleString() : '—')

function hace(iso: string | null): string {
  if (!iso) return 'nunca (14 días)'
  const min = Math.round((Date.now() - new Date(iso).getTime()) / 60_000)
  if (min < 1) return 'hace instantes'
  if (min < 60) return `hace ${min} min`
  const h = Math.round(min / 60)
  return h < 48 ? `hace ${h} h` : `hace ${Math.round(h / 24)} días`
}

function Estado({ valor }: { valor: string }) {
  const malo = ['error', 'fallido', 'incierto', 'rechazado'].includes(valor)
  const dudoso = ['descartado', 'sin_respuesta', 'recibido', 'pendiente', 'enviando'].includes(valor)
  return (
    <Badge
      variant={malo ? 'destructive' : dudoso ? 'outline' : 'secondary'}
      className={dudoso ? 'border-amber-500/60 text-amber-700 dark:text-amber-400' : undefined}
    >
      {valor.replace('_', ' ')}
    </Badge>
  )
}

function Tile({ titulo, valor, nota, alerta }: { titulo: string; valor: string; nota?: string; alerta?: boolean }) {
  return (
    <Card className={alerta ? 'border-destructive/60' : undefined}>
      <CardHeader>
        <CardDescription>{titulo}</CardDescription>
        <CardTitle className={`text-2xl tabular-nums ${alerta ? 'text-destructive' : ''}`}>{valor}</CardTitle>
        {nota && <CardDescription>{nota}</CardDescription>}
      </CardHeader>
    </Card>
  )
}

/** Entradas con sus salidas debajo (las que salieron en respuesta a ellas, si están en la página). */
function agrupar(eventos: Evento[]): { evento: Evento; hija: boolean }[] {
  const entradas = new Map(eventos.filter((e) => e.direccion === 'entrada').map((e) => [e.mensaje_id, e]))
  const hijas = new Map<string, Evento[]>()
  const filas: { evento: Evento; hija: boolean }[] = []
  for (const e of eventos) {
    if (e.direccion === 'salida' && e.respuesta_a && entradas.has(e.respuesta_a)) {
      hijas.set(e.respuesta_a, [...(hijas.get(e.respuesta_a) ?? []), e])
    }
  }
  for (const e of eventos) {
    if (e.direccion === 'salida' && e.respuesta_a && entradas.has(e.respuesta_a)) continue
    filas.push({ evento: e, hija: false })
    if (e.direccion === 'entrada' && e.mensaje_id) {
      for (const h of [...(hijas.get(e.mensaje_id) ?? [])].reverse()) filas.push({ evento: h, hija: true })
    }
  }
  return filas
}

function motivoDe(e: Evento): string {
  if (!e.motivo) return e.resultado === 'recibido' ? 'En curso o cortado a mitad' : '—'
  return (MOTIVOS[e.motivo] ?? e.motivo) + (e.codigo ? ` (${e.codigo})` : '')
}

const vacios = { numero: '', direccion: '', tipo: '', resultado: '', desde: '', hasta: '' }
type Filtro = typeof vacios

function alcanceDe(sesion: string, sistema: string): URLSearchParams {
  const q = new URLSearchParams({ limite: '50' })
  if (sistema) q.set('sistema', sistema)
  else q.set('sesion', sesion)
  return q
}

function pedirEventos(sesion: string, sistema: string, f: Filtro, desde: number | null) {
  const q = alcanceDe(sesion, sistema)
  if (desde !== null) q.set('antes_id', String(desde))
  if (f.numero.trim()) q.set('numero', f.numero.trim())
  for (const k of ['direccion', 'tipo', 'resultado'] as const) if (f[k]) q.set(k, f[k])
  if (f.desde) q.set('desde', new Date(f.desde).toISOString())
  if (f.hasta) q.set('hasta', new Date(f.hasta).toISOString())
  return api<{ eventos: Evento[]; siguiente: number | null }>('GET', `/canal/registro?${q}`)
}

function pedirAvisos(sesion: string, sistema: string, estado: string, desde: number | null) {
  const q = alcanceDe(sesion, sistema)
  if (desde !== null) q.set('antes_id', String(desde))
  if (estado) q.set('estado', estado)
  return api<{ avisos: AvisoFila[]; siguiente: number | null }>('GET', `/canal/avisos?${q}`)
}

export function Mensajeria({ yo, ruta, ir }: { yo: Yo; ruta: string[]; ir: (r: string) => void }) {
  const admin = yo.rol === 'admin'
  const [sesiones, setSesiones] = useState<SesionCanal[] | null>(null)
  const [resumen, setResumen] = useState<Resumen | null>(null)
  const [eventos, setEventos] = useState<Evento[]>([])
  const [sigEventos, setSigEventos] = useState<number | null>(null)
  const [avisos, setAvisos] = useState<AvisoFila[]>([])
  const [sigAvisos, setSigAvisos] = useState<number | null>(null)
  const [estadoAviso, setEstadoAviso] = useState('')
  const [filtro, setFiltro] = useState(vacios) // lo que se está escribiendo
  const [aplicado, setAplicado] = useState(vacios) // lo que se pidió con «Filtrar»
  const [abierto, setAbierto] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [recarga, setRecarga] = useState(0)

  // Rutas: #/mensajeria, #/mensajeria/<sesión>, #/mensajeria/<sesión>/<sistema>, #/mensajeria/sistema/<sistema>.
  const [sesionId, sistemaId] = useMemo(() => {
    if (ruta[0] === 'sistema' && ruta[1]) {
      const s = sesiones?.find((x) => x.miembros.some((m) => m.id === ruta[1]))
      return [s?.id ?? '', ruta[1]]
    }
    const heredada = sesiones?.find((x) => ruta[0] && x.ruta_heredada === ruta[0] && x.id !== ruta[0])
    return [heredada?.id ?? ruta[0] ?? sesiones?.[0]?.id ?? '', ruta[1] ?? '']
  }, [ruta, sesiones])
  const sesion = sesiones?.find((s) => s.id === sesionId)

  useEffect(() => {
    api<{ sesiones: SesionCanal[] }>('GET', '/canal/sesiones').then(
      (r) => setSesiones(r.sesiones),
      (e) => setError(mensaje(e)),
    )
  }, [])

  // Al entrar o cambiar de sesión/sistema (o con «Actualizar»): indicadores y, para admin, la primera página de
  // mensajes y avisos con los filtros vigentes. Solo vale la última respuesta.
  useEffect(() => {
    if (!sesionId) return
    let vigente = true
    Promise.all([
      api<Resumen>('GET', `/canal/resumen?${alcanceDe(sesionId, sistemaId)}`),
      admin ? pedirEventos(sesionId, sistemaId, aplicado, null) : null,
      admin ? pedirAvisos(sesionId, sistemaId, estadoAviso, null) : null,
    ]).then(
      ([r, ev, av]) => {
        if (!vigente) return
        setError(null)
        setResumen(r)
        if (ev) {
          setEventos(ev.eventos)
          setSigEventos(ev.siguiente)
        }
        if (av) {
          setAvisos(av.avisos)
          setSigAvisos(av.siguiente)
        }
      },
      (e) => vigente && setError(mensaje(e)),
    )
    return () => {
      vigente = false
    }
  }, [sesionId, sistemaId, admin, recarga, aplicado, estadoAviso])

  const masEventos = async (desde: number) => {
    const r = await pedirEventos(sesionId, sistemaId, aplicado, desde)
    setEventos((prev) => [...prev, ...r.eventos])
    setSigEventos(r.siguiente)
  }
  const masAvisos = async (desde: number) => {
    const r = await pedirAvisos(sesionId, sistemaId, estadoAviso, desde)
    setAvisos((prev) => [...prev, ...r.avisos])
    setSigAvisos(r.siguiente)
  }

  const conError = async (f: () => Promise<void>) => {
    setError(null)
    try {
      await f()
    } catch (e) {
      setError(mensaje(e))
    }
  }

  if (sesiones === null) return error ? <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert> : null
  if (sesiones.length === 0) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>Mensajería</CardTitle>
          <CardDescription>Ningún sistema tiene un canal de mensajería configurado.</CardDescription>
        </CardHeader>
      </Card>
    )
  }

  const r = resumen
  const fallidos = r ? r.salidas_fallidas + r.avisos_fallidos : 0
  const inciertos = r ? r.salidas_inciertas + r.avisos_inciertos : 0
  const filas = aplicado.direccion ? eventos.map((evento) => ({ evento, hija: false })) : agrupar(eventos)

  return (
    <div className="grid gap-6">
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      <Card>
        <CardHeader>
          <CardTitle>Mensajería</CardTitle>
          <CardDescription>
            Registro de WhatsApp de los últimos 14 días, sin contenido: qué entró, qué salió, a qué sistema se enrutó
            y por qué se descartó o falló. Los números se muestran por sus últimos 4 dígitos.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-wrap items-end gap-4">
          <div className="grid gap-2">
            <Label htmlFor="c-sesion">Sesión</Label>
            <Select id="c-sesion" className="w-auto min-w-48" value={sesionId} onChange={(e) => ir(`/mensajeria/${e.target.value}`)}>
              {sesiones.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.nombre}{s.proveedor === 'meta' ? ' · Meta' : ''}{s.compartida ? ` · ${s.miembros.length} sistemas` : ''}
                  {s.habilitado ? '' : ' · deshabilitada'}
                </option>
              ))}
            </Select>
          </div>
          {sesion && sesion.miembros.length > 1 && (
            <div className="grid gap-2">
              <Label htmlFor="c-sistema">Ver</Label>
              <Select
                id="c-sistema"
                className="w-auto min-w-48"
                value={sistemaId}
                onChange={(e) => ir(`/mensajeria/${sesionId}${e.target.value ? `/${e.target.value}` : ''}`)}
              >
                <option value="">La sesión entera</option>
                {sesion.miembros.map((m) => (
                  <option key={m.id} value={m.id}>
                    Solo {m.nombre}{m.habilitado ? '' : ' (deshabilitado)'}
                  </option>
                ))}
              </Select>
            </div>
          )}
          <Button variant="outline" onClick={() => setRecarga((n) => n + 1)}>
            Actualizar
          </Button>
        </CardContent>
      </Card>

      {r && (
        <>
          <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
            <Tile
              titulo="Envíos fallidos / inciertos (24 h)"
              valor={`${fallidos} / ${inciertos}`}
              nota={r.avisos_rechazados ? `${r.avisos_rechazados} avisos rechazados al recibirlos` : 'mensajes y avisos'}
              alerta={fallidos + inciertos > 0}
            />
            <Tile
              titulo="Entradas con error (24 h)"
              valor={String(r.entradas_error)}
              nota={`${r.entradas} recibidas · ${r.entradas_descartadas} descartadas o sin respuesta`}
              alerta={r.entradas_error > 0}
            />
            <Tile
              titulo="Avisos pendientes"
              valor={String(r.avisos_pendientes)}
              nota={r.pendiente_mas_viejo ? `el más viejo, creado ${hace(r.pendiente_mas_viejo)}` : 'cola vacía'}
            />
            <Tile
              titulo="Última entrada de la sesión"
              valor={hace(r.ultima_entrada)}
              nota={`última salida ${hace(r.ultima_salida)}`}
              alerta={r.silencio}
            />
          </div>
          {(r.silencio || r.atascadas > 0 || r.firmas_invalidas > 0) && (
            <Alert variant="destructive">
              <AlertDescription className="grid gap-1">
                {r.silencio && (
                  <span>
                    En las últimas 6 h salieron mensajes pero no entró ninguno: puede que OpenWA haya dejado de
                    entregar (sesión caída, webhook borrado). Pruebe la conexión desde la página del sistema.
                  </span>
                )}
                {r.atascadas > 0 && (
                  <span>{r.atascadas} entradas quedaron a mitad de proceso (más de 5 min en «recibido»): ver los logs.</span>
                )}
                {r.firmas_invalidas > 0 && (
                  <span>
                    {r.firmas_invalidas} webhooks rechazados por firma inválida en 24 h: revise el secreto del webhook.
                  </span>
                )}
              </AlertDescription>
            </Alert>
          )}
        </>
      )}

      {!admin ? (
        <p className="text-sm text-muted-foreground">El detalle mensaje por mensaje es solo para administradores.</p>
      ) : (
        <>
          <Card>
            <CardHeader>
              <CardTitle>Mensajes</CardTitle>
              <CardDescription>
                Cada entrada muestra su desenlace; debajo, lo que se envió en respuesta. Sin sistema = de la sesión
                (no se pudo enrutar), solo visible en la vista de la sesión entera.
              </CardDescription>
            </CardHeader>
            <CardContent className="grid gap-4">
              <form
                className="flex flex-wrap items-end gap-4"
                onSubmit={(e) => {
                  e.preventDefault()
                  setAplicado(filtro)
                }}
              >
                <div className="grid gap-2">
                  <Label htmlFor="f-numero">Número</Label>
                  <Input
                    id="f-numero"
                    className="w-36"
                    inputMode="numeric"
                    placeholder="últimos 4 o completo"
                    value={filtro.numero}
                    onChange={(e) => setFiltro({ ...filtro, numero: e.target.value.replace(/\D/g, '') })}
                  />
                </div>
                <div className="grid gap-2">
                  <Label htmlFor="f-dir">Dirección</Label>
                  <Select id="f-dir" className="w-auto" value={filtro.direccion} onChange={(e) => setFiltro({ ...filtro, direccion: e.target.value })}>
                    <option value="">Todas</option>
                    <option value="entrada">Entrantes</option>
                    <option value="salida">Salientes</option>
                  </Select>
                </div>
                <div className="grid gap-2">
                  <Label htmlFor="f-tipo">Tipo</Label>
                  <Select id="f-tipo" className="w-auto" value={filtro.tipo} onChange={(e) => setFiltro({ ...filtro, tipo: e.target.value })}>
                    <option value="">Todos</option>
                    {Object.entries(TIPOS).map(([k, v]) => (
                      <option key={k} value={k}>{v}</option>
                    ))}
                  </Select>
                </div>
                <div className="grid gap-2">
                  <Label htmlFor="f-res">Estado</Label>
                  <Select id="f-res" className="w-auto" value={filtro.resultado} onChange={(e) => setFiltro({ ...filtro, resultado: e.target.value })}>
                    <option value="">Todos</option>
                    {RESULTADOS.map((x) => (
                      <option key={x} value={x}>{x.replace('_', ' ')}</option>
                    ))}
                  </Select>
                </div>
                <div className="grid gap-2">
                  <Label htmlFor="f-desde">Desde</Label>
                  <Input id="f-desde" type="datetime-local" className="w-auto" value={filtro.desde} onChange={(e) => setFiltro({ ...filtro, desde: e.target.value })} />
                </div>
                <div className="grid gap-2">
                  <Label htmlFor="f-hasta">Hasta</Label>
                  <Input id="f-hasta" type="datetime-local" className="w-auto" value={filtro.hasta} onChange={(e) => setFiltro({ ...filtro, hasta: e.target.value })} />
                </div>
                <Button type="submit" variant="outline">Filtrar</Button>
                <Button
                  type="button"
                  variant="ghost"
                  onClick={() => {
                    setFiltro(vacios)
                    setAplicado(vacios)
                  }}
                >
                  Limpiar
                </Button>
              </form>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Cuándo</TableHead>
                    <TableHead />
                    <TableHead>Número</TableHead>
                    <TableHead>Sistema</TableHead>
                    <TableHead>Tipo</TableHead>
                    <TableHead>Estado</TableHead>
                    <TableHead>Motivo</TableHead>
                    <TableHead />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {filas.map(({ evento: e, hija }) => (
                    <Fragment key={e.id}>
                      <TableRow className={hija ? 'text-muted-foreground' : undefined}>
                        <TableCell className="whitespace-nowrap">{hija ? '' : fecha(e.cuando)}</TableCell>
                        <TableCell title={e.direccion === 'entrada' ? 'Entrante' : 'Saliente'} className={hija ? 'pl-6' : undefined}>
                          {e.direccion === 'entrada' ? '↓' : hija ? '↳' : '↑'}
                        </TableCell>
                        <TableCell className="font-mono">{hija ? '' : e.numero ?? '—'}</TableCell>
                        <TableCell>{e.sistema ? e.sistema_nombre ?? e.sistema : <span className="italic">sesión</span>}</TableCell>
                        <TableCell>
                          {TIPOS[e.tipo] ?? e.tipo}
                          {e.medio && e.medio !== 'texto' && <span className="text-muted-foreground"> · {e.medio}</span>}
                          {e.reenvios > 0 && <span className="text-muted-foreground"> · reenviado ×{e.reenvios}</span>}
                        </TableCell>
                        <TableCell><Estado valor={e.resultado} /></TableCell>
                        <TableCell className="min-w-48 whitespace-normal">{motivoDe(e)}</TableCell>
                        <TableCell className="text-right">
                          <Button size="sm" variant="ghost" onClick={() => setAbierto(abierto === e.id ? null : e.id)}>
                            {abierto === e.id ? 'Ocultar' : 'Detalle'}
                          </Button>
                        </TableCell>
                      </TableRow>
                      {abierto === e.id && (
                        <TableRow>
                          <TableCell colSpan={8}>
                            {/* texto plano: nombres de tools y códigos vienen de terceros, nunca como HTML */}
                            <pre className="text-xs whitespace-pre-wrap break-all">
                              {JSON.stringify(
                                {
                                  cuando: fecha(e.cuando),
                                  cerrado: e.actualizado ? fecha(e.actualizado) : undefined,
                                  sistema: e.sistema,
                                  request_id: e.request_id,
                                  mensaje_id: e.mensaje_id,
                                  respuesta_a: e.respuesta_a,
                                  aviso_id: e.aviso_id,
                                  detalle: e.detalle,
                                },
                                null,
                                2,
                              )}
                            </pre>
                          </TableCell>
                        </TableRow>
                      )}
                    </Fragment>
                  ))}
                  {filas.length === 0 && (
                    <TableRow>
                      <TableCell colSpan={8} className="text-muted-foreground">Sin mensajes.</TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
              {sigEventos !== null && (
                <Button variant="outline" className="justify-self-start" onClick={() => void conError(() => masEventos(sigEventos))}>
                  Cargar más
                </Button>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Avisos</CardTitle>
              <CardDescription>
                Cola e historial de los avisos que piden los sistemas (sin el texto, que se borra al enviarlos). Un
                pendiente «en cola» sale en cuanto lo permitan el espaciado y los avisos anteriores del sistema.
              </CardDescription>
            </CardHeader>
            <CardContent className="grid gap-4">
              <div className="flex flex-wrap items-end gap-4">
                <div className="grid gap-2">
                  <Label htmlFor="a-estado">Estado</Label>
                  <Select
                    id="a-estado"
                    className="w-auto"
                    value={estadoAviso}
                    onChange={(e) => setEstadoAviso(e.target.value)}
                  >
                    <option value="">Todos</option>
                    {ESTADOS_AVISO.map((x) => (
                      <option key={x} value={x}>{x}</option>
                    ))}
                  </Select>
                </div>
              </div>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Creado</TableHead>
                    <TableHead>Sistema</TableHead>
                    <TableHead>Número</TableHead>
                    <TableHead>Tipo · ref</TableHead>
                    <TableHead>Estado</TableHead>
                    <TableHead>Por qué / resultado</TableHead>
                    <TableHead>Intentos</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {avisos.map((a) => (
                    <TableRow key={a.id}>
                      <TableCell className="whitespace-nowrap">{fecha(a.creado_en)}</TableCell>
                      <TableCell>{a.sistema_nombre ?? a.sistema}</TableCell>
                      <TableCell className="font-mono">{a.numero}</TableCell>
                      <TableCell className="min-w-44 whitespace-normal">
                        {a.tipo.replaceAll('_', ' ')}
                        {a.ref && <span className="text-muted-foreground"> · {a.ref}</span>}
                        <div className="font-mono text-xs break-all text-muted-foreground">{a.id_evento}</div>
                      </TableCell>
                      <TableCell><Estado valor={a.estado} /></TableCell>
                      <TableCell className="min-w-56 whitespace-normal">
                        {a.espera?.estado === 'en_espera'
                          ? `Espera: ${a.espera.motivo ? ESPERAS[a.espera.motivo] ?? a.espera.motivo : 'sin motivo registrado'}`
                          : a.espera?.estado === 'en_cola'
                            ? 'En cola (espaciado o detrás de otro aviso)'
                            : a.estado === 'enviado'
                              ? `Enviado ${fecha(a.enviado_en)}`
                              : errorAviso(a.error)}
                        {a.espera?.estado === 'en_espera' && (
                          <div className="text-xs text-muted-foreground">reintenta a las {hora(a.espera.hasta)} · vence {fecha(a.caduca_en)}</div>
                        )}
                        {a.estado === 'pendiente' && a.error && (
                          <div className="text-xs text-muted-foreground">último error: {errorAviso(a.error)}</div>
                        )}
                      </TableCell>
                      <TableCell className="tabular-nums">{a.intentos}</TableCell>
                    </TableRow>
                  ))}
                  {avisos.length === 0 && (
                    <TableRow>
                      <TableCell colSpan={7} className="text-muted-foreground">Sin avisos.</TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
              {sigAvisos !== null && (
                <Button variant="outline" className="justify-self-start" onClick={() => void conError(() => masAvisos(sigAvisos))}>
                  Cargar más
                </Button>
              )}
            </CardContent>
          </Card>
        </>
      )}
    </div>
  )
}
