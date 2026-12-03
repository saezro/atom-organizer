import { useEffect, useMemo, useRef, useState } from 'react'
import { api, onResultado } from '../bridge'
import GraficaSubida from './GraficaSubida'
import ProgresoSubida from './ProgresoSubida'
import useConfirmar from './useConfirmar'
import { añadirMuestra, diagnosticarCuello, estadisticasSerie, saludSubida } from './subidaMedicion'
import { SemaforoSubida, TablaPorPB } from './SaludSubida'
import DesgloseDestinoPB from './DesgloseDestinoPB'

const nf = (n, d = 1) => Number(n).toLocaleString('es-ES', { minimumFractionDigits: d, maximumFractionDigits: d })
const miles = (n) => Number(n || 0).toLocaleString('es-ES')

// mm:ss (o h:mm si pasa de la hora); '' si aún no hay estimación.
export function textoEta(seg) {
  if (seg == null || !Number.isFinite(seg) || seg < 0) return ''
  const t = Math.round(seg)
  const h = Math.floor(t / 3600)
  const m = Math.floor((t % 3600) / 60)
  const s = t % 60
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}`
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

const ETIQ_FASE_DESTINO = { drive: 'Recorriendo Drive', bucket: 'Listando bucket', comparando: 'Comparando' }

// Líneas de progreso de la inspección del destino. `fases` = último evento por fase
// ({n, total?, t_s}); `totalPrevio` = ficheros del último recorrido de esa carpeta (solo
// entonces hay "restante": sin total no se inventa); `seg` = tiempo transcurrido.
export function lineasProgresoDestino(fases, totalPrevio, seg) {
  const l = []
  const d = fases?.drive
  if (d) {
    const total = d.total ?? totalPrevio ?? null
    let t = `${ETIQ_FASE_DESTINO.drive}: ${miles(d.n)} ficheros`
    if (total) {
      t += ` de ~${miles(total)}`
      const resto = d.n > 0 && d.t_s > 0 && total > d.n ? (total - d.n) * (d.t_s / d.n) : null
      const eta = textoEta(resto)
      if (eta) t += ` · restante ~${eta}`
    }
    l.push(t)
  }
  const b = fases?.bucket
  if (b) l.push(`${ETIQ_FASE_DESTINO.bucket}: ${miles(b.n)} objetos`)
  const c = fases?.comparando
  if (c) l.push(`${ETIQ_FASE_DESTINO.comparando}${c.total != null ? ` ${miles(c.total)} ficheros` : ''}…`)
  if (!l.length) l.push('Preparando la inspección…')
  const el = textoEta(seg)
  if (el) l.push(`Transcurrido ${el}`)
  return l
}

// `mbps` del backend son megabITS/s; al operario se le enseñan MB/s (megabytes).
export function textoVelocidad(e) {
  if (!e || e.mbps == null || e.fase === 'listando' || e.comprobando) return ''
  const partes = [`${nf(e.mbps / 8)} MB/s`]
  if (e.files_per_s != null) partes.push(`${nf(e.files_per_s)} img/s`)
  const eta = textoEta(e.eta)
  if (eta) partes.push(`ETA ~${eta}`)
  return partes.join(' · ')
}

export function textoProgreso(e) {
  if (e && e.fase === 'listando') return 'Leyendo el bucket…'
  if (e && e.fase === 'verificando') return 'Verificando en el bucket…'
  if (e && e.comprobando) return `Comprobando ficheros ${e.comprobando.hechos}/${e.comprobando.total}…`
  if (!e || !e.urgentes || !e.resto) return ''
  return `urgentes ${e.urgentes.hechos}/${e.urgentes.total} · resto ${e.resto.hechos}/${e.resto.total}`
}

export function textoBytes(b) {
  if (b == null || !Number.isFinite(b)) return ''
  if (b >= 1e9) return `${nf(b / 1e9)} GB`
  if (b >= 1e6) return `${nf(b / 1e6)} MB`
  return `${Math.round(b / 1e3)} KB`
}

// Texto del desglose barato del destino (clave+tamaño, sin MD5): «urgentes 10 en bucket · 0 pendientes».
export function textoDesglose(g) {
  if (!g || !g.urgentes || !g.resto) return ''
  const t = (n, d) => `${n} ${d.total} (${d.en_bucket} en bucket · ${d.pendientes} pendientes${d.distintos ? ` · ${d.distintos} distintos` : ''})`
  return `${t('Urgentes', g.urgentes)} · ${t('Resto', g.resto)}`
}

export function textoDuracion(seg) {
  if (seg == null || !Number.isFinite(seg) || seg < 0) return ''
  const t = Math.round(seg)
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), x = t % 60
  if (h > 0) return `${h} h ${m} min`
  if (m > 0) return `${m} min ${x} s`
  return `${x} s`
}

const ETIQ_TIPO = { tiff_termica: 'TIFF térmica', termica_jpg: 'Térmica JPG', rgb_crops: 'RGB crops', rgb: 'RGB', csv: 'CSV', estadillos: 'Estadillos', otros: 'Otros' }
// Comprobaciones del prechequeo (mismo orden y ids que `prechequeo_resultado.py`); las etiquetas
// que llegan en los eventos de progreso pisan estas.
const PASOS_PRECHEQUEO = [
  ['manifiesto', 'Leyendo el registro del organizado'],
  ['cierre', 'Comprobando que las imágenes están procesadas y en disco'],
  ['estadillo', 'Leyendo el estadillo'],
  ['vuelos_exif', 'Cruzando los vuelos del estadillo con las horas de las fotos'],
  ['giro', 'Comprobando el giro de las imágenes por vuelo'],
  ['colisiones', 'Buscando imágenes que se pisan por nombre'],
  ['sin_clasificar', 'Buscando ficheros sin clasificar'],
  ['csv_recuentos', 'Contrastando las filas de los CSV con las imágenes'],
  ['imagenes_en_ventana', 'Comprobando el horario de cada imagen'],
  ['tiff_crop', 'Comprobando TIFF y recortes'],
  ['horas_csv', 'Comprobando las horas de los CSV'],
]
const ETIQ_PASO = { en_curso: 'En curso', ok: 'OK', aviso: 'Aviso', error: 'Error', no_comprobable: 'No comprobable' }

const ETIQ_ESTADO = { ok: 'OK', aviso: 'Aviso', error: 'Error', no_comprobable: 'No comprobable' }

const sumaDesgloses = (grupos, clave) => {
  const out = {}
  for (const [, g] of grupos) {
    for (const [k, v] of Object.entries(g[clave] || {})) {
      const d = out[k] || (out[k] = { ficheros: 0, bytes: 0 })
      d.ficheros += v.ficheros || 0
      d.bytes += v.bytes || 0
    }
  }
  return out
}

// Resumen de una pasada a partir de `metricas` del backend. Urgentes y resto por separado.
// `titulo` = «12.122 ficheros · 23,7 GB · 17 min 32 s · 22,6 MB/s · 28 vuelos».
export function resumenMetricas(m) {
  if (!m) return null
  const grupos = ['urgentes', 'resto'].map((k) => (m[k] ? [k, m[k]] : null)).filter(Boolean)
  if (!grupos.length) return null
  const subidos = grupos.reduce((a, [, g]) => a + (g.subidos || 0), 0)
  const bytes = grupos.reduce((a, [, g]) => a + (g.bytes_subidos || 0), 0)
  const porTipo = sumaDesgloses(grupos, 'subidos_por_tipo')
  const porVuelo = sumaDesgloses(grupos, 'subidos_por_vuelo')
  // Con desglose de lo subido, vuelos = los que tuvieron ficheros subidos; sin él (backend
  // antiguo) solo se sabe el máximo de las dos selecciones.
  const vuelos = Object.keys(porVuelo).length || Math.max(0, ...grupos.map(([, g]) => g.vuelos || 0))
  const dur = m.duracion_s
  const mbs = dur > 0 ? bytes / 1e6 / dur : null
  const partes = [`${miles(subidos)} ficheros`, textoBytes(bytes)]
  if (dur != null) partes.push(textoDuracion(dur))
  if (mbs != null) partes.push(`${nf(mbs)} MB/s`)
  if (vuelos) partes.push(`${vuelos} vuelos`)
  return { titulo: partes.join(' · '), grupos, subidos, bytes, dur, mbs, vuelos, porTipo, porVuelo }
}

// Spinner reutilizado de EsperaEstadillo (clase `espera-spinner`, ya definida en App.css).
function Spinner({ tam = '1rem' }) {
  return (
    <svg className="espera-spinner" viewBox="0 0 24 24" width={tam} height={tam} fill="none"
         stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" aria-hidden="true">
      <path d="M12 3a9 9 0 1 1-9 9" />
    </svg>
  )
}

// Espera antes de recalcular si la selección cambia seguida (carpeta/inspección).
export const DEBOUNCE_ESTADO_MS = 300

function Cuello({ diag }) {
  if (!diag) return null
  const visibles = diag.partes.filter((p) => p.pct >= 0.5)
  return (
    <div className={`sub-cuello sub-cuello-${diag.clave}`} role="group" aria-label="Cuello de botella">
      <div className="sub-cuello-cab">
        <span className="sub-cuello-etq">Cuello de botella</span>
        <strong className="sub-cuello-titulo">{diag.titulo}</strong>
      </div>
      <span className="sub-cuello-detalle">{diag.detalle}</span>
      {visibles.length > 0 && diag.clave !== 'medir' && (
        <>
          <div className="sub-reparto" aria-hidden="true">
            {visibles.map((p) => <span key={p.clave} className={`sub-reparto-${p.clave}`} style={{ width: `${p.pct}%` }} title={`${p.label}: ${nf(p.pct, 0)} %`} />)}
          </div>
          <ul className="sub-reparto-leyenda">
            {visibles.map((p) => <li key={p.clave}><i className={`sub-reparto-${p.clave}`} />{p.label} {nf(p.pct, 0)} %</li>)}
          </ul>
        </>
      )}
      <span className="sub-cuello-nota">{diag.advertencia}</span>
    </div>
  )
}

// `onActividad({subiendo, pct, error})` avisa a quien pinta la pestaña (punto de actividad).
// El panel se queda montado aunque su pestaña no esté a la vista para no perder la gráfica.
export default function PanelResultado({ carpeta, inspeccionId, ready, variante = 'tras-organizar', onActividad }) {
  const [modo, setModo] = useState('urgencia')
  const [subiendo, setSubiendo] = useState(false)
  const [estado, setEstado] = useState(null)
  // Último evento `estado` de progreso (el `done` pisa `estado` con el resumen).
  const [ultimo, setUltimo] = useState(null)
  const [resumen, setResumen] = useState(null)
  const [error, setError] = useState('')
  const [aviso, setAviso] = useState('')
  // Credencial de subida ({ok, reason}); null = aún sin comprobar.
  const [cred, setCred] = useState(null)
  // Aviso pre-subida: null | {cargando} | {checks, destino, error?}
  const [previa, setPrevia] = useState(null)
  // Progreso del prechequeo en curso: {n, pasos: {check_id: {etiqueta, i, estado, desde, t_s}}}
  const [progPre, setProgPre] = useState(null)
  const [ahoraPre, setAhoraPre] = useState(() => Date.now())
  const revisionRef = useRef(0)
  const [igualmente, setIgualmente] = useState(false)
  // «Sobrescribir todo (forzar resubida)»: SIEMPRE desmarcada al abrir el aviso, nunca persistida.
  const [forzar, setForzar] = useState(false)
  const [confirmar, dialogoConfirmar] = useConfirmar()
  // Desglose del destino (derivado del bucket, sobrevive a reiniciar la app).
  const [desglose, setDesglose] = useState(null)
  const [tick, setTick] = useState(0)
  // Cálculo automático del estado del destino: en curso y último error (visible, con reintento).
  // `hecho` = clave (carpeta+inspección+tick) del último cálculo terminado; `calculando` se deriva
  // de ella para que no haya ningún fotograma con botones activos antes de arrancar el cálculo.
  const [hecho, setHecho] = useState(null)
  const [errorEstado, setErrorEstado] = useState('')
  // Sin manifiesto del organizado (ni en la carpeta ni hacia arriba): subida bloqueada + motivo.
  const [bloqueo, setBloqueo] = useState('')
  const [avisoRaiz, setAvisoRaiz] = useState('')
  const [raizReal, setRaizReal] = useState('')  // raíz a la que el backend ajusta la carpeta elegida
  const ultimaSel = useRef(null)
  // Progreso en vivo de la inspección del destino ({inicio, fases:{drive|bucket|comparando}}) y
  // memoria del nº de ficheros del último recorrido por carpeta (da el total de la barra).
  const [progDestino, setProgDestino] = useState(null)
  const [ahoraDest, setAhoraDest] = useState(() => Date.now())
  const totalesCarpeta = useRef({})
  // Inspección en curso {sel, promesa, listo}: `revisar()` la reutiliza en vez de lanzar otra.
  const inspeccionRef = useRef(null)
  // «Al terminar, subir el resto»: lo ejecuta el backend al acabar urgentes (marcada por defecto).
  const [encadenar, setEncadenar] = useState(true)
  const encadenarRef = useRef(true)
  // El backend confirmó que esta subida tiene fase de resto (evento `start`).
  const [hayResto, setHayResto] = useState(false)
  // Ficheros que el Organizer no sabe clasificar (no se suben): [{ruta, motivo}] o null = sin consultar.
  const [sinClasDestino, setSinClasDestino] = useState(null)
  // Cronómetro de la subida en curso y serie para la gráfica.
  const [inicio, setInicio] = useState(null)
  const [ahora, setAhora] = useState(0)
  const [serie, setSerie] = useState([])

  useEffect(
    () =>
      onResultado((d) => {
        switch (d.kind) {
          case 'start':
            setHayResto(Boolean(d.resto))
            setError('')
            // Casilla desmarcada entre pulsar y arrancar (aún sin subida en curso): se reenvía.
            if (d.resto && encadenarRef.current === false && typeof api.resultadoEncadenar === 'function') {
              Promise.resolve(api.resultadoEncadenar(false)).catch((e) => setError(String(e?.message || e)))
            }
            setSubiendo(true); setAviso(''); setResumen(null); setEstado(null); setUltimo(null); setInicio(Date.now()); setAhora(Date.now()); setSerie([])
            break
          case 'estado':
            setSubiendo(true); setEstado(d); setUltimo(d)
            setSerie((s) => añadirMuestra(s, d))
            break
          case 'done':
            setEstado(d)
            if (!d.continua) { setSubiendo(false); setResumen(d); setTick((n) => n + 1) }
            break
          case 'encadenar':
            setEncadenar(Boolean(d.activo)); encadenarRef.current = Boolean(d.activo)
            break
          case 'aviso':
            setAviso(d.text || '')
            break
          case 'error':
            setSubiendo(false); setError(d.text || 'Error al subir el resultado.')
            break
          default:
        }
      }),
    []
  )

  async function comprobarCred() {
    try {
      if (typeof api.resultadoCredencial !== 'function') throw new Error('método resultadoCredencial no disponible')
      const r = await api.resultadoCredencial()
      return r && typeof r.ok === 'boolean' ? r : { ok: false, reason: 'No se pudo comprobar el login: respuesta vacía' }
    } catch (e) {
      return { ok: false, reason: `No se pudo comprobar el login: ${String(e?.message || e)}` }
    }
  }

  // Al cambiar el destino y al volver el foco a la ventana (el login puede
  // haber caducado o hacerse fuera mientras tanto).
  useEffect(() => {
    let vivo = true
    setPrevia(null)
    setIgualmente(false)
    const refrescar = async () => {
      const r = await comprobarCred()
      if (vivo) setCred(r)
    }
    refrescar()
    window.addEventListener('focus', refrescar)
    return () => { vivo = false; window.removeEventListener('focus', refrescar) }
  }, [carpeta])

  useEffect(() => {
    if (!subiendo) return undefined
    const id = setInterval(() => setAhora(Date.now()), 1000)
    return () => clearInterval(id)
  }, [subiendo])

  const sinCred = !cred || cred.ok === false
  const elegible = Boolean(ready && carpeta && inspeccionId) && !sinCred && !subiendo
  const claveEstado = `${carpeta}\u0000${inspeccionId}\u0000${tick}`
  const calculando = elegible && hecho !== claveEstado

  useEffect(() => {
    if (!calculando) return undefined
    const id = setInterval(() => setAhoraDest(Date.now()), 1000)
    return () => clearInterval(id)
  }, [calculando])

  // Estado del destino: se calcula solo al entrar, al cambiar carpeta/inspección (con debounce)
  // y al acabar cada subida; `tick` lo fuerza (botón). Una respuesta de una selección
  // anterior se descarta (`vivo` pasa a false en la limpieza del efecto).
  useEffect(() => {
    let vivo = true
    const ctl = new AbortController()
    setDesglose(null)
    setSinClasDestino(null)
    setErrorEstado('')
    setBloqueo('')
    setAvisoRaiz('')
    setHecho(null)
    setProgDestino(null)
    if (!(ready && carpeta && inspeccionId) || sinCred || subiendo) return undefined
    if (typeof api.resultadoInspeccionarDestino !== 'function') {
      setErrorEstado('método resultadoInspeccionarDestino no disponible'); setHecho(claveEstado); return undefined
    }
    const clave = claveEstado
    if (typeof carpeta !== 'string' || !carpeta.trim()) {
      setErrorEstado('La carpeta de salida no es una ruta válida'); setHecho(claveEstado); return undefined
    }
    const sel = `${carpeta}\u0000${inspeccionId}`
    const retraso = ultimaSel.current === null || ultimaSel.current === sel ? 0 : DEBOUNCE_ESTADO_MS
    ultimaSel.current = sel
    const t = setTimeout(() => {
      setProgDestino({ inicio: Date.now(), fases: {} })
      const alProgreso = (ev) => {
        if (!vivo || !ev?.fase) return
        setProgDestino((p) => ({ inicio: p?.inicio ?? Date.now(), fases: { ...(p?.fases || {}), [ev.fase]: ev } }))
      }
      const reg = { sel, listo: false, promesa: null }
      reg.promesa = new Promise((resolve) => resolve(api.resultadoInspeccionarDestino(carpeta, inspeccionId, ctl.signal, alProgreso)))
      inspeccionRef.current = reg
      reg.promesa
        .finally(() => { reg.listo = true })
        .then((d) => {
          if (!vivo) return
          if (!d || typeof d !== 'object') throw new Error('respuesta vacía del backend')
          if (d.sin_manifiesto) {
            setBloqueo(d.error || 'No hay manifiesto del organizado: no se puede subir.')
            setHecho(clave)
            return
          }
          setAvisoRaiz(d.aviso_raiz || '')
          setRaizReal(d.aviso_raiz ? (d.raiz || '') : '')
          if (d.ok === false) throw new Error(d.error || 'No se pudo inspeccionar el destino en el bucket.')
          setDesglose(d.desglose || null)
          setSinClasDestino(Array.isArray(d.sin_clasificar_lista) ? d.sin_clasificar_lista : null)
          if (d.n_recorridos > 0) totalesCarpeta.current[carpeta] = d.n_recorridos
          setHecho(clave)
        })
        .catch((e) => {
          if (!vivo) return
          setHecho(clave)
          setErrorEstado(String(e?.message || e))
        })
    }, retraso)
    return () => { vivo = false; clearTimeout(t); ctl.abort() }
  }, [ready, carpeta, inspeccionId, sinCred, subiendo, tick])
  const puede = ready && carpeta && inspeccionId && !subiendo && !sinCred && !bloqueo
  // Sin cifras no se sube: las acciones esperan al cálculo del estado.
  const sinCifras = calculando

  async function revisar(m = 'urgencia') {
    setModo(m)
    setError('')
    setIgualmente(false)
    setForzar(false)
    const miRevision = ++revisionRef.current
    setPrevia({ cargando: true })
    setProgPre(null)
    const c = await comprobarCred()
    setCred(c)
    if (!c.ok) { setPrevia(null); return }
    // Eventos de una revisión anterior (token obsoleto) se descartan.
    const alProgreso = (ev) => {
      if (revisionRef.current !== miRevision || !ev?.check_id) return
      setProgPre((p) => {
        const pasos = { ...(p?.pasos || {}) }
        const ant = pasos[ev.check_id]
        pasos[ev.check_id] = {
          etiqueta: ev.etiqueta, i: ev.i, estado: ev.estado,
          desde: ev.estado === 'en_curso' ? Date.now() : (ant?.desde ?? Date.now()),
          t_s: ev.estado === 'en_curso' ? null : ev.t_s,
        }
        return { n: ev.n, pasos }
      })
    }
    // Si ya hay una inspección de ESTA carpeta e inspección en curso (la del estado), se espera
    // a ella en vez de lanzar otra. Si esa se cancela (cambio de selección/limpieza) se pide una nueva.
    const enCurso = inspeccionRef.current
    const nueva = () => api.resultadoInspeccionarDestino(carpeta, inspeccionId)
    const pedirDestino = () => (enCurso && !enCurso.listo && enCurso.sel === `${carpeta}\u0000${inspeccionId}`
      ? enCurso.promesa.catch((e) => { if (e?.name === 'AbortError') return nueva(); throw e })
      : nueva())
    try {
      const [pre, destino] = await Promise.all([
        api.resultadoPrechequeo(carpeta, alProgreso),
        pedirDestino(),
      ])
      if (!pre || typeof pre !== 'object' || !Array.isArray(pre.checks)) {
        throw new Error('Respuesta inesperada del prechequeo de la subida')
      }
      if (!destino || typeof destino !== 'object') {
        throw new Error('Respuesta inesperada al inspeccionar el destino')
      }
      if (revisionRef.current !== miRevision) return
      setPrevia({ checks: pre.checks, okPre: pre.ok !== false, destino })
    } catch (e) {
      if (revisionRef.current !== miRevision) return
      setPrevia(null)
      setError(String(e?.message || e))
    }
  }

  const prechequeando = Boolean(previa?.cargando)
  useEffect(() => {
    if (!prechequeando) return undefined
    const t = setInterval(() => setAhoraPre(Date.now()), 1000)
    return () => clearInterval(t)
  }, [prechequeando])

  function cambiarEncadenar(v) {
    setEncadenar(v)
    encadenarRef.current = v
    if (subiendo && typeof api.resultadoEncadenar === 'function') {
      Promise.resolve(api.resultadoEncadenar(v))
        .then((r) => { if (r && r.ok === false) setHayResto(false) })
        .catch((e) => setError(String(e?.message || e)))
    }
  }

  async function lanzar(modoForzado, sobrescribirTodo = false) {
    const m = typeof modoForzado === 'string' ? modoForzado : modo
    setPrevia(null)
    setForzar(false)
    setError('')
    try {
      const seguir = m === 'urgencia' && encadenar && !(!sobrescribirTodo && desglose?.resto && nResto === 0)
      const r = sobrescribirTodo
        ? await api.resultadoSubir(carpeta, inspeccionId, m, seguir, true)
        : await api.resultadoSubir(carpeta, inspeccionId, m, seguir)
      if (r && r.started === false) setError(r.reason || 'No se pudo iniciar la subida.')
    } catch (e) {
      setError(String(e?.message || e))
    }
  }

  // «Confirmar y subir» del aviso previo. Con «Sobrescribir todo» marcada pide una segunda
  // confirmación con los totales del grupo (urgentes y, si se sube, resto).
  async function confirmarYSubir(d) {
    // Raíz ajustada: se sube la raíz de la salida, no la carpeta elegida -> confirmación explícita.
    if (avisoRaiz) {
      const okRaiz = await confirmar(`Se subirá ${raizReal || 'la raíz de la salida organizada'}, no la carpeta elegida. ¿Continuar?`)
      if (!okRaiz) return
    }
    if (!forzar) { lanzar(); return }
    const g = d?.desglose || desglose
    const conResto = modo === 'normal' || (encadenar && (g?.resto?.total || 0) > 0)
    const grupos = [g?.urgentes, conResto ? g?.resto : null].filter(Boolean)
    const n = grupos.reduce((a, x) => a + (x.total || 0), 0)
    const bytes = grupos.reduce((a, x) => a + (x.bytes_total || 0), 0)
    const ok = await confirmar(
      `Se van a resubir ${miles(n)} ficheros (${textoBytes(bytes)}). ` +
      'Esto pisará en el bucket los que ya existen, incluidos los que están en conflicto. ¿Continuar?'
    )
    if (ok) lanzar(modo, true)
  }

  const nConf = resumen?.conflictos?.length || 0
  const nFall = resumen?.fallidas?.length || 0
  const rest = desglose?.resto
  const nResto = rest ? rest.pendientes + rest.distintos : 0
  const urg = desglose?.urgentes
  const nUrg = urg ? urg.pendientes + urg.distintos : 0
  const sinClas = sinClasDestino ?? resumen?.sin_clasificar_lista ?? []
  const nSin = sinClas.length
  const todoSubido = Boolean(urg && rest) && nUrg === 0 && nResto === 0 && nSin === 0
  const restoEnCola = subiendo && hayResto && encadenar && modo === 'urgencia' && estado?.modo !== 'normal'
  const card = resumen ? resumenMetricas(resumen.metricas) : null
  const est = useMemo(() => estadisticasSerie(serie), [serie])
  const salud = useMemo(
    () => (subiendo || error ? saludSubida({ serie, ahora: ahora / 1000, error }) : null),
    [serie, ahora, subiendo, error])

  // Progreso del modo en curso (urgencia = solo urgentes; normal = ambos).
  const enNormal = ultimo?.modo === 'normal'
  const fHechos = ultimo ? (ultimo.urgentes?.hechos || 0) + (enNormal ? ultimo.resto?.hechos || 0 : 0) : 0
  const fTotal = ultimo ? (ultimo.urgentes?.total || 0) + (enNormal ? ultimo.resto?.total || 0 : 0) : 0
  const pct = ultimo?.bytes_total > 0 ? (ultimo.bytes_done / ultimo.bytes_total) * 100 : fTotal > 0 ? (fHechos / fTotal) * 100 : 0

  // Diagnóstico: en vivo con el último evento; al terminar, con las métricas finales.
  const medidasDiag = resumen?.metricas?.medidas || estado?.medidas
  const diag = useMemo(() => {
    if (!medidasDiag) return null
    const bytes = resumen?.metricas?.bytes_enviados ?? estado?.bytes_enviados ?? 0
    return diagnosticarCuello({
      medidas: medidasDiag, bytes,
      mbpsMedio: est.media != null ? est.media * 8 : null,
      ficheros: resumen?.metricas ? card?.subidos : estado?.ficheros_subidos,
      hilosMax: resumen?.metricas?.hilos_max ?? estado?.hilos_max,
    })
  }, [medidasDiag, resumen, estado, est.media, card])

  // «Midiendo…» es una espera: tras el FIN (o durante la verificación) ya no tiene sentido enseñarlo.
  const ocultarCuello = diag?.clave === 'medir' && (Boolean(resumen && !subiendo) || estado?.fase === 'verificando')

  useEffect(() => {
    if (onActividad) onActividad({ subiendo, pct: Math.round(pct), error: Boolean(error) })
  }, [onActividad, subiendo, pct, error])

  const bucketCol = (titulo, d) => (
    <div className="sub-estado-col">
      <span className="sub-estado-tit">{titulo}</span>
      {d ? (
        <>
          <span className="sub-estado-num"><strong>{miles(d.en_bucket)}</strong> / {miles(d.total)} ficheros en bucket{d.bytes_total != null ? ` · ${textoBytes(d.bytes_total)} del grupo` : ''}</span>
          <span className={'sub-estado-sub' + (d.pendientes ? ' sub-pend' : '')}>
            {d.pendientes ? `${miles(d.pendientes)} pendientes · ${textoBytes(d.bytes_pendientes)}` : nSin > 0 ? `Sin pendientes subibles · ${miles(nSin)} sin clasificar` : 'Nada pendiente'}
          </span>
          {d.distintos > 0 && <span className="sub-estado-sub sub-aviso">{miles(d.distintos)} con otro tamaño en el bucket</span>}
        </>
      ) : calculando ? <span className="sub-skeleton" role="status" aria-label={`Calculando ${titulo}`} /> : <span className="sub-estado-sub">—</span>}
    </div>
  )

  return (
    <div className="sub" data-variante={variante}>
      {dialogoConfirmar}
      <header className="sub-cab">
        <div className="sub-cab-tit">
          <h3 className="sub-titulo">Resultado en el bucket</h3>
          {estado?.prefix || previa?.destino?.prefijo ? (
            <span className="sub-destino"><strong>Destino: gs://plantas_pv_nl/{(estado?.prefix || previa.destino.prefijo).replace(/^\/+|\/+$/g, '')}/</strong></span>
          ) : (
            <span className="sub-destino-vacio">
              {variante === 'ya-organizado'
                ? 'Se sube tal cual la carpeta ya organizada, sin volver a organizar.'
                : 'Sube la carpeta organizada al bucket de la inspección.'}
            </span>
          )}
        </div>
        {!subiendo && puede && (
          <button type="button" className="btn-ghost sub-actualizar" onClick={() => setTick((n) => n + 1)} disabled={calculando} aria-busy={calculando}>
            {calculando && <Spinner />} Actualizar estado
          </button>
        )}
      </header>

      {calculando && (
        <div className="sub-calculando-bloque" role="status" aria-live="polite">
          <span className="field-hint sub-calculando"><Spinner /> Calculando estado…</span>
          {lineasProgresoDestino(
            progDestino?.fases, totalesCarpeta.current[carpeta],
            progDestino ? Math.max(0, (ahoraDest - progDestino.inicio) / 1000) : null,
          ).map((t, i) => <span key={i} className="field-hint sub-calculando-linea">{t}</span>)}
        </div>
      )}
      {bloqueo && <span className="field-hint hint-warn" role="alert">Subida bloqueada: {bloqueo}</span>}
      {avisoRaiz && !bloqueo && <span className="field-hint hint-warn" role="status">{avisoRaiz}</span>}
      {errorEstado && (
        <span className="field-hint hint-warn sub-error-estado" role="alert">
          No se pudo calcular el estado: {errorEstado}{' '}
          <button type="button" className="btn-ghost" onClick={() => setTick((n) => n + 1)}>Reintentar</button>
        </span>
      )}
      <div className="sub-estado" aria-label="Estado del bucket" aria-busy={calculando}>
        {bucketCol('Urgentes', desglose?.urgentes)}
        {bucketCol('Resto', desglose?.resto)}
        <div className="sub-estado-col">
          <span className="sub-estado-tit">Conflictos</span>
          <span className={'sub-estado-num' + (nConf ? ' sub-aviso' : '')}><strong>{resumen ? nConf : calculando ? <span className="sub-skeleton sub-skeleton-corto" aria-hidden="true" /> : '—'}</strong>{resumen ? ' en la última pasada' : ''}</span>
          <span className="sub-estado-sub">Existen con otro contenido; no se pisan.</span>
        </div>
      </div>
      {nSin > 0 && (
        <div className="field-hint hint-warn sub-sin-clasificar" role="alert">
          <strong>{miles(nSin)} fichero(s) sin clasificar, no se subirán</strong>
          <details>
            <summary>{miles(nSin)} fichero(s) sin clasificar — ver lista</summary>
            <ul>
              {sinClas.map((x) => <li key={x.ruta}>{x.ruta} — {x.motivo}</li>)}
            </ul>
          </details>
        </div>
      )}
      {desglose && <span className="sr-only">{textoDesglose(desglose)}</span>}

      <div className="sub-acciones">
        <button type="button" className="btn-run" onClick={() => revisar('urgencia')} disabled={!puede || sinCifras || Boolean(previa) || (Boolean(urg) && nUrg === 0)}
          title={urg && nUrg === 0 ? (nSin ? 'Sin urgentes pendientes' : 'Todo subido') : undefined}>Publicar urgentes</button>
        <label className="check sub-encadenar">
          <input type="checkbox" checked={encadenar && !(!subiendo && rest && nResto === 0)} disabled={!subiendo && Boolean(rest) && nResto === 0}
            onChange={(e) => cambiarEncadenar(e.target.checked)} />
          <span>Al terminar, subir el resto</span>
        </label>
        {restoEnCola && <span className="sub-resto-cola" aria-live="polite">Resto en cola</span>}
        <button type="button" className="btn-ghost" onClick={() => { setModo('normal'); lanzar('normal') }} disabled={!puede || sinCifras || !nResto} title={rest && !nResto ? (nSin ? 'Sin resto pendiente' : 'Todo subido') : undefined}>
          Subir el resto{nResto > 0 ? ` (${miles(nResto)} · ${textoBytes(rest.bytes_pendientes)})` : ''}
        </button>
        <button type="button" className="btn-ghost" onClick={() => revisar('normal')} disabled={!puede || sinCifras || Boolean(previa) || todoSubido}
          title={todoSubido ? 'Todo subido' : undefined}>Subir todo</button>
        {subiendo && <button type="button" className="btn-ghost sub-cancelar" onClick={() => api.resultadoCancelar()}>Cancelar</button>}
      </div>
      <span className="field-hint">
        Urgentes = lo necesario para el análisis. El resto se omite si ya está en el bucket; «Subir todo» hace ambos sin repetir.
      </span>

      {cred && sinCred && <span className="field-hint hint-warn" role="alert">{cred.reason || 'No hay credencial para publicar.'}</span>}
      {previa?.cargando && (() => {
        const pasos = progPre?.pasos || {}
        const n = progPre?.n || PASOS_PRECHEQUEO.length
        const actual = Object.values(pasos).find((x) => x.estado === 'en_curso')
        const hechos = Object.values(pasos).filter((x) => x.estado !== 'en_curso').length
        return (
          <div className="sub-previa" role="group" aria-label="Revisando antes de subir" aria-live="polite">
            <span className="field-label">
              Revisando antes de subir · Comprobación {Math.min(actual?.i ?? hechos + 1, n)} de {n}
            </span>
            {PASOS_PRECHEQUEO.map(([id, etiq]) => {
              const x = pasos[id]
              const est = x?.estado || 'pendiente'
              const seg = est === 'en_curso' ? Math.max(0, Math.floor((ahoraPre - x.desde) / 1000)) : x?.t_s != null ? Math.round(x.t_s) : null
              const clase = est === 'ok' ? 'hint-ok' : est === 'aviso' || est === 'error' ? 'hint-warn' : ''
              return (
                <span key={id} className={`field-hint ${clase}`}>
                  <strong>{est === 'pendiente' ? 'Pendiente' : ETIQ_PASO[est] || est}</strong> · {x?.etiqueta || etiq}
                  {seg != null ? ` (${seg} s)` : ''}
                </span>
              )
            })}
          </div>
        )
      })()}
      {previa && !previa.cargando && (() => {
        const hayError = previa.checks.some((c) => c.estado === 'error') || !previa.okPre || previa.destino?.ok === false
        const d = previa.destino
        return (
          <div className="sub-previa" role="group" aria-label="Aviso antes de subir">
            <span className="field-label">Antes de subir ({modo === 'normal' ? 'urgentes y resto' : 'solo urgentes'})</span>
            {previa.checks.map((c) => (
              <span key={c.id} className={`field-hint ${c.estado === 'ok' ? 'hint-ok' : c.estado === 'no_comprobable' ? '' : 'hint-warn'}`}>
                <strong>{ETIQ_ESTADO[c.estado] || c.estado}</strong> · {c.titulo}{c.detalle ? `: ${c.detalle}` : ''}
              </span>
            ))}
            {d?.ok === false && (
              <span className="field-hint hint-warn" role="alert">{d.error || 'No se pudo inspeccionar el destino en el bucket.'}</span>
            )}
            {d?.desglose && <span className="field-hint">{textoDesglose(d.desglose)}</span>}
            {d?.existe && (
              <div className="field-hint hint-warn sub-destino-total">
                <strong>Ya en el bucket (todo el destino, otras subidas incluidas): {miles(d.n_objetos)} objetos / {textoBytes(d.bytes)}</strong>
                {d.por_pb?.length ? <DesgloseDestinoPB porPb={d.por_pb} /> : null}
                {d.sobrescribe?.length ? (
                  <details>
                    <summary>{miles(d.sobrescribe.length)} ficheros pequeños (CSV, estadillos, índice) que se sobrescriben — ver lista</summary>
                    <span>{d.sobrescribe.join(', ')}</span>
                  </details>
                ) : null}
              </div>
            )}
            {d && !d.existe && d.detalle && <span className="field-hint">{d.detalle}</span>}
            {hayError && (
              <label className="check">
                <input type="checkbox" checked={igualmente} onChange={(e) => setIgualmente(e.target.checked)} />
                <span>Subir igualmente</span>
              </label>
            )}
            <label className="check">
              <input type="checkbox" checked={forzar} onChange={(e) => setForzar(e.target.checked)} />
              <span>Sobrescribir todo (forzar resubida)</span>
            </label>
            <div className="field-row">
              <button type="button" className="btn-run" onClick={() => confirmarYSubir(d)} disabled={hayError && !igualmente}>Confirmar y subir</button>
              <button type="button" className="btn-ghost" onClick={() => setPrevia(null)}>Cancelar aviso</button>
            </div>
          </div>
        )
      })()}
      {!(carpeta && inspeccionId) && <span className="field-hint">Elige la inspección y la carpeta de salida para poder publicar.</span>}

      {salud && <SemaforoSubida salud={salud} />}
      {(subiendo || ultimo || resumen || (error && inicio)) && (
        <ProgresoSubida
          ultimo={ultimo} resumen={resumen} card={card} subiendo={subiendo} error={error}
          inicio={inicio} ahora={ahora} pct={pct} est={est} hayResto={hayResto} modo={modo}
          nSin={resumen ? nSin : 0} fallidasN={nFall} conflictosN={nConf} />
      )}
      {(subiendo || (estado && !resumen)) && (
        <section className="sub-progreso" aria-label="Subida en curso">
          <GraficaSubida serie={serie} />
          <TablaPorPB porPb={ultimo?.por_pb} />
          {!ocultarCuello && <Cuello diag={diag} />}
        </section>
      )}

      {card && (
        <section className="sub-resumen" role="group" aria-label="Resumen de la subida">
          <span className="sub-resumen-etq">Resumen</span>
          <strong className="sub-resumen-titulo">{card.titulo}</strong>
          <div className="sub-resumen-grupos">
            {card.grupos.map(([k, g]) => (
              <span key={k} className="field-hint">
                {k === 'urgentes' ? 'Urgentes' : 'Resto'}: {miles(g.subidos)} subidos ({textoBytes(g.bytes_subidos)}) · {miles(g.omitidos)} ya en bucket ({textoBytes(g.bytes_omitidos)}) · {miles(g.pendientes - g.subidos)} sin subir
                {resumen.metricas.conflictos_n ? ` · ${resumen.metricas.conflictos_n} conflictos` : ''}
              </span>
            ))}
          </div>
          <div className="sub-resumen-desgloses">
            {Object.keys(card.porTipo).length > 0 && (
              <table className="sub-tabla" aria-label="Subido por tipo">
                <thead><tr><th scope="col">Tipo</th><th scope="col">Ficheros</th><th scope="col">Tamaño</th></tr></thead>
                <tbody>
                  {Object.entries(card.porTipo).sort((a, b) => b[1].bytes - a[1].bytes).map(([t, v]) => (
                    <tr key={t}><th scope="row">{ETIQ_TIPO[t] || t}</th><td>{miles(v.ficheros)}</td><td>{textoBytes(v.bytes)}</td></tr>
                  ))}
                </tbody>
              </table>
            )}
            {Object.keys(card.porVuelo).length > 0 && (() => {
              const filas = Object.entries(card.porVuelo).sort((a, b) => a[0].localeCompare(b[0], 'es', { numeric: true }))
              const maxB = Math.max(...filas.map(([, v]) => v.bytes), 1)
              return (
                <div className="sub-vuelos" role="table" aria-label="Subido por vuelo">
                  {filas.map(([v, d]) => (
                    <div className="sub-vuelo" role="row" key={v}>
                      <span className="sub-vuelo-n" role="rowheader">{v}</span>
                      <span className="sub-vuelo-b" aria-hidden="true"><i style={{ width: `${(d.bytes / maxB) * 100}%` }} /></span>
                      <span className="sub-vuelo-v" role="cell">{miles(d.ficheros)} · {textoBytes(d.bytes)}</span>
                    </div>
                  ))}
                </div>
              )
            })()}
          </div>
        </section>
      )}
      {resumen && !subiendo && serie.length >= 2 && (
        <section className="sub-resumen-grafica" aria-label="Gráfica de la subida">
          <GraficaSubida serie={serie} />
          {!card && !ocultarCuello && <Cuello diag={diag} />}
        </section>
      )}
      {resumen && !subiendo && <TablaPorPB porPb={ultimo?.por_pb} />}
      {resumen && !subiendo && card && !ocultarCuello && <Cuello diag={diag} />}
      {resumen?.cancelled && <span className="field-hint hint-warn">Subida cancelada. Lo ya subido se conserva.</span>}
      {nConf > 0 && <span className="field-hint hint-warn">{nConf} en conflicto (existen con otro contenido y no se pisan)</span>}
      {nFall > 0 && (
        <span className="field-hint hint-warn">
          {nFall} fallida{nFall === 1 ? '' : 's'}{' '}
          <button type="button" className="btn-ghost" onClick={lanzar} disabled={!puede}>Resubir fallidas</button>
        </span>
      )}
      {(resumen?.avisos || []).map((a) => <span key={a} className="field-hint hint-warn">{a}</span>)}
      {aviso && <span className="field-hint hint-warn">{aviso}</span>}
      {error && <span className="field-hint hint-warn" role="alert">{error}</span>}
    </div>
  )
}
