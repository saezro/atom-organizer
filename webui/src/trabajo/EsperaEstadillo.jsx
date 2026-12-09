import { useEffect, useRef, useState } from 'react'
import { api } from '../bridge'

const INTERVALO_POLL_MS = 2000
const INTERVALO_RELOJ_MS = 1000
// El backend puede no mandar caducidad (`caduca_en`/`segundos_restantes`):
// 10 min es el plazo por defecto que se cuenta en el propio cliente, igual
// que documenta el pedido.
const ESPERA_LOCAL_MS = 10 * 60 * 1000
// Cuánto se ve el check verde de «Estadillo recibido» (con el resumen, si lo
// trae el backend) antes de seguir automáticamente por el camino de
// validación de siempre. El botón «Empezar» salta esta espera a mano.
const RETRASO_RECIBIDO_MS = 2500

// Etiqueta de cada IP según su interfaz: `169.254.77.1` es la IP fija del
// modo «cable directo» (link-local, sin router de por medio) y manda sobre
// cualquier otra regla; `eth*` es un cable normal contra un router; `wlan*`
// es wifi — tanto conectado a una red ajena como emitiendo el hotspot de
// configuración (`nmcli device wifi hotspot ifname wlan0`, app_webview.py
// ~L2876): la propia Pi NO usa una interfaz `ap0` separada, así que no hay
// forma de distinguir «Wifi del Organizer» de un wifi normal por el nombre
// de interfaz — se etiquetan igual, «Wifi».
function etiquetaInterfaz(interfaz, ip) {
  if (ip === '169.254.77.1') return 'Cable directo'
  if (/^eth/i.test(interfaz || '')) return 'Cable'
  if (/^(wlan|ap)/i.test(interfaz || '')) return 'Wifi'
  return null
}

function formatearHora(iso) {
  if (!iso) return null
  try {
    const d = new Date(iso)
    if (Number.isNaN(d.getTime())) return null
    return d.toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit' })
  } catch {
    return null
  }
}

// Hora con segundos (HH:MM:SS), para el registro de actividad: a diferencia
// del rango de fotos, aquí sí importa el segundo exacto de cada evento.
function formatearHoraSegundos(iso) {
  if (!iso) return null
  try {
    const d = new Date(iso)
    if (Number.isNaN(d.getTime())) return null
    return d.toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
  } catch {
    return null
  }
}

