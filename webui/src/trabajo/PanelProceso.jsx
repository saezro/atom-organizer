import { useCallback, useEffect, useRef, useState } from 'react'
import { api, onProgress, onResultado, onCloud } from '../bridge'
import ColaOrganizar from './ColaOrganizar'
import { TablaPorPB } from './SaludSubida'
import { textoEta, textoBytes } from './PanelResultado'

// Pestaña «Proceso»: qué está corriendo ahora (organizar / subir resultado / subir sin organizar),
// la cola de subida persistente (`cola_subidas`) y la cola de organizar. La verdad la tiene el
// backend (`Api.proceso_actual`): aquí solo se pide al montar y se refresca (como mucho 1 vez por
// segundo) cuando llegan eventos `atom:progress|resultado|cloud`. Así un evento perdido o abrir la
// pestaña tarde no deja datos viejos.

export const REFRESCO_MS = 1000

const PROCESOS = [
  ['organizar', 'Organizando'],
  ['resultado', 'Subiendo el resultado'],
  ['crudos', 'Subiendo sin organizar'],
]
const ETIQ_ESTADO = {
  en_curso: 'En curso', terminado: 'Terminado', incompleta: 'Incompleto', error: 'Error',
  cancelado: 'Cancelado', interrumpido: 'Interrumpido',
}
const TIPO_COLA = { crudo: 'Sin organizar', resultado: 'Resultado' }
// Eventos que cambian algo visible; el resto (log, progress, session...) no refresca.
const KINDS = new Set(['plan', 'phase', 'stats', 'done', 'error', 'start', 'estado', 'cola'])

const fmtMadrid = new Intl.DateTimeFormat('es-ES', {
  timeZone: 'Europe/Madrid', day: '2-digit', month: '2-digit', year: 'numeric',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
})
// Epoch en segundos (el backend) -> «10/12/2026, 14:03:05» en hora de Madrid.
export function fechaMadrid(epoch) {
  const n = Number(epoch)
  return Number.isFinite(n) && n > 0 ? fmtMadrid.format(new Date(n * 1000)) : ''
}

const nombre = (ruta) => String(ruta || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop() || String(ruta || '')
const miles = (n) => Number(n || 0).toLocaleString('es-ES')

function velocidad(p) {
  const partes = []
  if (p.mbps != null && Number.isFinite(p.mbps) && p.mbps > 0) partes.push(`${(p.mbps / 8).toLocaleString('es-ES', { maximumFractionDigits: 1 })} MB/s`)
  const eta = textoEta(p.eta)
  if (eta) partes.push(`ETA ~${eta}`)
  return partes.join(' · ')
}

function ProcesoActual({ clave, titulo, p }) {
  const pct = p.total > 0 ? Math.min(100, (p.hechos / p.total) * 100) : 0
  const vel = velocidad(p)
  return (
    <div className="proceso-card" data-testid={`proceso-${clave}`} data-estado={p.estado}>
      <div className="proceso-cab">
        <strong>{titulo}</strong>
        <span className="proceso-estado">{ETIQ_ESTADO[p.estado] || p.estado}</span>
        {p.fase && <span className="field-hint">Fase: {p.fase}</span>}
      </div>
      {(p.total > 0 || p.estado === 'en_curso') && (
        <>
          <span className="proceso-barra" role="progressbar" aria-label={`Progreso: ${titulo}`}
            aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.floor(p.estado === 'terminado' ? 100 : Math.min(pct, 99))}>
            <i style={{ width: `${pct}%` }} />
          </span>
          <div className="proceso-datos">
            <span>{miles(p.hechos)} / {miles(p.total)}</span>
            {p.bytes_total > 0 && <span>{textoBytes(p.bytes_done || 0)} / {textoBytes(p.bytes_total)}</span>}
            {vel && <span>{vel}</span>}
            {p.fallidas > 0 && <span className="sub-aviso">{miles(p.fallidas)} fallidas</span>}
          </div>
        </>
      )}
      {p.fichero_actual && <span className="field-hint" title={p.fichero_actual}>Fichero actual: {nombre(p.fichero_actual)}</span>}
      {p.estado === 'incompleta' && (
        <span className="field-hint hint-warn" role="alert">Incompleto{p.motivo ? `: ${p.motivo}` : ''}</span>
      )}
      {p.mensaje && <span className={`field-hint ${p.estado === 'en_curso' || p.estado === 'terminado' ? '' : 'hint-warn'}`}>{p.mensaje}</span>}
      {Array.isArray(p.por_pb) && p.por_pb.length > 0 && <TablaPorPB porPb={p.por_pb} />}
    </div>
  )
}

