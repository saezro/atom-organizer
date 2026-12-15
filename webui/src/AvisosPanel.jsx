import { cabeceraAvisos } from './textoCierre.js'

// Panel «Avisos del organizado»: UNA fila por categoría (no por línea), «N <qué>» + la acción
// que debe hacer el operario. El desplegable trae hasta 10 ejemplos y la ruta del CSV con el
// detalle completo. Color por severidad: error (rojo) / aviso (ámbar). `info` no llega aquí.
const ICONO = { error: '✖', aviso: '⚠' }

export default function AvisosPanel({ avisos, csv = null, csvError = null }) {
  const filas = (avisos || []).filter((a) => a && (a.severidad === 'error' || a.severidad === 'aviso'))
  if (!filas.length) return null
  const cabecera = cabeceraAvisos(filas)
  const hayError = filas.some((a) => a.severidad === 'error')
  return (
    <section className="pm-avisos" aria-label="Avisos del organizado" data-testid="avisos-panel">
      <h3 className={'pm-avisos-cab ' + (hayError ? 'err' : 'warn')} data-testid="avisos-cabecera">
        Avisos del organizado: {cabecera}
      </h3>
      <ul className="pm-avisos-lista">
        {filas.map((a) => (
          <li key={a.codigo} className={'pm-aviso sev-' + a.severidad} data-testid={'aviso-' + a.codigo}>
            <details>
              <summary>
                <span aria-hidden="true">{ICONO[a.severidad]}</span>{' '}
                <strong>{a.n}</strong> {a.etiqueta}
                {a.accion ? <span className="pm-aviso-accion"> · {a.accion}</span> : null}
              </summary>
              {a.ejemplos && a.ejemplos.length > 0 && (
                <ul className="pm-aviso-ejemplos">
                  {a.ejemplos.slice(0, 10).map((e, i) => (
                    <li key={i}>{e}</li>
                  ))}
                  {a.n > Math.min(a.ejemplos.length, 10) && (
                    <li className="pm-aviso-mas">… hay más: ver el CSV</li>
                  )}
                </ul>
              )}
            </details>
          </li>
        ))}
      </ul>
      {csv && <p className="pm-avisos-csv" data-testid="avisos-csv">Detalle completo: {csv}</p>}
      {csvError && <p className="pm-status err">No se pudo escribir el CSV de avisos: {csvError}</p>}
    </section>
  )
}
