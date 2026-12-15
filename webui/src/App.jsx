import { useCallback, useEffect, useRef, useState } from 'react'
import { api, isServerMode, onAnalisis, onCalendarioPrevio, onCloud, onControlCarpeta, onControlUi, onProgress, registerPicker, whenBridgeReady } from './bridge'
import ProgressModal from './ProgressModal'
import { empaquetarRutas } from './trabajo/empaquetarRutas'
import PreflightModal from './PreflightModal'
import SinColocarModal from './SinColocarModal'
import RevisionIndiceModal from './RevisionIndiceModal'
import { modeloDesdeCalendario } from './calendarioHoras'
import { leerEsperaMin, esperaGuardada, guardarEsperaMin, paramsConEspera, ESPERA_REVISION_DEFECTO_MIN } from './revisionEspera'
import UpdateModal from './UpdateModal'
import FolderPicker from './FolderPicker'
import SplashInicio from './SplashInicio'
import NavIcon from './NavIcon'
import KioskScreen from './KioskScreen'
import KioskGuard from './KioskGuard.jsx'
import AvisoSesion from './AvisoSesion.jsx'
import SesionRemota from './SesionRemota.jsx'
import FileField from './FileField'
import cloudUploadConfirmando from './trabajo/cloudUploadConfirmando'
import TrabajoScreen from './trabajo/TrabajoScreen'
import HerramientasScreen from './HerramientasScreen'
import HistorialRuns from './logs/HistorialRuns.jsx'
import { useSesion } from './sesion/useSesion.js'
import PantallaEntrada from './sesion/PantallaEntrada.jsx'
import MenuCuenta from './MenuCuenta.jsx'
import './App.css'
import { conPlazo } from './plazo'
import useConfirmar from './trabajo/useConfirmar'
import { decidirGiroTiff } from './trabajo/prevueloGiro'
import { SPLIT_ADVANCED } from './schema'
import { initialState, buildParams } from './TaskBlock'
import ConfigRecortes, { parsePct } from './ConfigRecortes'

// Mismos campos avanzados que `PanelOrganizar`: el kiosco lanza el pipeline
// con el MISMO `advanced` que el escritorio (defaults del panel + sufijos
// autodetectados), no con `null` (defaults del backend, que difieren).
const KIOSK_ADV_FIELDS = SPLIT_ADVANCED.flatMap((s) => s.fields)

// Plazos de las llamadas que mandan una pantalla completa. Generosos a
// propósito: no son el límite del trabajo (organizar tarda lo que tarde, y el
// progreso llega por eventos), sino el límite de la RESPUESTA a "empieza" y a
// "léeme la cabecera del estadillo". Si vencen, algo va mal de verdad y más
// vale decirlo que dejar al operador mirando un modal mudo.
const ESPERA_ARRANQUE_MS = 25000
const ESPERA_ESTADILLO_MS = 60000

// De cinco pestañas a tres: «Organizar»/«SUBIR AL BUCKET» se funden en
// «Trabajo» (TrabajoScreen elige el destino) y «AEROTOOLS»/«OTROS EQUIPOS» en
// «Herramientas» (HerramientasScreen las apila). El icono de ajustes es un
// SVG inline (NavIcon ya trae el trazo 'config'), nunca un carácter/emoji.
// «Trabajo» es la pantalla de entrada (ya no hay pestaña «Inicio»). La pestaña
// de herramientas se muestra como «Avanzado».
export const NAV = [
  { id: 'trabajo', label: 'Trabajo', corto: 'Trabajo' },
  { id: 'herramientas', label: 'Avanzado', corto: 'Avanzado' },
  { id: 'config', label: 'Ajustes', corto: 'Ajustes' },
]

function basename(path) {
  return (path || '').split(/[\\/]/).pop()
}

// Combina la info de N estadillos (cada uno leído por separado con
// `api.readEstadilloInfo`, que solo sabe leer UN fichero) en un único resumen
// para el modal previo. Con un solo fichero se devuelve tal cual, sin tocar
// nada: el modal se ve exactamente igual que antes. Con varios, se etiqueta
// cada vuelo con su fichero de origen (columna «Estadillo» en la tabla) y no
// se calcula una franja horaria global, porque mezclar el formato de fecha de
// estadillos distintos podría dar un rango incorrecto; cada fila ya trae su
// propia hora.
function mergeEstadilloInfos(paths, infos) {
  if (infos.length === 1) return infos[0]

  const ok = []
  const errores = []
  infos.forEach((info, i) => {
    if (info && info.error) errores.push({ archivo: basename(paths[i]), error: info.error })
    else ok.push({ archivo: basename(paths[i]), info })
  })
  if (ok.length === 0) {
    return { error: errores.map((e) => `${e.archivo}: ${e.error}`).join(' · ') }
  }

  const empresas = []
  const trabajos = []
  const pilotos = []
  const drones = []
  const fechas = []
  const vuelos = []
  let num_vuelos = 0
  for (const { archivo, info } of ok) {
    if (info.empresa && !empresas.includes(info.empresa)) empresas.push(info.empresa)
    if (info.trabajo && !trabajos.includes(info.trabajo)) trabajos.push(info.trabajo)
    for (const p of info.pilotos || []) if (!pilotos.includes(p)) pilotos.push(p)
    for (const d of info.drones || []) if (!drones.includes(d)) drones.push(d)
    for (const f of info.fechas || []) if (!fechas.includes(f)) fechas.push(f)
    num_vuelos += info.num_vuelos || 0
    for (const v of info.vuelos || []) vuelos.push({ ...v, fuente: archivo })
  }

  return {
    empresa: empresas.join(' + '),
    trabajo: trabajos.join(' + '),
    fechas: fechas.sort(),
    pilotos,
    drones,
    num_vuelos,
    vuelos,
    hora_inicio: '',
    hora_final: '',
    errores,
  }
}

// Marca la fase `index` (1-based) como activa y las previas como hechas. Si el
// backend no mandó `plan` (tasks sin fases predefinidas), añade la fase que
// llega de forma dinámica.
function advancePhases(prev, data) {
  const { index, name, prev: closed } = data
  let next = [...prev]
  while (next.length < index) {
    next.push({ name: next.length === index - 1 ? name : '…', status: 'pending' })
  }
  return next.map((p, i) => {
    // Cerrar la fase que acaba de terminar con su duración y nº de errores.
    if (closed && i === closed.index - 1) {
      return {
        ...p,
        status: closed.errors > 0 ? 'error' : 'done',
        duration: closed.duration,
        errors: closed.errors,
        nFallos: closed.n_fallos ?? closed.errors,
        csv: closed.csv || null,
        rutas: closed.rutas || [],
        recursos: closed.recursos || null,
      }
    }
    if (i < index - 1) return { ...p, status: p.status === 'error' ? 'error' : 'done' }
    if (i === index - 1) return { ...p, status: 'active', name: p.name || name, startedAt: Date.now() }
    return p
  })
}

// Tope de lineas del log crudo. El pipeline emite un "." por imagen: en un
// vuelo de 5.000 fotos el array llegaba a 5.000+ entradas y CADA una se anexaba
// con `[...l, txt]`, que copia el array entero -> O(n^2) en el hilo de React.
// 500 lineas son mas de las que nadie lee hacia atras en un log en vivo, y el
// resumen final (evento `done`) no vive aqui, asi que no se pierde nada util.
const MAX_LOG = 500

function anexarLog(lineas, texto) {
  const siguiente = lineas.length >= MAX_LOG
    ? [...lineas.slice(lineas.length - MAX_LOG + 1), texto]
    : [...lineas, texto]
  return siguiente
}