// `12345 ms` -> `"mm:ss"`. Nunca negativo: por debajo de 0 se enseña 00:00
// (el estado pasa a "caducado" antes de que importe).
function mmss(ms) {
  const total = Math.max(0, Math.round(ms / 1000))
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

// Check verde de "recibido".
function IconoCheck() {
  return (
    <svg viewBox="0 0 24 24" width="2.5rem" height="2.5rem" fill="none" stroke="currentColor"
         strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="12" cy="12" r="9.5" />
      <path d="M7.5 12.5l3 3 6-6.5" />
    </svg>
  )
}

// Aviso de "caducado"/"rechazado".
function IconoAlerta() {
  return (
    <svg viewBox="0 0 24 24" width="2.5rem" height="2.5rem" fill="none" stroke="currentColor"
         strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M12 2.5L23 21H1z" />
      <path d="M12 9.5v5" />
      <circle cx="12" cy="17.5" r="0.5" fill="currentColor" />
    </svg>
  )
}

// Spinner de "recibiendo" (llegando datos, aún sin validar).
function IconoSpinner() {
  return (
    <svg className="espera-spinner" viewBox="0 0 24 24" width="2.5rem" height="2.5rem" fill="none"
         stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" aria-hidden="true">
      <path d="M12 3a9 9 0 1 1-9 9" />
    </svg>
  )
}

// Enchufe/portátil conectado (sin datos todavía).
function IconoEnlace() {
  return (
    <svg viewBox="0 0 24 24" width="2.5rem" height="2.5rem" fill="none" stroke="currentColor"
         strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M8 12a4 4 0 0 1 4-4h1" />
      <path d="M16 12a4 4 0 0 1-4 4h-1" />
      <path d="M14 5l2 2-2 2" />
      <path d="M10 15l-2 2 2 2" />
    </svg>
  )
}

// Deriva la fase visible a partir de `estado`. El backend manda ya `fase`
// ('inactivo'|'esperando'|'conectado'|'recibiendo'|'recibido_ok'|'rechazado'
// |'caducado'), pero mientras no lo haga (o en respuestas viejas) se deriva
// del resto de campos, que sí existían antes: eso es lo único que garantiza
// que la pantalla nunca se quede sin decir qué está pasando.
function derivarFase(estado, caducadoLocal) {
  if (!estado) return 'esperando'
  if (typeof estado.fase === 'string' && estado.fase) return estado.fase
  if (estado.recibido) return 'recibido_ok'
  if (estado.caducado === true || caducadoLocal) return 'caducado'
  return 'esperando'
}

// Pantalla de espera del estadillo enviado desde el portátil (misma red
// local, `organizer.local`): alternativa a elegirlo a mano en `EstadilloField`
// mientras `PasoEstadillo` está en modo «Recibir del portátil». Solo se
// encarga de esperar y avisar con `onRecibido(rutas)`: de ahí en adelante
// sigue exactamente el mismo camino de validación que un CSV elegido a mano
// (`comprobarEstadillo`, en `PasoEstadillo`).
//
// Siempre dice, grande y a un vistazo, qué está pasando (pedido de Rodrigo:
// pantalla de kiosco vista a distancia): una cabecera de color por `fase` y,
// debajo, un registro con los últimos eventos que manda el backend.
export default function EsperaEstadillo({ carpeta, inspeccion, disabled, onRecibido, onCancelar }) {
  const [estado, setEstado] = useState(null) // null mientras arranca
  const [error, setError] = useState(null)
  const [ahora, setAhora] = useState(() => Date.now())
  // Cambia de valor para relanzar el efecto de abajo (reintentar tras
  // caducar): no puede ser el mismo `useEffect` reactivo a `estado`, porque
  // eso lo dispararía la propia respuesta del poll.
  const [intento, setIntento] = useState(0)
  // Evita el doble aviso/doble cancelación: al recibirse el estadillo se
  // sigue viendo el check un rato (RETRASO_RECIBIDO_MS) antes de avisar al
  // padre, y sin este guard el cleanup del efecto (que corre en cuanto el
  // padre desmonta, en el mismo tick del aviso) llamaría a
  // `estadillo_espera_cancelar` justo después de que ya hubiera llegado.
  const resueltoRef = useRef(false)
  // Rutas del último "recibido" y el temporizador que las dispara: el botón
  // «Empezar» necesita poder saltarse la espera y cancelar ese temporizador
  // para no avisar dos veces al padre.
  const rutasRef = useRef([])
  const timeoutRecibidoRef = useRef(null)
  // Ancla del contador local: se fija al arrancar (o reintentar) y, si el
  // backend informa `segundos_restantes` en vez de `caduca_en`, se realinea
  // con cada respuesta para no acumular deriva de los propios `setTimeout`.
  const finLocalRef = useRef(null)

  useEffect(() => {
    let vivo = true
    let idPoll = null
    resueltoRef.current = false
    finLocalRef.current = Date.now() + ESPERA_LOCAL_MS
    setEstado(null)
    setError(null)
    ;(async () => {
      try {
        await api.estadilloEsperaIniciar(carpeta, inspeccion)
      } catch (e) {
        if (vivo) setError(String(e))
        return
      }
      if (!vivo) return
      const consultar = async () => {
        try {
          const r = await api.estadilloEsperaEstado()
          if (!vivo) return
          setEstado(r)
          if (typeof r?.segundos_restantes === 'number' && !r?.caduca_en) {
            finLocalRef.current = Date.now() + r.segundos_restantes * 1000
          }
          if (r?.recibido && !resueltoRef.current) {
            resueltoRef.current = true
            rutasRef.current = r.rutas || []
            if (idPoll) {
              clearInterval(idPoll)
              idPoll = null
            }
            timeoutRecibidoRef.current = setTimeout(() => {
              timeoutRecibidoRef.current = null
              if (vivo) onRecibido(rutasRef.current)
            }, RETRASO_RECIBIDO_MS)
          }
        } catch (e) {
          if (vivo) setError(String(e))
        }
      }
      consultar()
      idPoll = setInterval(consultar, INTERVALO_POLL_MS)
    })()
    return () => {
      vivo = false
      if (idPoll) clearInterval(idPoll)
      if (timeoutRecibidoRef.current) {
        clearTimeout(timeoutRecibidoRef.current)
        timeoutRecibidoRef.current = null
      }
      if (!resueltoRef.current) {
        // Fire-and-forget: si el bridge falla al cancelar no hay nada más
        // que hacer desde una pantalla que ya se está desmontando.
        api.estadilloEsperaCancelar().catch(() => {})
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [intento])

  // Reloj de la cuenta atrás: independiente del poll (cada 2 s bastaría para
  // el dato, pero el mm:ss se vería a saltos).
  useEffect(() => {
    const id = setInterval(() => setAhora(Date.now()), INTERVALO_RELOJ_MS)
    return () => clearInterval(id)
  }, [])

  function cancelar() {
    resueltoRef.current = true
    api.estadilloEsperaCancelar().catch(() => {})
    onCancelar()
  }

  function reintentar() {
    setIntento((n) => n + 1)
  }

  // Botón «Empezar» del estado recibido_ok: no hace falta esperar el retraso
  // automático si el operador ya vio el resumen y quiere seguir.
  function empezarAhora() {
    if (timeoutRecibidoRef.current) {
      clearTimeout(timeoutRecibidoRef.current)
      timeoutRecibidoRef.current = null
    }
    onRecibido(rutasRef.current)
  }

  const msRestantes = estado?.caduca_en
    ? new Date(estado.caduca_en).getTime() - ahora
    : finLocalRef.current != null
      ? finLocalRef.current - ahora
      : null
  const caducadoLocal = msRestantes != null && msRestantes <= 0
  const fase = derivarFase(estado, caducadoLocal)

  const fotos = estado?.fotos
  const rango =
    fotos && !fotos.calculando && fotos.primera && fotos.ultima
      ? `${formatearHora(fotos.primera)}–${formatearHora(fotos.ultima)}`
      : null
  const etiquetaInspeccion = inspeccion?.etiqueta || inspeccion?.prefijo || null
  // La Pi redirige 80→8765 (`atom_core/red_info.py`, `PUERTO_PUBLICO`): la
  // dirección que se sugiere es la del puerto público, SIN puerto salvo que
  // el backend informe uno distinto del 80 (o de ninguno).
  const puertoRed = estado?.red?.puerto
  const sufijoPuerto = puertoRed && puertoRed !== 80 ? `:${puertoRed}` : ''
  const direccionesIp = (estado?.red?.ips || [])
    .filter((d) => d.ip)
    .map((d) => ({ ip: d.ip, etiqueta: etiquetaInterfaz(d.interfaz, d.ip) }))

  // Resumen del estadillo ya recibido (piloto/dron/nº vuelos): mismo `info`
  // que `estadillosDetectar`/`read_estadillo_info` (fechas, pilotos, drones,
  // num_vuelos), con `resumen.num_vuelos` como respaldo si el backend nuevo
  // manda ese campo en su lugar. Fail-open: si no llega nada de esto,
  // simplemente no se enseña; el check y el aviso siguen valiendo por sí
  // solos.
  const info = estado?.info || null
  const pilotos = (info?.pilotos || []).filter(Boolean)
  const drones = (info?.drones || []).filter(Boolean)
  const numVuelos = typeof info?.num_vuelos === 'number' ? info.num_vuelos : estado?.resumen?.num_vuelos
  const errores = estado?.errores || []
  const eventos = estado?.eventos || []
  const ultimoContacto = estado?.ultimo_contacto || null

  return (
    <div className={`espera-estadillo espera-estadillo-${fase}`} data-testid="espera-estadillo" data-fase={fase}>
      {fase === 'esperando' && (
        <>
          <div className="espera-radar" aria-hidden="true">
            <span className="espera-radar-anillo" />
            <span className="espera-radar-punto" />
          </div>
          <span className="espera-titulo">Esperando estadillo del portátil</span>
          <span className="espera-mono espera-contador">{mmss(msRestantes ?? ESPERA_LOCAL_MS)}</span>
          <div className="espera-direcciones">
            <span className="field-hint">Para conectar:</span>
            <span className="espera-mono espera-direccion">
              http://{estado?.red?.hostname || 'organizer.local'}{sufijoPuerto}
            </span>
            {direccionesIp.map((d) => (
              <span key={d.ip} className="espera-mono espera-direccion">
                http://{d.ip}
                {sufijoPuerto}
                {d.etiqueta ? ` (${d.etiqueta})` : ''}
              </span>
            ))}
          </div>
          {etiquetaInspeccion && <span className="field-hint">{etiquetaInspeccion}</span>}
          {fotos && (
            <span className="field-hint espera-mono">
              {fotos.total ?? 0} foto{fotos.total === 1 ? '' : 's'}
              {fotos.calculando ? ' · calculando…' : rango ? ` · ${rango}` : ''}
            </span>
          )}
          {errores.length > 0 && (
            <div role="alert" className="field-hint hint-warn espera-errores">
              {errores.map((e, i) => (
                <div key={i}>{e}</div>
              ))}
              <div>El portátil puede reenviarlo; se sigue esperando.</div>
            </div>
          )}
          {error && (
            <span role="alert" className="field-hint hint-warn">
              {error}
            </span>
          )}
          <button type="button" className="btn-ghost btn-espera-cancelar" disabled={disabled} onClick={cancelar}>
            Cancelar
          </button>
        </>
      )}

      {fase === 'conectado' && (
        <>
          <IconoEnlace />
          <span className="espera-titulo">
            Portátil conectado{ultimoContacto?.ip ? ` · ${ultimoContacto.ip}` : ''}
          </span>
          <span className="field-hint">Esperando el estadillo…</span>
          <button type="button" className="btn-ghost btn-espera-cancelar" disabled={disabled} onClick={cancelar}>
            Cancelar
          </button>
        </>
      )}

      {fase === 'recibiendo' && (
        <>
          <IconoSpinner />
          <span className="espera-titulo">Recibiendo estadillo…</span>
          {ultimoContacto?.ip && <span className="field-hint">{ultimoContacto.ip}</span>}
        </>
      )}

      {fase === 'recibido_ok' && (
        <>
          <IconoCheck />
          <span className="espera-titulo">
            Estadillo recibido{typeof numVuelos === 'number' ? ` · ${numVuelos} vuelo${numVuelos === 1 ? '' : 's'}` : ''}
          </span>
          {(pilotos.length > 0 || drones.length > 0) && (
            <dl className="espera-recibido-detalle">
              {pilotos.length > 0 && (
                <>
                  <dt>{pilotos.length === 1 ? 'Piloto' : 'Pilotos'}</dt>
                  <dd>{pilotos.join(', ')}</dd>
                </>
              )}
              {drones.length > 0 && (
                <>
                  <dt>{drones.length === 1 ? 'Dron' : 'Drones'}</dt>
                  <dd>{drones.join(', ')}</dd>
                </>
              )}
            </dl>
          )}
          <button type="button" className="btn-run btn-espera-empezar" disabled={disabled} onClick={empezarAhora}>
            Empezar
          </button>
        </>
      )}

      {fase === 'rechazado' && (
        <>
          <IconoAlerta />
          <span className="espera-titulo">Estadillo rechazado</span>
          {errores.length > 0 && (
            <div role="alert" className="field-hint hint-warn espera-errores">
              {errores.map((e, i) => (
                <div key={i}>{e}</div>
              ))}
            </div>
          )}
          <span className="field-hint">El portátil puede reenviarlo; se sigue esperando.</span>
          <button type="button" className="btn-ghost btn-espera-cancelar" disabled={disabled} onClick={cancelar}>
            Cancelar
          </button>
        </>
      )}

      {fase === 'caducado' && (
        <>
          <IconoAlerta />
          <span className="espera-titulo">Tiempo de espera agotado</span>
          <div className="espera-acciones">
            <button type="button" className="btn-run" disabled={disabled} onClick={reintentar}>
              Volver a esperar
            </button>
            <button type="button" className="btn-ghost" disabled={disabled} onClick={cancelar}>
              Cancelar
            </button>
          </div>
        </>
      )}

      {fase === 'inactivo' && (
        <>
          <span className="espera-titulo">Sin actividad</span>
          <button type="button" className="btn-ghost btn-espera-cancelar" disabled={disabled} onClick={cancelar}>
            Cancelar
          </button>
        </>
      )}

      {eventos.length > 0 && (
        <div className="espera-registro" data-testid="espera-registro">
          <span className="espera-registro-titulo">Actividad</span>
          <ul>
            {eventos
              .slice()
              .reverse()
              .map((ev, i) => (
                <li key={i} className="espera-registro-linea">
                  <span className="espera-mono">{formatearHoraSegundos(ev.cuando) || '--:--:--'}</span>
                  {ev.ip && <span className="espera-mono">{ev.ip}</span>}
                  <span>{ev.detalle ? `${ev.tipo} · ${ev.detalle}` : ev.tipo}</span>
                </li>
              ))}
          </ul>
        </div>
      )}
    </div>
  )
}
