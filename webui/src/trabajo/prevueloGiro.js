// Prevuelo de «Girar TIFF» (tarea tif_rotating, giro 90/-90): avisa de TIFF que
// ya están verticales y deja decidir. Devuelve los params definitivos para
// lanzar (con `forzar_giro`) o null si el operador cancela. Nunca silencioso:
// si el prevuelo falla, el error se muestra y se pregunta si continuar.
import { api } from '../bridge'

export function giroDeParams(params) {
  if (params.rotate_90) return 90
  if (params.rotate_minus_90) return -90
  return null // 180 u otro: sin prevuelo
}

export async function decidirGiroTiff(params, confirmar) {
  const giro = giroDeParams(params)
  if (giro === null) return { ...params, forzar_giro: false }
  let r
  try {
    r = await api.tiffPrevueloGiro(params.input_folder_2, giro)
  } catch (e) {
    r = { ok: false, error: e?.message ? e.message : String(e) }
  }
  if (!r || r.ok === false) {
    const sigue = await confirmar(
      `No se pudo comprobar la orientación de las TIFF: ${r?.error || 'error desconocido'}.`,
      [
        { texto: 'Continuar sin forzar', valor: 'seguir', primario: true },
        { texto: 'Cancelar', valor: 'cancelar' },
      ]
    )
    return sigue === 'seguir' ? { ...params, forzar_giro: false } : null
  }
  if (!r.aplica || !(r.verticales > 0)) return { ...params, forzar_giro: false }
  const todas = r.verticales === r.total
  const texto = `${r.verticales} de ${r.total} TIFF ya están en vertical. Girarlas otra vez las dejaría horizontales.`
  const opciones = todas
    ? [
        { texto: 'Cancelar', valor: 'cancelar', primario: true },
        { texto: 'Girar todas igualmente', valor: 'todas' },
      ]
    : [
        { texto: 'Girar solo las horizontales (recomendado)', valor: 'horizontales', primario: true },
        { texto: 'Girar todas igualmente', valor: 'todas' },
        { texto: 'Cancelar', valor: 'cancelar' },
      ]
  const eleccion = await confirmar(texto, opciones)
  if (eleccion === 'horizontales') return { ...params, forzar_giro: false }
  if (eleccion === 'todas') return { ...params, forzar_giro: true }
  return null
}