function AppInterna() {
  const [confirmar, dialogoConfirmar] = useConfirmar()
  const [ready, setReady] = useState(false)
  const [section, setSection] = useState('trabajo')
  const [running, setRunning] = useState(false)

  // Sesión remota (SSH/benchmark) usando la máquina. Se poll-ea cada 5 s; si
  // la llamada falla se trata como "no activa" (fail-open, sin spamear la
  // consola) para no dejar al operador bloqueado por un bridge caído.
  const [sesionRemota, setSesionRemota] = useState(null)

  // Sesión (cuenta Google o invitado): gatea toda la UI de escritorio, salvo
  // el kiosco de la Pi (ver comprobación `!kiosco` más abajo, ese modo no
  // pasa por aquí). `useSesion` no hace polling, solo se refresca al montar
  // y tras entrar/salir.
  const { cargando: sesionCargando, entrando: sesionEntrando, entrado, cuenta, invitado, error: sesionError, entrarConGoogle, loginPassword, entrarSinCuenta, salir, refrescar: refrescarSesion } = useSesion()

  // `{organizer, estadillos}` del login usuario+contraseña; `null` = todo
  // visible (Google, broker o sesión sin dato). Sale de `cloudStatus`.
  const [accesoModulos, setAccesoModulos] = useState(null)
  useEffect(() => {
    if (!ready) return
    let vivo = true
    api.cloudStatus?.()
      .then((r) => { if (vivo) setAccesoModulos(r?.logged_in ? (r.acceso_modulos ?? null) : null) })
      .catch(() => { if (vivo) setAccesoModulos(null) })
    return () => { vivo = false }
  }, [ready, entrado, cuenta])

  // Confirmación de primer frame pintado (render_confirmar). Si Python no
  // recibe esta señal, el siguiente arranque asume pantalla negra y degrada
  // a rasterizado software. Doble rAF anidado: garantiza que el frame ya se
  // compuso, no solo que React ya hizo commit. Nunca debe romper la UI.
  // Los 3 s de espera son a propósito: el rAF sólo prueba que el renderer
  // pintó, no que Qt haya presentado esa superficie en la ventana; si el
  // usuario ve negro cierra en el acto, y al no llegar la confirmación el
  // arranque siguiente cae a software, que es el lado seguro del fallo.
  useEffect(() => {
    let timer = null
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        timer = setTimeout(() => api.renderConfirmar().catch(() => {}), 3000)
      })
    })
    return () => { if (timer) clearTimeout(timer) }
  }, [])

  // Estado del modal de progreso (derivado de los eventos atom:progress).
  const [modalOpen, setModalOpen] = useState(false)
  // Fotos fuera de rango del estadillo: `sinColocarN` = grupos pendientes (botón en
  // el modal de progreso); `sinColocarAbierto` = modal de colocación visible.
  const [sinColocarN, setSinColocarN] = useState(0)
  const [sinColocarAbierto, setSinColocarAbierto] = useState(false)
  const ultimoRunRef = useRef(null) // {task, params, advanced} para «Relanzar aplicar»
  const sinColocarRef = useRef({ indice: false, done: false, revision: false })
  // Revisión del índice (evento `revision`): `revisionModelo` = Modelo del calendario con el modal
  // abierto; `revisionFallo` = no se pudo leer el calendario (se dice, el run sigue esperando).
  const [revisionModelo, setRevisionModelo] = useState(null)
  const [revisionFallo, setRevisionFallo] = useState(null)
  const revisionEsperaMinRef = useRef(null)
  // Flag de release de la revisión (lo dice el backend, `disponible`): apagado = ni ajuste ni params.
  const [revisionDisponible, setRevisionDisponible] = useState(false)
  const [plant, setPlant] = useState('')
  const [phases, setPhases] = useState([]) // [{name, status}]
  const [progress, setProgress] = useState(0) // % de la fase activa
  // Estadísticas en vivo de la fase (evento `stats`): imágenes analizadas de M,
  // reparto RGB / térmica y rotaciones 270/90/sin rotar del run.
  const [stats, setStats] = useState(null)
  const [detail, setDetail] = useState([]) // log crudo (colapsable)
  const [finished, setFinished] = useState(null) // null | {ok, msg}
  // Recursos (disco/CPU) acumulados de todo el run, del evento `done`.
  // null cuando el backend no los manda o no hay veredicto.
  const [recursosTotales, setRecursosTotales] = useState(null)
  // Sonda inicial de la máquina (evento `maquina`): disco origen/destino,
  // núcleos, RAM y si la máquina ya está ocupada antes de arrancar el run.
  const [maquina, setMaquina] = useState(null)
  // Modo cola: trabajo de la cola que pinta el modal (eventos con `job_id`) y cuántos quedan
  // pendientes detrás de él.
  const jobIdRef = useRef(null)
  const [colaPendientes, setColaPendientes] = useState(0)

  // Modal PREVIO (info del estadillo). null | {loading, info, task, params, advanced}
  const [preflight, setPreflight] = useState(null)
  // Se pausa mientras haya un modal a pantalla completa (previo o revisión del índice): el polling
  // no aporta nada y cada setState re-renderiza App. Y solo se hace setState si el dato cambia.
  const pausaSesionRemota = Boolean(preflight) || Boolean(revisionModelo)
  useEffect(() => {
    if (pausaSesionRemota) return undefined
    let cancelado = false
    async function consultar() {
      let res
      try {
        res = await api.sesionRemota()
      } catch {
        res = { activa: false, motivo: null, desde: null }
      }
      if (cancelado) return
      setSesionRemota((prev) => (
        prev && res && prev.activa === res.activa && prev.motivo === res.motivo && prev.desde === res.desde ? prev : res
      ))
    }
    consultar()
    const id = setInterval(consultar, 5000)
    return () => {
      cancelado = true
      clearInterval(id)
    }
  }, [pausaSesionRemota])
  // Id de la petición del modal previo: un resultado con id viejo (cancelado/reabierto) se descarta.
  const preflightIdRef = useRef(0)
  const calPrevioBajaRef = useRef(null)   // baja de la suscripción al calendario previo en streaming

  // Versión REAL, la que dice version.py (vía updater.current_version()). Antes era
  // un literal en el header y quedó congelado en "v3.9" tras el reseteo de versionado.
  const [version, setVersion] = useState('')

  // El explorador in-app sustituye al diálogo nativo en modo servidor: se
  // registra una vez y `api.pickFolder`/`api.pickFile` lo invocan solos.
  const [picker, setPicker] = useState(null)
  useEffect(() => {
    registerPicker((mode) => new Promise((resolve) => setPicker({ mode, resolve })))
    return () => registerPicker(null)
  }, [])

  // Pantalla por defecto en la Raspberry Pi (modo `--server`): la UI completa
  // sigue montada debajo, pero el kiosco es un callejón sin salida táctil (el
  // avatar ya no abre nada); solo `setKiosco(true)` desde "Volver al kiosco"
  // vuelve a levantar este flag. La detección reutiliza el helper de
  // bridge.js (no hay heurística propia aquí).
  const [kiosco, setKiosco] = useState(() => isServerMode())
  // Splash de arranque: solo en el kiosco de la Pi. Se desmonta solo (el
  // propio componente avisa por `onFin`), no bloquea nada de debajo.
  const [splash, setSplash] = useState(() => isServerMode())
  // Estado propio del kiosco, separado a propósito del de `BucketScreen`
  // (`carpeta`) y `OrganizarScreen` (`destino`/`origen`): son pantallas
  // independientes y no deben compartir selección.
  const [kioskCarpeta, setKioskCarpeta] = useState('')
  // Igual que `estadRutas` en `BucketScreen`: lista ORDENADA de rutas, no un
  // string suelto (así lo consume `EstadilloField`, que sustituye al input
  // de texto plano que había aquí antes).
  const [kioskEstadillo, setKioskEstadillo] = useState([])
  // Resumen rico del estadillo recibido por red (planta/fechas/pilotos/
  // drones/vuelos/tiempo total): solo se rellena cuando `kioskEstadillo`
  // viene de `EsperaEstadillo` (`onRecibido`, segundo argumento). Se limpia
  // en cuanto la selección cambia por cualquier otro camino (autodetección,
  // quitar, cambio de carpeta), ver `kioskSetEstadillo` más abajo.
  const [kioskEstadilloInfo, setKioskEstadilloInfo] = useState(null)
  const [kioskInspeccion, setKioskInspeccion] = useState(null)
  // Estado de sesión cloud + catálogo de inspecciones para el kiosco. Se
  // replica aquí lo que ya hace `BucketScreen` (misma llamada, mismo shape)
  // porque esa pantalla no está montada cuando el kiosco es la vista activa.
  const [kioskCloudStatus, setKioskCloudStatus] = useState(null)
  const [kioskInspecciones, setKioskInspecciones] = useState([])
  // Cartel a pantalla completa (Task 6) ante `sin-credencial`/`sin-conexion`.
  // Descartable: el operario puede seguir organizando/subiendo sin sesión.
  // Se reabre solo si el estado empeora (ver `onCloud` de más abajo).
  const [avisoCerrado, setAvisoCerrado] = useState(false)
  // Contador que dispara la pantalla "cuenta" (PairScreen) dentro de
  // `KioskScreen` desde fuera de ese componente: no se puede llamar a su
  // `setAccion` directamente, así que cada incremento reabre el paso de
  // emparejamiento sin duplicar la lógica de pairing que ya vive allí.
  const [kioskAbrirCuenta, setKioskAbrirCuenta] = useState(0)
  // Único job de subida «en crudo» propio del kiosco (no hay equivalente
  // reutilizable a nivel de App: la subida normal vive dentro de
  // `BucketScreen`, que no está montado en modo kiosco).
  const [kioskSubiendo, setKioskSubiendo] = useState(false)
  // Resultado de la última subida del kiosco (done/error/no-arrancada). Se
  // pinta como pantalla propia y solo lo borra el operador.
  const [kioskResultado, setKioskResultado] = useState(null)
  const [kioskCloudPct, setKioskCloudPct] = useState(null)
  // Últimas estadísticas de la subida tal cual las manda el backend por
  // `atom:cloud` (`kind: 'stats'`): files_done/total, mbps, eta... La pantalla
  // de subida del kiosco las pinta; el porcentaje suelto no dice si van 3 o
  // 3.000 fotos ni cuánto queda.
  const [kioskCloudStats, setKioskCloudStats] = useState(null)

  // Misma llamada que `BucketScreen.cargarInspecciones`: se extrae para
  // poder invocarla también desde el botón «Actualizar lista» de
  // `InspeccionSelector` dentro del kiosco.
  // Python ya olvidó la sesión local tras un 401 (`auth_invalida`): se relee
  // para que `entrado`/`cuenta` cambien y salga la pantalla de entrada.
  useEffect(() => {
    const alInvalida = () => refrescarSesion({ silencioso: true })
    window.addEventListener('atom:auth-invalida', alInvalida)
    return () => window.removeEventListener('atom:auth-invalida', alInvalida)
  }, [refrescarSesion])

  const [kioskInspeccionesError, setKioskInspeccionesError] = useState(null)
  const kioskCargarInspecciones = useCallback(() => {
    return api
      .cloudInspecciones()
      .then((r) => {
        setKioskInspecciones(r?.inspecciones || [])
        setKioskInspeccionesError(r && r.ok === false
          ? (r.error || 'No se pudo cargar la lista de inspecciones.')
          : null)
      })
      .catch((e) => {
        setKioskInspecciones([])
        setKioskInspeccionesError(`No se pudo cargar la lista de inspecciones: ${e?.message || e}`)
      })
  }, [])

  useEffect(() => {
    if (!ready || !kiosco) return
    api.cloudStatus().then(setKioskCloudStatus).catch(() => setKioskCloudStatus(null))
    kioskCargarInspecciones()
  }, [ready, kiosco, kioskCargarInspecciones])

  // Progreso de la subida «en crudo»: no hay suscripción a `atom:cloud` a
  // nivel de App (solo la tiene `BucketScreen`, montada aparte), así que se
  // añade aquí una mínima y local al kiosco, ignorando los eventos con
  // `scope: 'estadillo'` (el kiosco no sube estadillos).
  useEffect(
    () =>
      onCloud((d) => {
        if (d.scope === 'estadillo') return
        switch (d.kind) {
          case 'start':
            setKioskSubiendo(true)
            setKioskCloudPct(0)
            setKioskCloudStats(null)
            break
          case 'stats':
            setKioskCloudPct(d.bytes_total ? Math.round((d.bytes_done / d.bytes_total) * 100) : 0)
            setKioskCloudStats(d)
            break
          case 'done':
            // Feedback SIEMPRE: la subida no puede desaparecer sin decir qué
            // hizo. `kioskResultado` mantiene la pantalla de resumen hasta que
            // el operador la cierra (en la Pi no hay logs a mano).
            setKioskSubiendo(false)
            setKioskCloudPct(null)
            setKioskCloudStats(null)
            setKioskResultado({
              ok: d.ok !== false && !d.cancelled,
              cancelada: Boolean(d.cancelled),
              subidos: d.uploaded ?? 0,
              omitidos: (d.skipped ?? 0) + (d.skipped_remoto ?? 0),
              bytes: d.bytes ?? 0,
              elapsed: d.elapsed ?? null,
              fallidos: d.failed_total ?? 0,
              // Garantia de completitud (backend): objetos comprobados contra
              // el bucket antes de escribir el manifest, y cuantas rondas de
              // subida hicieron falta. Sin mapearlas aqui no llegan al kiosco.
              verificado: d.verificado ?? null,
              verificados: d.verificados ?? null,
              items_total: d.items_total ?? null,
              rondas: d.rondas ?? null,
            })
            break
          case 'error':
            setKioskSubiendo(false)
            setKioskCloudPct(null)
            setKioskCloudStats(null)
            setKioskResultado({ ok: false, error: d.text || 'Error en la subida' })
            break
          // `login` lo emite el emparejamiento por QR; sin este caso el
          // kiosco se quedaba bloqueado despues de emparejar, porque
          // `kioskCloudStatus` seguia con el `sin-credencial` anterior.
          case 'login':
          case 'session':
            // Cambio de sesión (login/logout/expiración): refresca el status
            // del kiosco para recoger `estado`/`pendientes` y reabre el
            // aviso si el estado ha empeorado (no lo abre si ya estaba ok).
            api
              .cloudStatus()
              .then((s) => {
                setKioskCloudStatus(s)
                if (s?.estado && s.estado !== 'ok') setAvisoCerrado(false)
              })
              .catch(() => {})
            break
          default:
            break
        }
      }),
    []
  )

  useEffect(() => {
    whenBridgeReady()
      .then(() => api.appVersion())
      .then((r) => setVersion(r?.version || ''))
      .catch(() => {})
  }, [])

  // Lista los grupos pendientes; `abrir` = abrir el modal solo si hay alguno. Un error
  // de lectura NO se traga: se registra y se deja el botón para reintentar.
  function comprobarSinColocar(abrir) {
    api
      .sinColocarListar('', false)
      .then((r) => {
        // Carrera stats -> revision: si la pausa del índice ya está abierta, esta respuesta tardía
        // NO puede abrir SinColocarModal (escribiría al manifiesto fuera de la cola del run).
        if (sinColocarRef.current.revision) return
        if (!r || r.ok === false) {
          console.error('sin_colocar_listar', (r && r.error) || 'sin respuesta')
          setSinColocarN((n) => n || 1)
          return
        }
        const n = (r.grupos || []).length
        setSinColocarN(n)
        if (n > 0 && abrir) setSinColocarAbierto(true)
      })
      .catch((e) => console.error('sin_colocar_listar', e))
  }

  // Lee el calendario del backend y abre/refresca el modal de revisión. Un fallo NO se traga.
  async function cargarRevision() {
    try {
      const json = await api.revisionIndiceCalendario('')
      setRevisionModelo(modeloDesdeCalendario(json, { esperaMin: revisionEsperaMinRef.current }))
      setRevisionFallo(null)
      return { ok: true }
    } catch (e) {
      const msg = e?.message ? e.message : String(e)
      console.error('revision_indice_calendario', msg)
      setRevisionFallo(msg)
      return { ok: false, error: msg }
    }
  }

  // `api` del modal de revisión: acciones sobre el run + refresco del calendario tras cada una.
  const revisionApi = {
    latido: () => {
      Promise.resolve(api.revisionIndiceLatido()).catch((e) => console.error('revision_indice_latido', e))
    },
    asignar: async (claves, fila) => {
      const r = await api.revisionIndiceAsignar(claves, fila, '')
      // Un fallo a medias puede haber escrito parte: se relee el calendario y se devuelve el error.
      if (!r?.ok) { await cargarRevision(); return r }
      return cargarRevision()
    },
    aceptar: async (ids) => {
      const r = await api.revisionIndiceAceptar(ids, '')
      if (!r?.ok) { await cargarRevision(); return r }
      return cargarRevision()
    },
    continuar: async (modo) => {
      const r = await api.revisionIndiceContinuar(modo)
      if (r?.ok) setRevisionModelo(null)
      return r
    },
    cancelar: async () => {
      await api.runCancelar()
      return { ok: true }
    },
  }

  // Recarga/reconexión durante la pausa: el evento `revision` ya pasó, se consulta el estado real.
  // El calendario trae el `deadline_epoch` vigente (la cuenta atrás no se reinicia).
  // `alReconectar`: tras reconectar el SSE también pudo terminar la pausa mientras estaba caído (el
  // evento `phase` se perdió): si el backend ya no la tiene abierta, se cierra el modal obsoleto.
  function consultarEstadoRevision(alReconectar) {
    return Promise.resolve()
      .then(() => api.revisionIndiceEstado())
      .then((r) => {
        setRevisionDisponible(r?.ok === true && r.disponible === true)
        if (r?.ok && r.activa && r.estado === 'esperando') {
          sinColocarRef.current.revision = true
          setSinColocarAbierto(false)
          return cargarRevision()
        }
        if (r && r.ok === false) console.error('revision_indice_estado', r.error)
        else if (alReconectar && r?.ok && !r.activa) {
          setRevisionModelo(null)
          setRevisionFallo(null)
        }
      })
      .catch((e) => console.error('revision_indice_estado', e))
  }

  useEffect(() => {
    if (!ready) return undefined
    consultarEstadoRevision(false)
    const alReconectar = () => { consultarEstadoRevision(true) }
    window.addEventListener('atom:sse_reconectado', alReconectar)
    return () => window.removeEventListener('atom:sse_reconectado', alReconectar)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready])

  useEffect(() => {
    whenBridgeReady().then(() => setReady(true))
    return onProgress((d) => {
      // Cambios de la cola («modo cola»). `job_id` = trabajo en marcha; sin él, la cola quedó
      // libre. Al empezar un trabajo NUEVO el modal arranca limpio (como `startRun` con un run
      // directo) y se abre, aunque el operario lo hubiera cerrado.
      if (d.kind === 'cola') {
        if (d.job_id && d.job_id !== jobIdRef.current) {
          setPlant('')
          setPhases([])
          setProgress(0)
          setStats(null)
          setDetail([])
          setFinished(null)
          setRecursosTotales(null)
          setMaquina(null)
          setModalOpen(true)
          setRunning(true)
        }
        jobIdRef.current = d.job_id || null
        Promise.resolve(api.colaListar())
          .then((r) => setColaPendientes((r?.jobs || []).filter((j) => j.estado === 'pendiente').length))
          .catch(() => {})
        return
      }
      switch (d.kind) {
        case 'plant':
          setPlant(d.text || '')
          sinColocarRef.current = { indice: false, done: false, revision: false }
          setSinColocarN(0)
          setRevisionModelo(null)
          setRevisionFallo(null)
          // Un `organizar` lanzado en remoto (`/api/control/organizar`)
          // arranca `run_task` sin pasar por `startRun`: sin esto el modal
          // de progreso y el estado "ocupado" del kiosco no se enteraban
          // hasta el primer `phase`. `plant` es el primer evento del run,
          // así que entra en la vista de progreso ya desde ahí. Repetir
          // `setModalOpen`/`setRunning` en un run local (ya puestos por
          // `startRun`) es inocuo: mismo valor.
          setModalOpen(true)
          setRunning(true)
          break
        case 'plan':
          setPhases((d.data || []).map((name) => ({ name, status: 'pending' })))
          break
        case 'revision':
          // La pausa del índice sustituye a «fotos sin colocar»: un solo sitio donde decidir.
          sinColocarRef.current.revision = true
          setSinColocarAbierto(false)
          revisionEsperaMinRef.current = d.data?.espera_s != null ? d.data.espera_s / 60 : null
          cargarRevision()
          break
        case 'phase':
          // El run sigue: la pausa terminó (respondida, desatendida o cancelada).
          setRevisionModelo(null)
          setRevisionFallo(null)
          setProgress(0)
          setPhases((prev) => advancePhases(prev, d.data))
          break
        case 'progress':
          setProgress(Math.max(0, Math.min(100, d.value)))
          break
        case 'stats':
          // Python ya reinicia los contadores por fase; aquí solo se pinta.
          setStats(d.data || null)
          // Tras el índice (`vuelos` solo lo emite esa fase): si quedaron fotos sin
          // asignar, se pregunta dónde van. Una sola vez por run.
          if (d.data && d.data.vuelos != null && d.data.sin_asignar > 0
              && !sinColocarRef.current.indice && !sinColocarRef.current.revision) {
            sinColocarRef.current.indice = true
            comprobarSinColocar(true)
          }
          break
        case 'maquina':
          setMaquina(d.data || null)
          break
        case 'log':
          if (d.text) setDetail((l) => anexarLog(l, d.text))
          break
        case 'summary':
          if (d.text && d.text.trim() && !/^_+$/.test(d.text)) {
            setDetail((l) => anexarLog(l, d.text))
          }
          break
        case 'done': {
          setRunning(false)
          setRevisionModelo(null)
          setRevisionFallo(null)
          if (!sinColocarRef.current.done && !sinColocarRef.current.indice) {
            sinColocarRef.current.done = true
            comprobarSinColocar(false)
          }
          const info = d.data || null
          const closed = info && info.last
          setRecursosTotales((info && info.recursos_totales) || null)
          setPhases((prev) =>
            prev.map((p, i) => {
              if (closed && i === closed.index - 1) {
                return {
                  ...p,
                  status: closed.errors > 0 ? 'error' : 'done',
                  duration: closed.duration,
                  errors: closed.errors,
                  nFallos: closed.n_fallos ?? closed.errors,
                  csv: closed.csv || null,
                  rutas: closed.rutas || [],
                  recursos: closed.recursos || null,
                }
              }
              // Cancelado: la fase activa no se completó, no se pinta como hecha.
              if (info && info.status === 'cancelled') {
                return p.status === 'active' ? { ...p, status: 'pending' } : p
              }
              // Fases que nunca corrieron o seguían activas: cerrar como
              // hechas, preservando las que ya quedaron marcadas con error.
              return p.status === 'error' ? p : { ...p, status: 'done' }
            })
          )
          setFinished(
            info && info.status === 'cancelled'
              ? {
                  // Ni éxito ni error: estado propio con lo que se llegó a hacer.
                  ok: true,
                  cancelled: true,
                  hechas: info.hechas ?? null,
                  total: info.total_filas ?? null,
                  elapsed: info.elapsed,
                }
              : info
              ? {
                  ok: true,
                  // Rojo cuando hay fallos (status 'errors'; incluye fotos SIN_ORDENAR, que
                  // desde 3.4.141 son ERROR); ámbar solo para avisos.
                  fail: info.status === 'errors',
                  csvs: info.csvs || [],
                  warn: info.status === 'errors' || info.status === 'warning',
                  kind: info.status,
                  errors: info.errors,
                  warnings: info.warnings,
                  detalle_errores: info.detalle_errores || [],
                  detalle_avisos: info.detalle_avisos || [],
                  n_detalle_errores: info.n_detalle_errores,
                  n_detalle_avisos: info.n_detalle_avisos,
                  tiff_no_verticales: info.tiff_no_verticales || [],
                  tiff_no_verticales_total: info.tiff_no_verticales_total,
                  avisos: info.avisos || [],
                  avisosCsv: info.avisos_csv || null,
                  avisosCsvError: info.avisos_csv_error || null,
                  elapsed: info.elapsed,
                }
              : { ok: true }
          )
          break
        }
        case 'error':
          setRunning(false)
          // Si el error corta con una fase activa en el checklist (p.ej. sin
          // estadillo, cortado en "Índice"), esa fila pasa a rojo con el
          // mensaje real en vez de quedarse en "escaneando…" para siempre.
          setPhases((prev) =>
            prev.some((p) => p.status === 'active')
              ? prev.map((p) => (p.status === 'active' ? { ...p, status: 'error', msg: d.text } : p))
              : prev
          )
          setFinished({ ok: false, msg: d.text })
          break
        default:
          break
      }
    })
  }, [])

  // Entrada de "Ejecutar": si hay estadillo, primero el modal previo con la
  // info de vuelo; el pipeline no arranca hasta que el operador pulsa Comenzar.
  async function run(task, params, advanced) {
    // Sesión remota activa (benchmark por SSH): no se arranca nada local
    // mientras la máquina esté ocupada por otro trabajo.
    if (sesionRemota?.activa) return
    const estadillos = Array.isArray(params.estadillo) ? params.estadillo.filter(Boolean) : []
    if (task === 'split_images' && estadillos.length) {
      cerrarPreflight()   // descarta y cancela un calendario previo anterior aún en curso
      const id = preflightIdRef.current
      setPreflight({ loading: true, info: null, calendario: null, calCargando: false, calParcial: false, task, params, advanced })
      try {
        // `read_estadillo_info` lee el CSV en el hilo del bridge: si el fichero
        // está bloqueado (abierto en Excel) o es enorme, no vuelve y el modal se
        // queda en "loading" sin decir nada. Con plazo, el operador ve el motivo.
        const infos = await conPlazo(
          Promise.all(estadillos.map((p) => api.readEstadilloInfo(p))),
          ESPERA_ESTADILLO_MS,
          'No se pudo leer el estadillo (¿lo tienes abierto en Excel?). Ciérralo y vuelve a intentarlo.'
        )
        const info = mergeEstadilloInfos(estadillos, infos)
        if (id !== preflightIdRef.current) return
        // El modal se abre ya con la info del estadillo; el calendario (hora EXIF de las fotos del
        // origen, puede tardar minutos) carga aparte y no bloquea Comenzar/Cancelar. Un fallo es
        // visible en el modal, nunca un calendario vacío.
        setPreflight((p) => (p ? { ...p, loading: false, info, calCargando: true } : p))
        // Streaming: el esqueleto de vuelos (del estadillo) llega al instante y las fotos se van
        // sumando (`parcial`); `done` trae el modelo definitivo. Sin plazo: leer miles de fotos
        // puede tardar más de 10 min. Suscripción ANTES de iniciar (el esqueleto sale ya en la
        // llamada); eventos con otro `req_id` (peticiones viejas) se descartan.
        const fallo = (error) => {
          if (id !== preflightIdRef.current) return
          bajaCalendarioPrevio()
          setPreflight((p) => (p ? { ...p, calCargando: false, calParcial: false,
            calendario: { ok: false, error } } : p))
        }
        bajaCalendarioPrevio()
        calPrevioBajaRef.current = onCalendarioPrevio((d) => {
          if (d.req_id !== id || id !== preflightIdRef.current) return
          if (d.kind === 'error') return fallo(d.text || 'No se pudo leer el calendario.')
          if (d.kind !== 'esqueleto' && d.kind !== 'parcial' && d.kind !== 'done') return
          const fin = d.kind === 'done'
          setPreflight((p) => (p ? { ...p, calendario: d.data, calCargando: !fin, calParcial: !fin } : p))
          if (fin) bajaCalendarioPrevio()
        })
        api.calendarioPrevioIniciar(params.origen, estadillos, advanced, id)
          .then((r) => { if (r && r.started === false) fallo(r.error || r.reason || 'No se pudo leer el calendario.') })
          .catch((e) => fallo(e?.message ? e.message : String(e)))
      } catch (e) {
        if (id !== preflightIdRef.current) return
        setPreflight((p) => (p ? { ...p, loading: false, info: { error: String(e) } } : p))
      }
      return
    }
    if (task === 'tif_rotating') {
      // Prevuelo: avisa de TIFF ya verticales y deja decidir (forzar_giro).
      const decididos = await decidirGiroTiff(params, confirmar)
      if (!decididos) return
      startRun(task, decididos, advanced)
      return
    }
    startRun(task, params, advanced)
  }

  function startRun(task, params, advanced) {
    ultimoRunRef.current = { task, params, advanced }
    // Reset del estado del modal para la nueva corrida.
    setPlant('')
    setPhases([])
    setProgress(0)
    setStats(null)
    setDetail([])
    setFinished(null)
    setRecursosTotales(null)
    setMaquina(null)
    setModalOpen(true)
    setRunning(true)
    // `estadillo` viaja como array por toda la UI (así es como se arma el
    // modal previo), pero el bridge/backend sigue esperando un único string
    // por ese campo: se empaqueta justo antes de mandarlo.
    ;(async () => {
      try {
        // Espera de la pausa de revisión (ajuste del front, no Config.ini): solo el organizador.
        const base = Array.isArray(params.estadillo)
          ? { ...params, estadillo: empaquetarRutas(params.estadillo) }
          : params
        // Solo si el usuario guardó un valor: sin él los params son idénticos a los de siempre.
        // Un valor guardado ilegible NO bloquea organizar (puede que la revisión esté apagada):
        // se avisa en el log del proceso y se omite.
        const { params: sendParams, aviso } = paramsConEspera(task, base, revisionDisponible)
        if (aviso) setDetail((l) => anexarLog(l, aviso))
        // Con plazo: si el bridge se queda colgado, `runTask` no resuelve nunca
        // y el modal se quedaba en "Preparando…" sin botón para salir.
        const res = await conPlazo(
          api.runTask(task, sendParams, advanced),
          ESPERA_ARRANQUE_MS,
          'El programa no respondió al arrancar el proceso. No se ha organizado nada: ' +
            'cierra este aviso y vuelve a intentarlo.'
        )
        if (res && res.started === false) {
          setRunning(false)
          setFinished({ ok: false, msg: res.reason || 'No se pudo iniciar.' })
        }
      } catch (e) {
        setRunning(false)
        setFinished({ ok: false, msg: e?.message ? e.message : String(e) })
      }
    })()
  }

  const bajaCalendarioPrevio = useCallback(() => {
    if (calPrevioBajaRef.current) {
      calPrevioBajaRef.current()
      calPrevioBajaRef.current = null
    }
  }, [])

  // Cierra el modal previo: invalida la petición en curso (su resultado se descarta) y le
  // pide al backend que corte la lectura de fotos.
  const cerrarPreflight = useCallback(() => {
    preflightIdRef.current += 1
    bajaCalendarioPrevio()
    api.calendarioPrevioCancelar().catch(() => {})
    setPreflight(null)
  }, [bajaCalendarioPrevio])

  const confirmPreflight = useCallback(() => {
    if (!preflight) return
    const { task, params, advanced } = preflight
    cerrarPreflight()
    startRun(task, params, advanced)
  }, [preflight, cerrarPreflight])

  // Replica `OrganizarScreen.handleRun`: mismo `task`/params que «Organizar
  // completo» (`rename` por defecto, sin panel avanzado → `advanced: null`),
  // así que pasa por el mismo `run()` de arriba y abre el mismo modal previo
  // (si hay estadillo) y el mismo `ProgressModal`.
  function kioskOrganizar({ origen, destino, estadillo }) {
    // `estadillo` ya llega como array (viene de `EstadilloField`); solo se
    // filtran huecos, sin volver a empaquetar un string suelto.
    const estadillos = Array.isArray(estadillo) ? estadillo.filter(Boolean) : []
    const adv = { ...initialState(KIOSK_ADV_FIELDS) }
    if (kioskSufijos?.ok) {
      adv.end_thermo_files = kioskSufijos.thermal || ''
      adv.end_rgb_files = kioskSufijos.rgb || ''
    }
    run('split_images', { origen, destino, estadillo: estadillos, rename: true },
      buildParams(KIOSK_ADV_FIELDS, adv))
  }

  // Autodetección al elegir carpeta, igual que el escritorio: estadillo
  // (`PasoEstadillo`) y sufijos térmica/RGB (`PanelOrganizar`). Con estadillo
  // detectado, «Organizar» abre el mismo modal previo con el resumen de
  // vuelos. Fail-open: si no se detecta nada se sigue eligiendo a mano. Al
  // cambiar de carpeta se vacía el estadillo anterior (era de otro vuelo).
  const [kioskSufijos, setKioskSufijos] = useState(null)
  // Indicador «¿hay estadillo en esta carpeta?» junto al selector del
  // kiosco (KioskScreen): reusa la misma detección de arriba, solo que aquí
  // se guarda encontrado/nombre/buscando para pintarlo en vez de rellenar el
  // campo. `recibidoLan` sale de `estadillo_espera_estado` (mismo dato que
  // expone `GET /api/estadillo/espera` como `recibido`): si ya llegó un
  // estadillo por LAN pendiente de mover, se avisa aunque la carpeta no
  // traiga ninguno a mano.
  const [kioskEstadilloEnCarpeta, setKioskEstadilloEnCarpeta] = useState({
    buscando: false, encontrado: false, nombre: null, recibidoLan: false, candidatosPadre: [],
  })
  // Único punto que toca `kioskEstadillo`: si llega `info` (segundo
  // argumento, solo lo manda `EsperaEstadillo` vía `onRecibido`) se guarda el
  // resumen rico; cualquier otro camino (autodetección, elegir/quitar a
  // mano, cambio de carpeta) lo limpia — la tarjeta de solo lectura de
  // `EstadilloField` solo tiene sentido mientras el fichero actual es
  // exactamente el que se acaba de recibir.
  function kioskSetEstadillo(rutas, info) {
    setKioskEstadillo(rutas)
    setKioskEstadilloInfo(info || null)
  }

  // Confirma un candidato de la carpeta PADRE (`kioskEstadilloEnCarpeta.
  // candidatosPadre`, ver más abajo) como estadillo del trabajo: mismo camino
  // que una elección manual (`kioskSetEstadillo`/`EstadilloField`), nunca se
  // añade solo. Guard de doble-click con `includes`, igual que
  // `PasoEstadillo.subirEstadillo`'s análogo de escritorio (`cambiarEstadRutas`
  // con `candidatosPadre` filtrado tras usar): un segundo click sobre el mismo
  // candidato no lo duplica.
  function kioskUsarCandidatoPadre(ruta) {
    setKioskEstadillo((prev) => (prev.includes(ruta) ? prev : [...prev, ruta]))
    setKioskEstadilloInfo(null)
    setKioskEstadilloEnCarpeta((prev) => ({
      ...prev,
      candidatosPadre: (prev.candidatosPadre || []).filter((r) => r !== ruta),
    }))
  }

  useEffect(() => {
    if (!kiosco || !kioskCarpeta) return
    let vivo = true
    setKioskEstadillo([])
    setKioskEstadilloInfo(null)
    setKioskSufijos(null)
    setKioskEstadilloEnCarpeta({
      buscando: true, encontrado: false, nombre: null, recibidoLan: false, aviso: null, candidatosPadre: [],
    })
    api.estadillosDetectar(kioskCarpeta)
      .then((r) => {
        const rutas = Array.isArray(r?.rutas) ? r.rutas : []
        // No pisar una elección manual hecha mientras se buscaba.
        if (vivo && !r?.error && rutas.length) setKioskEstadillo((prev) => (prev.length ? prev : rutas))
        if (vivo) {
          setKioskEstadilloEnCarpeta((prev) => ({
            ...prev, buscando: false, encontrado: rutas.length > 0,
            nombre: rutas.length ? rutas[0].split(/[/\\]/).pop() : null,
            // 2+ estadillos en la MISMA carpeta (`aviso_estadillos_misma_carpeta`):
            // van a abortar el run más tarde, se avisa ya aquí.
            aviso: r?.aviso_misma_carpeta || null,
            // Estadillos válidos sueltos en la carpeta PADRE (`candidatos_padre`):
            // nunca se añaden solos (decisión de Rodrigo, caso Marcos), solo se
            // avisan con su ruta completa hasta que el operario los confirme.
            candidatosPadre: Array.isArray(r?.candidatos_padre) ? r.candidatos_padre : [],
          }))
        }
      })
      .catch(() => { if (vivo) setKioskEstadilloEnCarpeta((prev) => ({ ...prev, buscando: false })) })
    api.estadilloEsperaEstado?.()
      .then((r) => { if (vivo) setKioskEstadilloEnCarpeta((prev) => ({ ...prev, recibidoLan: Boolean(r?.recibido) })) })
      .catch(() => {})
    const off = onAnalisis((d) => {
      if (d.scope !== 'suffixes' || !vivo) return
      if (d.kind === 'done') setKioskSufijos(d.data || null)
    })
    ;(async () => {
      try {
        await api.analisisReset()
        if (vivo) await api.detectSuffixesStart(kioskCarpeta)
      } catch { /* fail-open: defaults del panel */ }
    })()
    return () => { vivo = false; off() }
  }, [kiosco, kioskCarpeta])

  // Devuelve la ruta elegida (o null si se cancela): la usa tanto el botón
  // «Elegir carpeta…» de `KioskScreen` como el «Elige carpeta» que enseña
  // `EsperaEstadillo` mientras espera un estadillo sin carpeta todavía —
  // mismo selector, sin duplicarlo.
  async function kioskPickCarpeta() {
    const path = await api.pickFolder()
    // `carpeta_trabajo_fijar` es el estado único de carpeta de trabajo que
    // leen las rutas remotas `/api/control/*` (ver `bridge.js`): se
    // mantiene sincronizado con lo elegido en pantalla, path elegido o
    // `null` si se cancela el selector. Fire-and-forget, igual que el resto
    // de llamadas de este flujo (`estadilloEsperaCarpeta` más abajo).
    api.carpetaTrabajoFijar?.(path || null)?.catch?.(() => {})
    if (path) setKioskCarpeta(path)
    return path
  }

  // El portátil puede fijar la carpeta de trabajo del kiosco sin tocar la
  // pantalla (`/api/control/carpeta`, remoto): el servidor avisa por
  // `atom:control_carpeta` y aquí se refleja igual que una elección a mano,
  // SIN volver a llamar al backend (ya la fijó él, es quien avisó). Basta
  // con `setKioskCarpeta`: el efecto de autodetección de arriba está
  // indexado por `kioskCarpeta` y re-detecta el estadillo de la nueva
  // carpeta solo. `?.` porque no todos los mocks de test exponen
  // `onControlCarpeta` todavía.
  // Marco azul de "control remoto activo" (Task «control remoto del kiosco»):
  // se enciende PLENO con CUALQUIER accion remota (`atom:control_ui` o el
  // `atom:control_carpeta` ya existente). Sin eventos nuevos, a los 15s se
  // atenúa (opacidad, ~5s) hasta un estado TENUE que se QUEDA así — ya NO se
  // desmonta solo (pedido de Rodrigo: antes desaparecía del todo a los 20s;
  // ahora solo un toque/tecla LOCAL lo quita, ver efecto de abajo, que es la
  // señal de que ha vuelto una persona delante del kiosco). Un evento nuevo
  // (`encenderControlRemoto` de nuevo) lo vuelve a poner pleno.
  // `encenderControlRemotoRef` vive en un ref (no una nueva suscripción por
  // canal) para poder llamarlo desde el listener de `onControlCarpeta` de
  // aquí abajo SIN abrir una segunda suscripción a ese mismo canal (algunos
  // stubs de test, y el SSE real cuando llega por polling, solo esperan un
  // handler por canal).
  const [controlRemotoVisible, setControlRemotoVisible] = useState(false)
  const [controlRemotoDesvanecido, setControlRemotoDesvanecido] = useState(false)
  const timerDesvanecerRef = useRef(null)
  const limpiarTimersControlRemoto = useCallback(() => {
    if (timerDesvanecerRef.current) clearTimeout(timerDesvanecerRef.current)
    timerDesvanecerRef.current = null
  }, [])
  const encenderControlRemoto = useCallback(() => {
    limpiarTimersControlRemoto()
    setControlRemotoVisible(true)
    setControlRemotoDesvanecido(false)
    timerDesvanecerRef.current = setTimeout(() => setControlRemotoDesvanecido(true), 15000)
  }, [limpiarTimersControlRemoto])
  // Toque o tecla LOCAL (no el `pointerdown`/`keydown` sintético de un
  // toque remoto, que no pasa por el hardware): apaga el marco al instante,
  // sin esperar el desvanecido, y cancela los temporizadores en curso.
  useEffect(() => {
    const apagarLocal = () => {
      limpiarTimersControlRemoto()
      setControlRemotoVisible(false)
      setControlRemotoDesvanecido(false)
    }
    window.addEventListener('pointerdown', apagarLocal)
    window.addEventListener('keydown', apagarLocal)
    return () => {
      window.removeEventListener('pointerdown', apagarLocal)
      window.removeEventListener('keydown', apagarLocal)
    }
  }, [limpiarTimersControlRemoto])
  useEffect(() => limpiarTimersControlRemoto, [limpiarTimersControlRemoto])

  useEffect(() => onControlCarpeta?.((d) => {
    encenderControlRemoto()
    if (d?.path !== undefined) setKioskCarpeta(d.path || '')
  }), [encenderControlRemoto])

  useEffect(() => onControlUi?.(() => encenderControlRemoto()), [encenderControlRemoto])

  // En cuanto el kiosco tiene carpeta E inspección elegidas, se lanza el
  // listado del bucket EN BACKGROUND (fire-and-forget): así, cuando el
  // operario llegue a «Antes de subir» (`kioskComprobarSubida`), el
  // inventario ya está calculado o casi, en vez de arrancar de cero en ese
  // momento. El resultado se ignora aquí a propósito: quien pinta el resumen
  // es `kioskComprobarSubida`, que vuelve a preguntar.
  const kioskPrefijo = kioskInspeccion?.prefijo
  useEffect(() => {
    if (!kioskCarpeta || !kioskPrefijo) return
    api.cloudPrepare(kioskCarpeta, kioskPrefijo).catch(() => {})
  }, [kioskCarpeta, kioskPrefijo])

  // Espera al evento `atom:cloud` (`kind:'inventario'`) del prefijo dado.
  // Con timeout: un bucket enorme o un fallo de red no puede dejar al
  // operario colgado en «Antes de subir» sin poder continuar.
  function esperarInventario(prefijo) {
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        off()
        resolve(false)
      }, 30000)
      const off = onCloud((d) => {
        if (d.kind !== 'inventario' || d.prefix !== prefijo) return
        clearTimeout(timer)
        off()
        resolve(Boolean(d.ok))
      })
    })
  }

  // Espera al evento `atom:analisis` (scope 'estadillos') lanzado por
  // `estadillosDetectarStart`: el escaneo (`os.walk` + parseo pandas de cada
  // candidato) de una carpeta de vuelo grande congelaba la ventana igual que
  // `detect_suffixes`, así que va en hilo (Task async estadillos_detectar).
  // Con timeout: un fallo o carpeta enorme no puede dejar al operario colgado
  // en «Antes de subir» sin poder continuar.
  function esperarEstadillos() {
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        off()
        resolve({ n_estadillos: 0, info: null, error: 'timeout' })
      }, 30000)
      const off = onAnalisis((d) => {
        if (d.scope !== 'estadillos') return
        if (d.kind === 'done') { clearTimeout(timer); off(); resolve(d.data) }
        if (d.kind === 'error') { clearTimeout(timer); off(); resolve({ n_estadillos: 0, info: null, error: d.text }) }
        if (d.kind === 'cancelled') { clearTimeout(timer); off(); resolve({ n_estadillos: 0, info: null, error: null }) }
      })
    })
  }

  // Comprobación EN SECO previa a subir: `cloudPrepare` dice cuántos ficheros
  // hay pendientes de verdad y `estadillosDetectarStart` qué se ha volado
  // (días, vuelos, pilotos, drones), en hilo aparte para no congelar la
  // ventana. No sube nada; el kiosco pinta el resultado como resumen y solo
  // entonces `kioskSubirCrudo` arranca la subida real.
  async function kioskComprobarSubida({ carpeta, inspeccion }) {
    const prefijo = inspeccion?.prefijo
    if (!carpeta || !prefijo) return null
    const estadillosPromise = esperarEstadillos()
    const [prepareInicial, arranqueEstadillos] = await Promise.all([
      api.cloudPrepare(carpeta, prefijo).catch((e) => ({ ok: false, error: String(e) })),
      // Que falle la detección de estadillos NO impide subir: es informativa.
      api.analisisReset().then(() => api.estadillosDetectarStart(carpeta))
        .catch((e) => ({ started: false, reason: String(e) })),
    ])
    let prepare = prepareInicial
    // Si no llegó a arrancar (p.ej. ya había otro análisis en curso), no hay
    // evento que esperar: se resuelve al instante en vez de agotar el timeout.
    const estadillos = arranqueEstadillos?.started === false
      ? { n_estadillos: 0, info: null, error: arranqueEstadillos.reason || 'No se pudo iniciar la detección de estadillos.' }
      : await estadillosPromise
    // Si el listado (precalentado arriba, o recién lanzado por este mismo
    // `cloudPrepare` si no había caché) aún no ha terminado, se espera al
    // evento y se repregunta UNA vez para traer los pendientes reales. Si
    // llega `ok:false` o hay timeout, se sigue con el `prepare` a secas: la
    // subida no puede quedar bloqueada por no saber el número exacto.
    if (prepare?.inventario === 'calculando') {
      const ok = await esperarInventario(prefijo)
      if (ok) prepare = await api.cloudPrepare(carpeta, prefijo).catch(() => prepare)
    }
    return { prepare, estadillos }
  }

  // Replica el tramo relevante de `BucketScreen.subir`, sin el `cloudPrepare`
  // (ya lo hizo `kioskComprobarSubida` para pintar el resumen) y sin subida de
  // estadillo (fuera del alcance de esta pantalla).
  async function kioskSubirCrudo({ carpeta, inspeccion }) {
    const prefijo = inspeccion?.prefijo
    if (!carpeta || !prefijo) return
    setKioskResultado(null)
    setKioskSubiendo(true)
    try {
      const r = await cloudUploadConfirmando(carpeta, prefijo, inspeccion?.id, confirmar)
      // `started:false` no emite ningún evento `atom:cloud`: sin esto la
      // pantalla de subida se cerraría sola y en la Pi no quedaría rastro.
      if (r && r.started === false) {
        setKioskSubiendo(false)
        setKioskResultado({ ok: false, error: r.reason || 'No se pudo iniciar la subida.' })
      }
    } catch (e) {
      setKioskSubiendo(false)
      setKioskResultado({ ok: false, error: String(e?.message || e) })
    }
  }

  const kioskBusy = running || kioskSubiendo
  const kioskFaseActiva = phases.find((p) => p.status === 'active')?.name || plant
  const kioskProgreso = running
    ? { fase: kioskFaseActiva || 'Procesando…', pct: progress }
    : kioskSubiendo
      ? {
          fase: kioskCloudStats ? 'Subiendo' : 'Empezando subida…',
          pct: kioskCloudPct ?? 0,
          subida: true,
          stats: kioskCloudStats,
        }
      : null

  // Puerta de entrada: sin sesión (ni Google ni invitado) no se pinta la UI de
  // escritorio. Va DESPUÉS de todos los hooks — en particular del efecto de
  // `api.renderConfirmar()`, que debe dispararse también aquí: si esa
  // confirmación no llega, el arranque siguiente degrada a rasterizado
  // software y la app va lenta (ver `atom_core/render_state.py`).
  // El kiosco no pasa por el gate: es un panel táctil sin teclado.
  if (!kiosco && !entrado) {
    // Mientras se resuelve `cloudStatus` no se pinta nada: si hay cuenta
    // vinculada, enseñar la pantalla de entrada y quitarla acto seguido es un
    // parpadeo en cada arranque.
    if (sesionCargando) return <div className="app" />
    return (
      <div className="app">
        {sesionRemota?.activa && (
          <SesionRemota motivo={sesionRemota.motivo} desde={sesionRemota.desde} />
        )}
        {/* `onPerfilActivado` es obligatorio en la práctica: sin ella, activar
            un perfil guardado caía en el `window.location.reload()` de
            PantallaEntrada, el ÚNICO camino de entrada que remonta la webview
            entera en vez de seguir en el mismo proceso JS. Con `refrescar` la
            sesión se recoge en sitio, igual que en el login normal. */}
        <PantallaEntrada
          onGoogle={entrarConGoogle}
          onPassword={loginPassword}
          onInvitado={entrarSinCuenta}
          cargando={sesionEntrando}
          error={sesionError}
          onPerfilActivado={refrescarSesion}
        />
      </div>
    )
  }

  return (
    // `app-kiosco` marca el modo kiosco en la RAIZ, no en cada pantalla: asi la
    // regla anti-seleccion de texto cubre tambien lo que se monta fuera de
    // `.kiosk` (AvisoSesion, SplashInicio) y lo que se anada en el futuro.
    <div className={kiosco ? 'app app-kiosco' : 'app'}>
      {dialogoConfirmar}
      {controlRemotoVisible && (
        <div
          className={'kiosk-control-marco' + (controlRemotoDesvanecido ? ' kiosk-control-marco-desvanecido' : '')}
          aria-hidden="true"
        >
          <span className="kiosk-control-marco-texto">Control remoto</span>
        </div>
      )}
      {sesionRemota?.activa && (
        <SesionRemota motivo={sesionRemota.motivo} desde={sesionRemota.desde} />
      )}
      {splash && <SplashInicio onFin={() => setSplash(false)} />}
      {kiosco && !avisoCerrado && (
        <AvisoSesion
          estado={kioskCloudStatus?.estado}
          pendientes={kioskCloudStatus?.pendientes || 0}
          onEmparejar={() => {
            setAvisoCerrado(true)
            setKioskAbrirCuenta((n) => n + 1)
          }}
          onCerrar={() => setAvisoCerrado(true)}
        />
      )}
      {!kiosco && (
        <header className="brand">
          <h1>
            <span className="atom">ATOM</span> <span className="org">ORGANIZER</span>
          </h1>
          {version && <span className="ver">v{version}</span>}
          <MenuCuenta
            cuenta={cuenta}
            invitado={invitado}
            onAjustes={() => setSection('config')}
            onSalir={() => {
              // Volver a entrar debe aterrizar en «Trabajo», no en la pantalla
              // en la que se cerró sesión.
              setSection('trabajo')
              salir()
            }}
          />
          {/* El kiosco es un callejón sin salida táctil (el avatar ya no
              abre nada): sin este botón, en la Pi no habría forma de volver
              a él desde la UI completa, porque Chromium arranca en modo
              kiosco y no tiene barra de URL para recargar. Solo en modo
              servidor: en escritorio no existe el kiosco. */}
          {isServerMode() && (
            <button type="button" className="btn-ghost volver-kiosco" onClick={() => setKiosco(true)}>
              <svg width="1em" height="1em" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
                <polyline points="9 22 9 12 15 12 15 22" />
              </svg>
              Volver al kiosco
            </button>
          )}
        </header>
      )}

      {!kiosco && (
        <nav className="seg" role="tablist" aria-label="Secciones">
          {NAV.map((n) => (
            <button
              key={n.id}
              className={'seg-btn' + (section === n.id ? ' active' : '')}
              onClick={() => setSection(n.id)}
              title={n.label}
              aria-label={n.label}
              role="tab"
              aria-selected={section === n.id}
            >
              <NavIcon id={n.id} />
              <span className="seg-txt">{n.corto}</span>
            </button>
          ))}
        </nav>
      )}

      <main>
        {kiosco ? (
          <KioskGuard status={kioskCloudStatus} ocupado={Boolean(kioskBusy || kioskSubiendo)}>
            <KioskScreen
              status={kioskCloudStatus}
              carpeta={kioskCarpeta}
              onPickCarpeta={kioskPickCarpeta}
              inspecciones={kioskInspecciones}
              errorInspecciones={kioskInspeccionesError}
              inspeccion={kioskInspeccion}
              onSelectInspeccion={setKioskInspeccion}
              onActualizarInspecciones={kioskCargarInspecciones}
              estadillo={kioskEstadillo}
              onEstadillo={kioskSetEstadillo}
              estadilloInfo={kioskEstadilloInfo}
              estadilloEnCarpeta={kioskEstadilloEnCarpeta}
              onUsarCandidatoPadre={kioskUsarCandidatoPadre}
              onOrganizar={kioskOrganizar}
              onSubirCrudo={kioskSubirCrudo}
              onComprobarSubida={kioskComprobarSubida}
              onRefreshStatus={() =>
                api.cloudStatus().then(setKioskCloudStatus).catch(() => setKioskCloudStatus(null))
              }
              credencialOk={kioskCloudStatus?.estado === 'ok'}
              abrirCuenta={kioskAbrirCuenta}
              busy={kioskBusy}
              progreso={kioskProgreso}
              resultado={kioskResultado}
              onCerrarResultado={() => setKioskResultado(null)}
              onRunTask={(task, params) => run(task, params, null)}
              revision={revisionModelo ? { modelo: revisionModelo, api: revisionApi } : null}
            />
          </KioskGuard>
        ) : section === 'trabajo' ? (
          <TrabajoScreen
            ready={ready}
            running={running}
            onRun={run}
            onCloudStatusChange={setKioskCloudStatus}
            acceso={accesoModulos}
          />
        ) : section === 'herramientas' ? (
          <HerramientasScreen running={running} onRun={run} />
        ) : (
          <ConfigScreen ready={ready} revisionDisponible={revisionDisponible} />
        )}
      </main>

      {preflight && (
        <PreflightModal
          info={preflight.info}
          calendario={preflight.calendario}
          calCargando={preflight.calCargando}
          calParcial={preflight.calParcial}
          loading={preflight.loading}
          onStart={confirmPreflight}
          onCancel={cerrarPreflight}
        />
      )}

      {modalOpen && (
        <ProgressModal
          plant={plant}
          phases={phases}
          progress={progress}
          stats={stats}
          detail={detail}
          finished={finished}
          recursosTotales={recursosTotales}
          maquina={maquina}
          sinColocarN={sinColocarN}
          colaPendientes={colaPendientes}
          onSinColocar={() => setSinColocarAbierto(true)}
          onClose={() => setModalOpen(false)}
          onCancel={() => api.runCancelar()}
        />
      )}

      {!kiosco && revisionModelo && <RevisionIndiceModal modelo={revisionModelo} api={revisionApi} />}

      {revisionFallo && !revisionModelo && (
        <div className="pm-overlay ri-overlay" role="dialog" aria-modal="true" aria-label="Revisión del índice">
          <div className="pm-card">
            <h2 className="pm-title">Revisión del índice: fotos sin colocar</h2>
            <p className="pm-status err" role="alert" data-testid="ri-fallo">
              ✗ No se pudo leer el calendario: {revisionFallo}. El proceso sigue esperando tu respuesta.
            </p>
            <div className="pm-actions">
              <button type="button" className="btn-ghost" onClick={() => cargarRevision()}>Reintentar</button>
              <button type="button" className="btn-run" onClick={async () => {
                const r = await api.revisionIndiceContinuar('tal_cual')
                if (r?.ok) setRevisionFallo(null)
                else setRevisionFallo(r?.error || 'no se pudo continuar')
              }}>Continuar tal cual</button>
              <button type="button" className="btn-ghost" onClick={() => api.runCancelar()}>Cancelar run</button>
            </div>
          </div>
        </div>
      )}

      {sinColocarAbierto && (
        <SinColocarModal
          destino=""
          running={running}
          onClose={() => { setSinColocarAbierto(false); comprobarSinColocar(false) }}
          onRelanzar={
            ultimoRunRef.current
              ? () => {
                  const u = ultimoRunRef.current
                  setSinColocarAbierto(false)
                  startRun(u.task, u.params, u.advanced)
                }
              : undefined
          }
        />
      )}

      {picker && (
        <FolderPicker
          mode={picker.mode}
          startPath={null}
          onPick={(p) => { picker.resolve(p); setPicker(null) }}
          onCancel={() => { picker.resolve(null); setPicker(null) }}
        />
      )}
    </div>
  )
}

