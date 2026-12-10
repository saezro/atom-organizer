import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import CalendarioHoras from './CalendarioHoras.jsx'
import FotosLibres from './FotosLibres.jsx'
import { agruparAvisos } from './textoCierre.js'
import { textoConfianza, etiquetaVuelo, tramosLibres, vueloQueContiene } from './calendarioHoras.js'

const distanciaTexto = (s) => (s == null ? '' : s < 120 ? `a ${s} s` : `a ${Math.round(s / 60)} min`)
const MAX_AVISOS_VISIBLES = 3
const mmss = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`

const pendientes0 = (rs) => rs.filter((r) => !r.aplicada)

function ChipRecomendacion({ r }) {
  const destino = r.pb == null ? 'sin destino' : `→ PB${r.pb}/V${r.vuelo}`
  const partes = [destino, distanciaTexto(r.distancia_s), textoConfianza(r.confianza)].filter(Boolean)
  return (
    <li className={`ri-rec ri-conf-${r.confianza}`} data-testid={`ri-rec-${r.id}`}>
      <span className="ri-chip">{partes.join(' · ')}</span>
      <span className="ri-rec-n">{r.n_fotos} fotos</span>
      <span className="ri-rec-exp">{r.explicacion}</span>
      {r.aplicada ? <span className="ri-chip ri-chip-auto">aplicado automáticamente</span> : null}
    </li>
  )
}

// Cuenta atrás aislada: solo este componente se re-renderiza cada segundo, no el modal.
const ahoraReal = () => Date.now()

function CuentaAtras({ deadlineEpoch, ahora }) {
  const [t, setT] = useState(() => ahora())
  useEffect(() => {
    const id = setInterval(() => setT(ahora()), 1000)
    return () => clearInterval(id)
  }, [ahora])
  return mmss(Math.max(0, Math.round((deadlineEpoch - t) / 1000)))
}

export default function RevisionIndiceModal({ modelo, api, ahora = ahoraReal }) {
  const [seleccion, setSeleccion] = useState(null)
  const [fila, setFila] = useState('')
  const [error, setError] = useState(null)
  const [ocupado, setOcupado] = useState(false)

  const { vuelos, libres, recomendaciones, espera } = modelo
  const tramos = useMemo(() => tramosLibres(libres), [libres])
  const enVuelo = useMemo(() => tramos.filter((t) => vueloQueContiene(t, vuelos)), [tramos, vuelos])
  const tramo = tramos.find((t) => t.id === seleccion) ?? null
  const recTramo = tramo ? pendientes0(recomendaciones).find((r) => r.grupo_id === tramo.grupo_id) : null
  const pendientes = recomendaciones.filter((r) => !r.aplicada)
  const altas = pendientes.filter((r) => r.confianza === 'alta')
  const aplicadas = recomendaciones.filter((r) => r.aplicada)
  const sinAplicar = recomendaciones.filter((r) => !r.aplicada)

  const ejecutar = async (llamada) => {
    setOcupado(true)
    setError(null)
    try {
      api.latido()
      const res = await llamada()
      if (!res?.ok) setError(res?.error || 'error desconocido')
      return res
    } finally {
      setOcupado(false)
    }
  }
  // `api` llega nueva en cada render del padre: se lee por ref para que alSeleccionar sea estable (memo del calendario).
  const apiRef = useRef(api)
  useEffect(() => { apiRef.current = api })
  const alSeleccionar = useCallback((id) => { apiRef.current.latido(); setSeleccion(id) }, [])

  const esperando = espera?.estado === 'esperando' && espera.deadline_epoch != null
  const desatendida = espera?.estado === 'desatendida'
  // Sin dato de la espera no se inventa un número (antes: 30 por defecto).
  const minutos = espera?.espera_min ?? null
  const sinPendientes = !libres.length && !recomendaciones.length

  return (
    <div className="pm-overlay ri-overlay ri-overlay-full" role="dialog" aria-modal="true" aria-label="Revisión del índice">
      <div className="pm-card ri-card">
        <h2 className="pm-title">Revisión del índice: fotos sin colocar</h2>
        {esperando ? (
          <p className="pm-status warn ri-espera" role="status" data-testid="ri-cuenta-atras">
            Se continuará solo en <CuentaAtras deadlineEpoch={espera.deadline_epoch} ahora={ahora} /> si no tocas nada.
          </p>
        ) : null}
        {desatendida ? (
          <p className="pm-status warn ri-aviso" role="alert" data-testid="ri-desatendida">
            Sin respuesta{minutos != null ? ` en ${Number(minutos.toFixed(2))} min` : ' durante la espera'}: aplicada {aplicadas.length} {aplicadas.length === 1 ? 'recomendación' : 'recomendaciones'} de confianza alta; {sinAplicar.length} quedan en SIN_ORDENAR.
          </p>
        ) : null}
        {enVuelo.length ? (
          <p className="pm-status err" role="alert" data-testid="ri-aviso-en-vuelo">
            AVISO: {enVuelo.length} {enVuelo.length === 1 ? 'tramo de fotos sin colocar cae' : 'tramos de fotos sin colocar caen'} dentro de la franja de un vuelo del estadillo; revisa las horas de cámara.
          </p>
        ) : null}
        {(() => {
          // Agrupados (texto igual salvo cifras) y con tope: el resto, plegado.
          const grupos = agruparAvisos(modelo.avisos ?? [])
          const visibles = grupos.slice(0, MAX_AVISOS_VISIBLES)
          const resto = grupos.slice(MAX_AVISOS_VISIBLES)
          return (
            <>
              {visibles.map((g, i) => (
                <p key={i} className="pm-status warn ri-aviso" role="alert" data-testid="ri-aviso-dato">
                  AVISO: {g.texto}{g.veces > 1 ? ` (×${g.veces})` : ''}
                </p>
              ))}
              {resto.length > 0 && (
                <details className="ri-avisos-mas" data-testid="ri-avisos-mas">
                  <summary>+{resto.length} {resto.length === 1 ? 'tipo de aviso más' : 'tipos de aviso más'}</summary>
                  {resto.map((g, i) => (
                    <p key={i} className="pm-status warn ri-aviso" data-testid="ri-aviso-dato-extra">
                      AVISO: {g.texto}{g.veces > 1 ? ` (×${g.veces})` : ''}
                    </p>
                  ))}
                </details>
              )}
            </>
          )
        })()}
        {error ? <p className="pm-status err" role="alert">✗ {error}</p> : null}

        {sinPendientes ? (
          <p className="pm-status warn ri-vacio" role="status" data-testid="ri-vacio">No quedan fotos sin colocar ni recomendaciones.</p>
        ) : null}
        {(
          <>
            {recomendaciones.length ? <ul className="ri-recs">{recomendaciones.map((r) => <ChipRecomendacion key={r.id} r={r} />)}</ul> : null}
            <CalendarioHoras vuelos={vuelos} tramos={tramos} seleccion={seleccion} onSeleccion={alSeleccionar} />
            <FotosLibres tramos={tramos} seleccion={seleccion} onSeleccion={alSeleccionar} />
            <div className="ri-meter">
              <select className="sc-select" aria-label="Vuelo destino" value={fila} onChange={(e) => { api.latido(); setFila(e.target.value) }}>
                <option value="">Elige vuelo…</option>
                {vuelos.map((v) => <option key={v.fila} value={v.fila}>{`Fila ${v.fila} · ${etiquetaVuelo(v)}${v.generales ? ' · fotos generales' : ''}`}</option>)}
                <option value="sin_ordenar">Dejar en SIN_ORDENAR (sin vuelo)</option>
              </select>
              <button type="button" className="btn-ghost" disabled={ocupado || !tramo || fila === ''}
                      onClick={() => ejecutar(() => api.asignar(tramo.claves, fila === 'sin_ordenar' ? null : Number(fila)))}>
                Meter tramo en vuelo
              </button>
              {recTramo ? (
                <button type="button" className="btn-ghost" disabled={ocupado} onClick={() => ejecutar(() => api.aceptar([recTramo.id]))}>
                  Aceptar recomendación del tramo
                </button>
              ) : null}
            </div>
          </>
        )}
        <div className="pm-actions ri-acciones">
          <button type="button" className="btn-ghost" disabled={ocupado || !altas.length}
                  onClick={() => ejecutar(() => api.aceptar(altas.map((r) => r.id)))}>
            Aceptar las de alta confianza
          </button>
          <button type="button" className="btn-run" disabled={ocupado} onClick={() => ejecutar(() => api.continuar('tal_cual'))}>Continuar</button>
          <button type="button" className="btn-ghost ri-cancelar" disabled={ocupado} onClick={() => ejecutar(() => api.cancelar())}>Cancelar run</button>
        </div>
      </div>
    </div>
  )
}
