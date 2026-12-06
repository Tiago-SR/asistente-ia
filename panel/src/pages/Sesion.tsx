import { useCallback, useEffect, useState } from 'react'
import { ArrowLeftIcon } from 'lucide-react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { api, ApiError, mensaje, type SesionVista, type Yo } from '@/lib/api'
import { EstadoBadge } from '@/pages/Sesiones'

const SECRETOS: Record<string, string> = {
  owa_api_key: 'API key de OpenWA (cabecera X-API-Key)',
  owa_webhook_secret: 'Secret del webhook (firma HMAC, 16 caracteres o más; sin él la sesión no recibe)',
}

type Form = { nombre: string; habilitada: boolean; base_url: string; session_id: string; tope: string }
// Lo que pide confirmación porque afecta a todos los sistemas de la sesión.
type Pendiente = { titulo: string; texto: string; accion: () => Promise<unknown>; exito: string }

const formDe = (v: SesionVista): Form => ({
  nombre: v.nombre,
  habilitada: v.habilitada,
  base_url: v.config.base_url ?? '',
  session_id: v.config.session_id ?? '',
  tope: v.config.tope_avisos_sesion == null ? '' : String(v.config.tope_avisos_sesion),
})

export function Sesion({ id, yo, ir }: { id: string; yo: Yo; ir: (r: string) => void }) {
  const [vista, setVista] = useState<SesionVista | null>(null)
  const [form, setForm] = useState<Form | null>(null)
  const [apiKey, setApiKey] = useState('') // obligatoria al cambiar base_url con la sesión habilitada
  const [nuevos, setNuevos] = useState<Record<string, string>>({})
  const [error, setError] = useState<string | null>(null)
  const [ok, setOk] = useState<string | null>(null)
  const [prueba, setPrueba] = useState<string | null>(null)
  const [pendiente, setPendiente] = useState<Pendiente | null>(null)
  const puede = yo.rol === 'admin'

  const aplicar = useCallback((v: SesionVista) => {
    setVista(v)
    setForm(formDe(v))
    setApiKey('')
    setNuevos({})
  }, [])
  const cargar = useCallback(
    () => api<SesionVista>('GET', `/sesiones/${id}`).then(aplicar, (e) => setError(mensaje(e))),
    [id, aplicar],
  )
  useEffect(() => {
    api<SesionVista>('GET', `/sesiones/${id}`).then(aplicar, (e) => setError(mensaje(e)))
  }, [id, aplicar])

  async function escribir(f: () => Promise<unknown>, exito: string) {
    setError(null)
    setOk(null)
    try {
      await f()
      setOk(exito)
      await cargar()
    } catch (e) {
      setError(mensaje(e))
      if (e instanceof ApiError && e.code === 'version_obsoleta') await cargar()
    }
  }

  if (!vista || !form) return error ? <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert> : <p>Cargando…</p>

  const con = vista.miembros.length > 0
  const urlCambio = form.base_url !== vista.config.base_url
  const conexionCambio = urlCambio || form.session_id !== vista.config.session_id
  const desactiva = vista.habilitada && !form.habilitada
  const hayCambios = JSON.stringify(form) !== JSON.stringify(formDe(vista)) || apiKey !== ''
  const nombres = vista.miembros.map((m) => m.nombre).join(', ')
  // si cambia la conexión o se deshabilita con sistemas unidos, lo confirma el admin (el servidor exige `confirmar`)
  const confirmar = con && (conexionCambio || desactiva)

  const guardar = (conConfirmar: boolean) => {
    const config = {
      proveedor: 'openwa',
      base_url: form.base_url,
      session_id: form.session_id,
      ...(form.tope === '' ? {} : { tope_avisos_sesion: Number(form.tope) }),
    }
    const cuerpo = {
      version: vista.version,
      nombre: form.nombre,
      habilitada: form.habilitada,
      config,
      confirmar: conConfirmar,
      secretos: apiKey ? { owa_api_key: apiKey } : {},
    }
    return escribir(() => api('PUT', `/sesiones/${id}`, cuerpo), 'Sesión guardada.')
  }
  const alGuardar = (ev: React.FormEvent) => {
    ev.preventDefault()
    if (!confirmar) return void guardar(false)
    setPendiente({
      titulo: desactiva && !conexionCambio ? 'Deshabilitar la sesión' : 'Cambiar la conexión de la sesión',
      texto:
        (desactiva
          ? `Deshabilitada, la sesión no recibe mensajes (OpenWA recibe 403) y los avisos de ${nombres} quedan en espera hasta rehabilitarla o hasta su caducidad. `
          : '') +
        (conexionCambio
          ? `La sesión pasa a otro servidor o sesión de OpenWA: si el número cambia, los usuarios de ${nombres} deberán volver a vincular. `
          : ''),
      accion: () => guardar(true),
      exito: 'Sesión guardada.',
    })
  }

  const probar = async () => {
    setPrueba(null)
    try {
      const r = await api<{ ok: boolean; nombre?: string; error?: string }>('POST', `/sesiones/${id}/probar`)
      setPrueba(r.ok ? `Conexión correcta: ${r.nombre ?? ''}` : `Falló: ${r.error}`)
    } catch (e) {
      setPrueba(mensaje(e))
    }
  }

  const borrarSecreto = (c: string) => {
    const accion = (conf: boolean) => () =>
      api('DELETE', `/sesiones/${id}/secretos/${c}?version=${vista.version}${conf ? '&confirmar=true' : ''}`)
    if (vista.habilitada && con) {
      setPendiente({
        titulo: 'Borrar un secreto de la sesión',
        texto: `Sin este secreto la sesión deja de funcionar para ${nombres} hasta cargar uno nuevo.`,
        accion: accion(true),
        exito: 'Secreto borrado.',
      })
    } else void escribir(accion(false), 'Secreto borrado.')
  }
  const quitarRuta = () =>
    setPendiente({
      titulo: 'Quitar la ruta heredada',
      texto: `OpenWA tiene que estar llamando ya a ${vista.webhook}: después de quitarla, /canal/${vista.ruta_heredada}/webhook responde 403 y los mensajes que lleguen por ahí se pierden.`,
      accion: () => api('PUT', `/sesiones/${id}`, { version: vista.version, ruta_heredada: null, confirmar: true }),
      exito: 'Ruta heredada quitada.',
    })
  const eliminar = () =>
    setPendiente({
      titulo: 'Eliminar la sesión',
      texto: 'Se borra la sesión con sus secretos. No se puede deshacer.',
      accion: async () => {
        await api('DELETE', `/sesiones/${id}?version=${vista.version}`)
        ir('/sesiones')
      },
      exito: 'Sesión eliminada.',
    })

  const campo = (k: 'nombre' | 'base_url' | 'session_id' | 'tope', etiqueta: string, tipo = 'text') => (
    <div className="grid gap-2">
      <Label htmlFor={`s-${k}`}>{etiqueta}</Label>
      <Input id={`s-${k}`} type={tipo} disabled={!puede} value={form[k]}
        onChange={(e) => setForm({ ...form, [k]: e.target.value })} />
    </div>
  )

  return (
    <div className="grid gap-6">
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="ghost" onClick={() => ir('/sesiones')}><ArrowLeftIcon className="size-4" />Sesiones</Button>
        <h2 className="text-xl font-semibold">{vista.nombre}</h2>
        <span className="font-mono text-sm text-muted-foreground">{id}</span>
        <EstadoBadge habilitada={vista.habilitada} estado={vista.estado} />
        <span className="text-xs text-muted-foreground">versión {vista.version}</span>
      </div>
      {error && <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert>}
      {ok && <Alert><AlertDescription>{ok}</AlertDescription></Alert>}
      {vista.error && <Alert variant="destructive"><AlertDescription>{vista.error}</AlertDescription></Alert>}
      {!puede && <Alert><AlertDescription>Su rol es de solo lectura.</AlertDescription></Alert>}

      <Card>
        <CardHeader>
          <CardTitle>Conexión con OpenWA</CardTitle>
          <CardDescription>
            No oficial: automatiza WhatsApp Web y puede provocar el baneo del número. Deshabilitarla corta la entrada de
            todos sus sistemas (OpenWA recibe 403) y deja los avisos en espera.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={alGuardar} className="grid gap-4">
            <div className="flex items-center gap-3">
              <Switch id="s-habilitada" disabled={!puede} checked={form.habilitada}
                onCheckedChange={(v) => setForm({ ...form, habilitada: v })} />
              <Label htmlFor="s-habilitada" className="h-[18.4px]">Habilitada</Label>
            </div>
            {campo('nombre', 'Nombre')}
            {campo('base_url', 'URL del servidor OpenWA (un host interno debe figurar en ASISTENTE_HOSTS_INTERNOS_PERMITIDOS)')}
            {campo('session_id', 'ID de la sesión en OpenWA')}
            {campo('tope', 'Avisos de toda la sesión en 24 h, con 2 o más sistemas (vacío = 200)', 'number')}
            {puede && urlCambio && (
              <Alert>
                <AlertDescription className="grid gap-2">
                  Cambiar la URL descarta la API key actual (OpenWA la recibe en cada llamada): cárguela de nuevo aquí, o
                  deshabilite la sesión para guardar sin ella.
                  <Input type="password" autoComplete="off" placeholder="Nueva API key de OpenWA" value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)} />
                </AlertDescription>
              </Alert>
            )}
            {puede && (
              <div className="flex flex-wrap items-center gap-3">
                <Button type="submit" disabled={!hayCambios}>Guardar</Button>
                <Button type="button" variant="outline" disabled={hayCambios} onClick={() => void probar()}>Probar conexión</Button>
                {prueba && <span className="text-sm">{prueba}</span>}
              </div>
            )}
          </form>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Webhook y secretos</CardTitle>
          <CardDescription>
            Registre en OpenWA un webhook a <span className="font-mono">{vista.webhook}</span> (bajo el dominio del
            asistente) con el evento message.received y el mismo secret que cargue aquí. Active RESOLVE_LID_TO_PHONE=true
            en OpenWA.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-4">
          {vista.ruta_heredada && (
            <Alert>
              <AlertDescription className="grid gap-2">
                <span>
                  Ruta heredada: <span className="font-mono">/canal/{vista.ruta_heredada}/webhook</span> también llega a
                  esta sesión, para que OpenWA siga funcionando sin reconfigurarlo. Cuando OpenWA llame ya a{' '}
                  <span className="font-mono">{vista.webhook}</span>, puede quitarla.
                </span>
                {puede && <Button type="button" variant="outline" className="w-fit" onClick={quitarRuta}>Quitar la ruta heredada</Button>}
              </AlertDescription>
            </Alert>
          )}
          <p className="text-sm text-muted-foreground">
            Se guardan cifrados: se pueden escribir y reemplazar, nunca leer. Para rotar el secret del webhook, cárguelo
            aquí y en OpenWA casi a la vez: entre un cambio y el otro los mensajes reciben 403 (OpenWA puede reintentarlos).
          </p>
          {Object.entries(SECRETOS).map(([c, etiqueta]) => {
            const s = vista.secretos[c]
            return (
              <div key={c} className="grid gap-2 border-b pb-4 last:border-0">
                <Label>{etiqueta}</Label>
                <div className="text-sm">
                  {s?.configurado ? <>configurado · huella <span className="font-mono">{s.huella}</span> · {s.actualizado_en && new Date(s.actualizado_en).toLocaleString()}</> : <span className="text-muted-foreground">sin configurar</span>}
                </div>
                {puede && (
                  <div className="flex gap-2">
                    <Input type="password" autoComplete="off" placeholder="Nuevo valor" value={nuevos[c] ?? ''}
                      onChange={(e) => setNuevos({ ...nuevos, [c]: e.target.value })} />
                    <Button type="button" variant="outline" disabled={!nuevos[c]}
                      onClick={() => escribir(() => api('PUT', `/sesiones/${id}/secretos/${c}`, { version: vista.version, valor: nuevos[c] }), 'Secreto guardado.')}>
                      Guardar
                    </Button>
                    {s?.configurado && <Button type="button" variant="destructive" onClick={() => borrarSecreto(c)}>Borrar</Button>}
                  </div>
                )}
              </div>
            )
          })}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Sistemas de la sesión</CardTitle>
          <CardDescription>
            Un sistema se une o deja la sesión desde su página (Canal de mensajería). Cada uno vincula con{' '}
            <span className="font-mono">VINCULAR &lt;PREFIJO&gt;-…</span>; con un solo sistema, el prefijo no hace falta.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-2">
          {vista.miembros.length === 0 ? (
            <p className="text-sm text-muted-foreground">Ningún sistema usa esta sesión.</p>
          ) : (
            <ul className="grid gap-1 text-sm">
              {vista.miembros.map((m) => (
                <li key={m.id}>
                  <a href={`#/sistemas/${m.id}`} className="underline">{m.nombre}</a>{' '}
                  <span className="font-mono text-muted-foreground">{m.id} · {m.prefijo}</span>
                  {!m.habilitado && <span className="text-muted-foreground"> · deshabilitado</span>}
                </li>
              ))}
            </ul>
          )}
          {puede && !con && (
            <Button type="button" variant="destructive" className="mt-2 w-fit" onClick={eliminar}>Eliminar la sesión</Button>
          )}
        </CardContent>
      </Card>

      <Dialog open={pendiente !== null} onOpenChange={(o) => { if (!o) setPendiente(null) }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{pendiente?.titulo}</DialogTitle>
            <DialogDescription>{pendiente?.texto}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setPendiente(null)}>Cancelar</Button>
            <Button type="button" variant="destructive"
              onClick={() => {
                const p = pendiente!
                setPendiente(null)
                void escribir(p.accion, p.exito)
              }}>Confirmar</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