// Traduce el resultado del updater a una frase. Los fallos se DICEN (antes se
// perdían en silencio y la app parecía estar al día cuando en realidad no había
// podido ni preguntar).
function textoUpdate(upd) {
  if (!upd) return 'Comprobando la última versión publicada…'
  if (upd.pendiente) return 'Aún no se ha comprobado; se hace solo a los pocos segundos de abrir.'
  if (!upd.ok) return `No se pudo comprobar: ${upd.error || 'error desconocido'}`
  if (upd.update_available) return `Hay una versión nueva: ${upd.latest} (tienes la ${upd.current}).`
  return `Estás en la última versión (${upd.current}).`
}

function ConfigScreen({ ready, revisionDisponible }) {
  // Historial de procesos: sustituye el contenido de la card por
  // `HistorialRuns` en vez de abrir un modal — mismo patrón que el resto de
  // Ajustes (pantalla completa, no popups), y así no interfiere con
  // ProgressModal/el flujo de organizar.
  const [verHistorial, setVerHistorial] = useState(false)
  const [ruta, setRuta] = useState('')
  const [tablaRecortes, setTablaRecortes] = useState([]) // tabla versionada (solo lectura)
  const [overrides, setOverrides] = useState({}) // {MODELO|MODELO_Z: texto %} del Config de usuario
  const [cfgError, setCfgError] = useState('') // Config.ini ilegible (p.ej. camara_rgb inválida)
  const [camaraFix, setCamaraFix] = useState('') // '' | 'Z' | 'W': corrección explícita de camara_rgb
  const [loaded, setLoaded] = useState(false)
  const [saved, setSaved] = useState(null) // null | {ok, msg}

  // Estado del updater. Antes no había NINGUNA forma de ver por qué el aviso de
  // versión nueva no aparecía: el chequeo corre solo y se tragaba los errores.
  const [upd, setUpd] = useState(null)            // null | {pendiente} | resultado de check
  const [buscandoUpd, setBuscandoUpd] = useState(false)

  useEffect(() => {
    if (!ready) return
    // `estado_update` no está en METODOS_REMOTOS (el cliente remoto no lo ve):
    // si no existe se dice, en vez de dejar el texto colgado en «Comprobando…».
    Promise.resolve(api.estadoUpdate?.())
      .then((r) => setUpd(r ?? { ok: false, error: 'no disponible en este modo' }))
      .catch((e) => setUpd({ ok: false, error: String(e) }))
  }, [ready])

  async function buscarUpdate() {
    setBuscandoUpd(true)
    try {
      setUpd(await api.checkUpdate())
    } catch (e) {
      setUpd({ ok: false, error: String(e) })
    } finally {
      setBuscandoUpd(false)
    }
  }

  // Aceleración gráfica (render_estado/render_set_modo). No va por
  // readConfig/writeConfig: es un ajuste propio del shell (WebView2/Qt), no
  // de la config del organizador.
  const [renderModo, setRenderModo] = useState('auto')
  const [renderActiva, setRenderActiva] = useState(null) // null hasta cargar
  const [renderSaved, setRenderSaved] = useState(null) // null | {ok, msg}

  useEffect(() => {
    if (!ready) return
    api
      .renderEstado()
      .then((r) => {
        if (r?.modo) setRenderModo(r.modo)
        setRenderActiva(r?.activa ?? null)
      })
      .catch(() => {})
  }, [ready])

  async function cambiarRenderModo(modo) {
    setRenderModo(modo)
    setRenderSaved(null)
    try {
      const res = await api.renderSetModo(modo)
      setRenderSaved(
        res?.ok
          ? { ok: true, msg: 'Se aplicará al reiniciar la app.' }
          : { ok: false, msg: res?.error || 'No se pudo cambiar.' }
      )
    } catch (e) {
      setRenderSaved({ ok: false, msg: String(e) })
    }
  }

  // «Esperar mi respuesta tras el índice (min)»: ajuste del front (localStorage), ver revisionEspera.js.
  const [esperaTxt, setEsperaTxt] = useState(() => {
    try { return String(leerEsperaMin()) } catch { return String(ESPERA_REVISION_DEFECTO_MIN) }
  })
  const [esperaMsg, setEsperaMsg] = useState(null) // null | {ok, msg}
  async function guardarEspera() {
    try {
      // Blur sin cambios: no se guarda nada (un valor nunca tocado no debe viajar en los params).
      const g = esperaGuardada()
      if (!g.error && String(g.min ?? ESPERA_REVISION_DEFECTO_MIN) === String(esperaTxt).trim()) return
      const n = guardarEsperaMin(esperaTxt)
      setEsperaTxt(String(n))
      // También en el backend: los runs lanzados por control remoto no pasan por este front.
      const r = await api.revisionIndiceGuardarEspera(n)
      if (r?.ok) setEsperaMsg({ ok: true, msg: `Se esperará ${n} min tras el índice.` })
      else setEsperaMsg({ ok: false, msg: `Guardado en esta pantalla, pero no en el equipo (los runs remotos no lo usarán): ${r?.error || 'sin respuesta'}` })
    } catch (e) {
      setEsperaMsg({ ok: false, msg: e?.message ? e.message : String(e) })
    }
  }

  // Carga inicial de la config persistente.
  useEffect(() => {
    if (!ready) return
    api
      .readConfig()
      .then((c) => {
        setRuta(c?.ruta_thermoviewer || '')
        setCfgError(c?.error || '')
        setTablaRecortes(c?.recortes_tabla || [])
        const pbm = c?.percentage_by_models || {}
        setOverrides(Object.fromEntries(Object.entries(pbm).map(([k, v]) => [k, v == null ? '-' : String(v)])))
        setLoaded(true)
      })
      .catch(() => setLoaded(true))
  }, [ready])

  async function pickRuta() {
    const path = await api.pickFile()
    if (path) setRuta(path)
  }

  async function save() {
    const percentage_by_models = {}
    for (const [clave, txt] of Object.entries(overrides)) {
      const pct = parsePct(txt)
      if (pct === null) {
        setSaved({ ok: false, msg: `% inválido en ${clave}: debe estar entre 0 y 100.` })
        return
      }
      percentage_by_models[clave] = pct
    }
    if (cfgError && !camaraFix) {
      setSaved({ ok: false, msg: 'El Config.ini actual no es válido: elige la cámara RGB por defecto para poder guardar.' })
      return
    }
    try {
      const res = await api.writeConfig({
        ruta_thermoviewer: ruta, percentage_by_models, ...(camaraFix ? { camara_rgb: camaraFix } : {}),
      })
      if (res?.ok) { setCfgError(''); setCamaraFix('') }
      setSaved(res?.ok ? { ok: true, msg: 'Configuración guardada.' } : { ok: false, msg: res?.error || 'No se pudo guardar.' })
    } catch (e) {
      setSaved({ ok: false, msg: String(e) })
    }
  }

  if (verHistorial) {
    return (
      <div className="card">
        <h2 className="card-title">Historial de procesos</h2>
        <HistorialRuns onVolver={() => setVerHistorial(false)} />
      </div>
    )
  }

  return (
    <div className="card">
      <h2 className="card-title">Configuración</h2>

      <div className="field">
        <span className="field-label">Diagnóstico</span>
        <button type="button" className="btn-ghost" onClick={() => setVerHistorial(true)}>
          Ver historial de procesos
        </button>
        <span className="field-hint">
          Runs anteriores del organizador, agrupados por planta, con sus logs y errores.
        </span>
      </div>

      <div className="field">
        <span className="field-label">Actualizaciones</span>
        <button
          type="button"
          className="btn-ghost"
          aria-label="Buscar actualizaciones ahora"
          disabled={buscandoUpd}
          onClick={buscarUpdate}
        >
          {buscandoUpd ? 'Comprobando…' : 'Buscar actualizaciones'}
        </button>
        <span className="field-hint">{textoUpdate(upd)}</span>
      </div>

      <FileField
        label="Ruta de ThermoViewer.exe"
        value={ruta}
        onPick={pickRuta}
        onType={setRuta}
        placeholder="Solo Windows · necesario para la extracción térmica (TMC)"
      />
      <span className="field-hint">
        Ejecutable de ThermoViewer instalado en el equipo. Se usa en AEROTOOLS → «Térmica ·
        extracción». Si no está en su ruta por defecto, indícalo aquí.
      </span>

      {cfgError && (
        <div className="field" data-testid="config-invalida">
          <span className="field-hint hint-warn">Config.ini no válido: {cfgError}</span>
          <span className="field-label">Cámara RGB por defecto</span>
          <select className="glass-input" value={camaraFix} onChange={(e) => setCamaraFix(e.target.value)}>
            <option value="">Elige para corregir…</option>
            <option value="Z">Zoom (_Z)</option>
            <option value="W">Wide (_W)</option>
          </select>
          <span className="field-hint">Al guardar se reescribe el Config.ini con este valor.</span>
        </div>
      )}

      <ConfigRecortes
        tabla={tablaRecortes}
        overrides={overrides}
        onChange={(o) => { setOverrides(o); setSaved(null) }}
        loaded={loaded}
      />

      {saved && (
        <span className={`field-hint ${saved.ok ? 'hint-ok' : 'hint-warn'}`}>{saved.msg}</span>
      )}

      <button className="btn-run" disabled={!ready} onClick={save}>
        Guardar configuración
      </button>

      {revisionDisponible && (
        <div className="field">
          <span className="field-label">Esperar mi respuesta tras el índice (min)</span>
          <input
            className="glass-input"
            type="number"
            min="1"
            aria-label="Esperar mi respuesta tras el índice (min)"
            value={esperaTxt}
            onChange={(e) => { setEsperaTxt(e.target.value); setEsperaMsg(null) }}
            onBlur={guardarEspera}
          />
          <span className="field-hint">
            Si hay fotos sin colocar, el proceso espera tu respuesta este tiempo sin actividad; después
            aplica solo las recomendaciones de confianza alta. Por defecto {ESPERA_REVISION_DEFECTO_MIN} min.
          </span>
          {esperaMsg && (
            <span className={`field-hint ${esperaMsg.ok ? 'hint-ok' : 'hint-warn'}`}>{esperaMsg.msg}</span>
          )}
        </div>
      )}

      <div className="field">
        <span className="field-label">Aceleración gráfica</span>
        <select
          className="glass-input"
          value={renderModo}
          disabled={!ready}
          onChange={(e) => cambiarRenderModo(e.target.value)}
        >
          <option value="auto">Automática (recomendado)</option>
          <option value="gpu">Siempre activada</option>
          <option value="software">Desactivada (si la ventana sale en negro)</option>
        </select>
        <span className="field-hint">
          {renderActiva === null
            ? 'Cargando…'
            : renderActiva
            ? 'Ahora mismo: acelerada'
            : 'Ahora mismo: por software'}
        </span>
        {renderSaved && (
          <span className={`field-hint ${renderSaved.ok ? 'hint-ok' : 'hint-warn'}`}>
            {renderSaved.msg}
          </span>
        )}
      </div>
    </div>
  )
}

// `UpdateModal` vive aquí, fuera de los returns de AppInterna (gate de entrada
// y app principal): una sola instancia que no se desmonta al entrar, así no
// pierde la descarga en curso ni duplica listeners de `atom:update`.
function App() {
  return (
    <>
      <AppInterna />
      <UpdateModal />
    </>
  )
}

export default App