const ETIQ_HIST = { ok: 'Completa', incompleta: 'Incompleta', error: 'Error', cancelada: 'Cancelada' }

// Run terminado del historial: una línea desplegable con su tabla por PB (estado verificado).
function RunHistorial({ r, i }) {
  const malos = (r.por_pb || []).filter((g) => g.estado !== 'ok')
  return (
    <details data-testid={`historial-${i}`} data-estado={r.estado}>
      <summary>
        <strong>{ETIQ_HIST[r.estado] || r.estado}</strong>
        <span>{r.fecha ? r.fecha.replace('T', ' ').slice(0, 19) : ''}</span>
        <span>{r.tipo}</span>
        <span title={r.prefijo || r.destino}>{r.prefijo || nombre(r.destino)}</span>
        {malos.length > 0 && <span className="sub-pb-fallo">{malos.length} PB sin subir: {malos.map((g) => g.pb).join(', ')}</span>}
      </summary>
      {r.motivo && <span className="field-hint hint-warn">{r.motivo}</span>}
      {Array.isArray(r.por_pb) && r.por_pb.length > 0
        ? <TablaPorPB porPb={r.por_pb} />
        : <span className="field-hint">Sin detalle por PB.</span>}
    </details>
  )
}

export default function PanelProceso() {
  const [datos, setDatos] = useState(null)
  const [falloCarga, setFalloCarga] = useState('')
  const [falloAccion, setFalloAccion] = useState('')
  const ultimo = useRef(0)
  const temporizador = useRef(null)
  const vivo = useRef(true)

  const cargar = useCallback(async () => {
    ultimo.current = Date.now()
    try {
      if (typeof api.procesoActual !== 'function') throw new Error('método procesoActual no disponible')
      const r = await api.procesoActual()
      if (!vivo.current) return
      if (!r || r.ok === false) throw new Error(r?.error || 'respuesta vacía del backend')
      setFalloCarga('')
      setDatos(r)
    } catch (e) {
      if (vivo.current) setFalloCarga(String(e?.message || e || 'No se pudo leer el estado del proceso.'))
    }
  }, [])

  const pedir = useCallback(() => {
    if (temporizador.current) return
    const espera = Math.max(0, REFRESCO_MS - (Date.now() - ultimo.current))
    temporizador.current = setTimeout(() => { temporizador.current = null; cargar() }, espera)
  }, [cargar])

  useEffect(() => {
    vivo.current = true
    cargar()
    const filtrar = (d) => { if (d && KINDS.has(d.kind)) pedir() }
    const bajas = [onProgress(filtrar), onResultado(filtrar), onCloud(filtrar)]
    return () => {
      vivo.current = false
      bajas.forEach((b) => b && b())
      if (temporizador.current) { clearTimeout(temporizador.current); temporizador.current = null }
    }
  }, [cargar, pedir])

  async function accion(fn, id) {
    try {
      const r = await fn(id)
      setFalloAccion(r && r.ok === false ? (r.error || 'No se pudo completar la acción.') : (r?.aviso || ''))
    } catch (e) {
      setFalloAccion(String(e?.message || e || 'No se pudo completar la acción.'))
    }
    cargar()
  }

  const procesos = datos?.snapshot?.procesos || {}
  const activos = PROCESOS.filter(([k]) => procesos[k])
  const jobs = Array.isArray(datos?.cola_subidas?.pendientes) ? datos.cola_subidas.pendientes : []
  const avisos = [
    ...(datos?.snapshot?.avisos || []),
    ...(datos?.cola_subidas?.aviso_cola ? [datos.cola_subidas.aviso_cola] : []),
  ]
  const historial = Array.isArray(datos?.historial) ? datos.historial : []
  const tope = datos?.max_intentos ?? null
  const colaOrganizarVacia = datos?.cola_organizar && Array.isArray(datos.cola_organizar.jobs) && datos.cola_organizar.jobs.length === 0

  return (
    <div className="proceso" data-testid="panel-proceso">
      {falloCarga && (
        <span className="field-hint hint-error" role="alert">
          No se pudo leer el estado del proceso: {falloCarga}{' '}
          <button type="button" className="btn-ghost" onClick={cargar}>Reintentar</button>
        </span>
      )}
      {avisos.map((a) => <span key={a} className="field-hint hint-warn" role="alert">{a}</span>)}
      {falloAccion && <span className="field-hint hint-warn" role="alert">{falloAccion}</span>}

      <section className="proceso-bloque" aria-label="Proceso actual">
        <span className="field-label">Proceso actual</span>
        {datos && activos.length === 0 && <span className="field-hint">No hay ningún proceso en curso.</span>}
        {!datos && !falloCarga && <span className="field-hint" role="status">Cargando…</span>}
        {activos.map(([k, titulo]) => <ProcesoActual key={k} clave={k} titulo={titulo} p={procesos[k]} />)}
      </section>

      <section className="proceso-bloque" aria-label="Cola de subida">
        <span className="field-label">Cola de subida</span>
        {datos && jobs.length === 0 && <span className="field-hint">No hay subidas en cola.</span>}
        {jobs.length > 0 && (
          <table className="sub-tabla proceso-cola" aria-label="Cola de subida" data-testid="cola-subidas">
            <thead>
              <tr>
                <th scope="col">Id</th><th scope="col">Carpeta</th><th scope="col">Tipo</th>
                <th scope="col">Intentos</th><th scope="col">Último error</th><th scope="col">Creado (Madrid)</th>
                <th scope="col"><span className="sr-only">Acciones</span></th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((j) => {
                const agotado = tope != null && j.tipo === 'resultado' && Number(j.intentos || 0) >= tope
                return (
                  <tr key={j.id} data-testid={`subida-${j.id}`} data-agotado={agotado ? '1' : '0'}>
                    <th scope="row">{j.id}</th>
                    <td title={j.folder}>{nombre(j.folder)}</td>
                    <td>{TIPO_COLA[j.tipo] || j.tipo}</td>
                    <td>
                      {j.intentos || 0}
                      {j.cancelada
                        ? <span className="field-hint hint-warn" data-testid={`cancelada-${j.id}`}> Cancelada</span>
                        : agotado && <span className="field-hint hint-warn"> sin reintento automático</span>}
                    </td>
                    <td className="proceso-error">{j.ultimo_error || '—'}</td>
                    <td>{fechaMadrid(j.creado_en) || '—'}</td>
                    <td>
                      <div className="cola-acciones">
                        <button type="button" className="btn-ghost" onClick={() => accion(api.colaSubidasReintentar, j.id)}>Reintentar</button>
                        <button type="button" className="btn-ghost" onClick={() => accion(api.colaSubidasQuitar, j.id)}>Quitar</button>
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </section>

      <section className="proceso-bloque proceso-historial" aria-label="Historial de subidas">
        <span className="field-label">Historial de subidas</span>
        {datos && historial.length === 0 && <span className="field-hint">Aún no hay subidas terminadas.</span>}
        {historial.map((r, i) => <RunHistorial key={`${r.fecha}-${i}`} r={r} i={i} />)}
      </section>

      <section className="proceso-bloque" aria-label="Cola de organizar">
        <span className="field-label">Cola de organizar</span>
        {colaOrganizarVacia && <span className="field-hint">No hay trabajos en la cola de organizar.</span>}
        <ColaOrganizar />
      </section>
    </div>
  )
}
