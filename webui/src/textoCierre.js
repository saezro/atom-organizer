// Texto del estado final cuando el run terminó con avisos o fallos. Puro: lo
// usa ProgressModal y se prueba aparte. El tiempo y la lista de CSV los añade el JSX.
const plural = (n, uno, varios) => (n === 1 ? uno : varios)

// `total` = nº real de entradas (el detalle llega truncado por el backend).
function cola(detalle, total) {
  if (!detalle || !detalle.length) return ''
  const primeros = detalle.slice(0, 3).join(' | ')
  const n = Math.max(Number(total) || 0, detalle.length)
  const resto = n > 3 ? ` (+${n - 3} más)` : ''
  return `: ${primeros}${resto}`
}

// Cabecera por CATEGORÍAS (no por líneas): «✖ N errores» si hay errores, si no «⚠ N tipos de aviso».
export function cabeceraAvisos(avisos) {
  const filas = avisos || []
  const nErr = filas.filter((a) => a.severidad === 'error').length
  const nAvi = filas.filter((a) => a.severidad === 'aviso').length
  if (nErr) return `✖ ${nErr} ${plural(nErr, 'error', 'errores')}`
  if (nAvi) return `⚠ ${nAvi} ${plural(nAvi, 'tipo de aviso', 'tipos de aviso')}`
  return ''
}

export function textoTerminadoConProblemas(finished) {
  // Prioridad: errores, después avisos. Con status `errors` o fallos contados, la cabecera es
  // SIEMPRE «✗ Terminado con N fallos», aunque las categorías visibles sean solo avisos.
  const nCatErr = (finished.avisos || []).filter((a) => a.severidad === 'error').length
  const hayFallos = finished.kind === 'errors' || (finished.errors || 0) > 0 || nCatErr > 0
  if (!hayFallos) {
    // Solo avisos: la cabecera cuenta categorías; el detalle va en el panel.
    const cab = cabeceraAvisos(finished.avisos)
    if (cab) return cab
  }
  if (!hayFallos && finished.kind === 'warning') {
    // `warnings` cuenta bloques de aviso del log; si llega el total del detalle, es el real.
    const n = finished.n_detalle_avisos || finished.warnings
    const cuenta = n ? `${n} ${plural(n, 'aviso', 'avisos')}` : 'avisos'
    return `⚠ Terminado con ${cuenta}${cola(finished.detalle_avisos, finished.n_detalle_avisos)}`
  }
  const n = finished.errors || nCatErr
  // Con categorías estructuradas el detalle va en el panel: no se repite aquí.
  const detalle = (finished.avisos || []).length ? '' : cola(finished.detalle_errores, finished.n_detalle_errores)
  return `✗ Terminado con ${n} ${plural(n, 'fallo', 'fallos')}${detalle}`
}

// Agrupa avisos casi idénticos (mismo texto salvo cifras) en `[{texto, veces}]`: la revisión del
// índice emitía un aviso por grupo de fotos y se pintaba un <p> amarillo por cada uno.
export function agruparAvisos(avisos) {
  const grupos = new Map()
  for (const a of avisos || []) {
    const clave = String(a).replace(/\d+/g, '#')
    const g = grupos.get(clave)
    if (g) g.veces += 1
    else grupos.set(clave, { texto: String(a), veces: 1 })
  }
  return [...grupos.values()]
}

// Incidencia `tiff_no_verticales` del apply: TIFF que no quedaron en vertical.
// `total` (opcional): nº real cuando la lista viene truncada.
export function textoTiffNoVerticales(rutas, total) {
  const mostradas = Array.isArray(rutas) ? rutas.length : 0
  if (!mostradas) return ''
  const n = Math.max(Number(total) || 0, mostradas)
  const cola = n > mostradas ? ` (mostrando ${mostradas})` : ''
  return `${n} TIFF no quedaron en vertical${cola}`
}
