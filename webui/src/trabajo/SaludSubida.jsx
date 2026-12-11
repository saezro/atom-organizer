import { ordenarPB } from './subidaMedicion'

// Semáforo de salud (cabecera del panel) y tabla de progreso por PB en vivo.
const nf = (n, d = 1) => Number(n).toLocaleString('es-ES', { minimumFractionDigits: d, maximumFractionDigits: d })
const NOMBRE = { verde: 'verde', ambar: 'ámbar', rojo: 'rojo' }

export function SemaforoSubida({ salud }) {
  if (!salud) return null
  return (
    <div className={`sub-semaforo sub-semaforo-${salud.nivel}`} role="status" aria-live="polite" data-testid="semaforo-subida" data-nivel={salud.nivel}>
      <i className="sub-semaforo-luz" aria-hidden="true" />
      <strong>{salud.titulo}</strong>
      <span className="sr-only"> (semáforo {NOMBRE[salud.nivel]})</span>
      <span className="sub-semaforo-motivo">{salud.motivo}</span>
    </div>
  )
}

// Nº de ficheros que NO están subidos de verdad en un PB (fallidas + no están en el bucket +
// otro tamaño + sin intentar). Es el número que acompaña a la ✗ roja.
export function problemasPB(g) {
  const n = (g.fallidas || 0) + (g.pendientes || 0) + (g.distintos || 0) + (g.sin_intentar || 0)
  return n === 0 && g.motivo_par ? 1 : n // falta un tipo (RGB/térmica) sin ficheros fallidos: 1 problema
}

// Marca de estado de un PB. ✓ SOLO con `estado === 'ok'` (verificado contra el bucket); nunca por
// `terminado` ni por haber transferido todo. ✗ rojo + número si falló; ámbar si no se pudo verificar.
export function MarcaPB({ g }) {
  if (g.estado === 'ok') return <span className="sub-pb-ok" title="Subido y verificado en el bucket" aria-label="subido y verificado"> ✓</span>
  if (g.estado === 'fallo') {
    const n = problemasPB(g)
    return <span className="sub-pb-fallo" title={g.motivo_par ? `${g.motivo_par}` : `${n} fichero(s) sin subir`} aria-label={`fallo: ${n} sin subir`}> ✗ {n}</span>
  }
  if (g.estado === 'sin_verificar') return <span className="sub-pb-ambar" title="No se pudo comprobar en el bucket" aria-label="sin verificar"> ?</span>
  return null
}

export function TablaPorPB({ porPb }) {
  const filas = ordenarPB(porPb)
  if (!filas.length) return null
  return (
    <table className="sub-tabla sub-por-pb" aria-label="Progreso por PB" data-testid="tabla-por-pb">
      <thead>
        <tr><th scope="col">PB</th><th scope="col">Progreso</th><th scope="col">Ficheros</th><th scope="col">Datos</th><th scope="col">Fallidas</th></tr>
      </thead>
      <tbody>
        {filas.map((g) => {
          const pct = g.bytes_total > 0 ? Math.min(100, (g.bytes_done / g.bytes_total) * 100)
            : g.ficheros_total > 0 ? Math.min(100, (g.ficheros_hechos / g.ficheros_total) * 100) : 0
          return (
            <tr key={g.pb} data-estado={g.estado || ''}>
              <th scope="row">{g.pb}<MarcaPB g={g} />{g.estado === 'fallo' && g.motivo_par && <span className="field-hint hint-warn"> {g.motivo_par}</span>}</th>
              <td><span className="sub-pb-barra" aria-hidden="true"><i style={{ width: `${pct}%` }} /></span></td>
              <td>{g.ficheros_hechos.toLocaleString('es-ES')} / {g.ficheros_total.toLocaleString('es-ES')}</td>
              <td>{nf(g.bytes_done / 1e9, 2)} / {nf(g.bytes_total / 1e9, 2)} GB</td>
              <td className={g.fallidas ? 'sub-aviso' : ''}>{g.fallidas || 0}</td>
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}
