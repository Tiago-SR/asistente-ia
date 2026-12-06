import { useEffect, useState } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api, mensaje, type EstadoSesion, type SesionResumen, type Yo } from '@/lib/api'

export function EstadoBadge({ habilitada, estado }: { habilitada: boolean; estado: EstadoSesion }) {
  if (!habilitada) return <Badge variant="secondary">deshabilitada</Badge>
  if (estado === 'error') return <Badge variant="destructive">con error</Badge>
  if (estado === 'incompleta') return <Badge variant="outline">faltan secretos</Badge>
  return <Badge>activa</Badge>
}

// Sesiones de mensajería (OpenWA): un número de WhatsApp al que se unen los sistemas, cada uno con su prefijo.
export function Sesiones({ yo, ir }: { yo: Yo; ir: (ruta: string) => void }) {
  const [lista, setLista] = useState<SesionResumen[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [nueva, setNueva] = useState({ id: '', nombre: '', base_url: '', session_id: '' })
  const [creando, setCreando] = useState(false)

  useEffect(() => {
    api<{ sesiones: SesionResumen[] }>('GET', '/sesiones').then(
      (r) => setLista(r.sesiones),
      (e) => setError(mensaje(e)),
    )
  }, [])

  async function crear(ev: React.FormEvent) {
    ev.preventDefault()
    setError(null)
    try {
      await api('POST', '/sesiones', {
        id: nueva.id,
        nombre: nueva.nombre,
        config: { proveedor: 'openwa', base_url: nueva.base_url, session_id: nueva.session_id },
      })
      ir(`/sesiones/${nueva.id}`)
    } catch (e) {
      setError(mensaje(e))
    }
  }

  const campo = (k: keyof typeof nueva, etiqueta: string, placeholder?: string) => (
    <div className="grid gap-2">
      <Label htmlFor={`n-${k}`}>{etiqueta}</Label>
      <Input id={`n-${k}`} required value={nueva[k]} placeholder={placeholder}
        onChange={(e) => setNueva({ ...nueva, [k]: e.target.value })} />
    </div>
  )

  return (
    <div className="grid gap-6">
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      <Card>
        <CardHeader>
          <CardTitle>Sesiones de WhatsApp</CardTitle>
          <CardDescription>
            Cada sesión es un número de WhatsApp en OpenWA. Los sistemas se unen a una sesión desde su página (Canal de
            mensajería), cada uno con su prefijo de vinculación.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Nombre</TableHead>
                <TableHead>Estado</TableHead>
                <TableHead>Sistemas</TableHead>
                <TableHead>Webhook</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {lista?.map((s) => (
                <TableRow key={s.id} className="cursor-pointer" onClick={() => ir(`/sesiones/${s.id}`)}>
                  <TableCell>
                    <a href={`#/sesiones/${s.id}`} className="underline" onClick={(e) => e.stopPropagation()}>{s.nombre}</a>
                    <span className="ml-2 font-mono text-xs text-muted-foreground">{s.id}</span>
                  </TableCell>
                  <TableCell><EstadoBadge habilitada={s.habilitada} estado={s.estado} /></TableCell>
                  <TableCell className="whitespace-normal">
                    {s.miembros.length === 0
                      ? <span className="text-muted-foreground">ninguno</span>
                      : s.miembros.map((m) => `${m.nombre} (${m.prefijo})${m.habilitado ? '' : ' · deshabilitado'}`).join(', ')}
                  </TableCell>
                  <TableCell className="font-mono text-xs whitespace-normal">
                    {s.webhook}
                    {s.ruta_heredada && <div className="text-muted-foreground">y /canal/{s.ruta_heredada}/webhook (heredada)</div>}
                  </TableCell>
                </TableRow>
              ))}
              {lista?.length === 0 && (
                <TableRow>
                  <TableCell colSpan={4} className="text-muted-foreground">Sin sesiones.</TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </CardContent>
      </Card>

      {yo.rol === 'admin' && (
        <Card>
          <CardHeader>
            <CardTitle>Nueva sesión</CardTitle>
          </CardHeader>
          <CardContent>
            {!creando ? (
              <Button variant="outline" onClick={() => setCreando(true)}>Crear sesión</Button>
            ) : (
              <form onSubmit={crear} className="grid max-w-lg gap-4">
                {campo('id', 'Id (inmutable; no puede ser el id de un sistema)', 'Ej.: sgagro')}
                {campo('nombre', 'Nombre', 'Ej.: WhatsApp SGAgro')}
                {campo('base_url', 'URL del servidor OpenWA (un host interno debe figurar en ASISTENTE_HOSTS_INTERNOS_PERMITIDOS)', 'https://…')}
                {campo('session_id', 'ID de la sesión en OpenWA')}
                <p className="text-sm text-muted-foreground">Los secretos de OpenWA se cargan después, en la página de la sesión.</p>
                <div className="flex gap-2">
                  <Button type="submit">Crear</Button>
                  <Button type="button" variant="outline" onClick={() => setCreando(false)}>Cancelar</Button>
                </div>
              </form>
            )}
          </CardContent>
        </Card>
      )}
    </div>
  )
}
