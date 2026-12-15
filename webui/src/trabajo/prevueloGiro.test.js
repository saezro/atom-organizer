import { beforeEach, describe, expect, it, vi } from 'vitest'

const prevuelo = vi.hoisted(() => vi.fn())
vi.mock('../bridge', () => ({ api: { tiffPrevueloGiro: prevuelo } }))

import { decidirGiroTiff } from './prevueloGiro'

const base = { input_folder_2: '/x', rotate_90: true }

describe('decidirGiroTiff', () => {
  beforeEach(() => { prevuelo.mockReset() })

  it('180 no llama al prevuelo ni pregunta', async () => {
    const confirmar = vi.fn()
    const r = await decidirGiroTiff({ input_folder_2: '/x', rotate_180: true }, confirmar)
    expect(prevuelo).not.toHaveBeenCalled()
    expect(confirmar).not.toHaveBeenCalled()
    expect(r.forzar_giro).toBe(false)
  })

  it('sin verticales lanza directo sin modal', async () => {
    prevuelo.mockResolvedValue({ ok: true, aplica: true, total: 3, verticales: 0 })
    const confirmar = vi.fn()
    expect((await decidirGiroTiff(base, confirmar)).forzar_giro).toBe(false)
    expect(confirmar).not.toHaveBeenCalled()
  })

  it('mixtas: texto N de M y tres botones; elegir cada uno', async () => {
    prevuelo.mockResolvedValue({ ok: true, aplica: true, total: 10, verticales: 4 })
    const confirmar = vi.fn(async () => 'horizontales')
    expect((await decidirGiroTiff(base, confirmar)).forzar_giro).toBe(false)
    const [texto, opciones] = confirmar.mock.calls[0]
    expect(texto).toBe('4 de 10 TIFF ya están en vertical. Girarlas otra vez las dejaría horizontales.')
    expect(opciones.map((o) => o.texto)).toEqual([
      'Girar solo las horizontales (recomendado)', 'Girar todas igualmente', 'Cancelar'])
    confirmar.mockResolvedValue('todas')
    expect((await decidirGiroTiff(base, confirmar)).forzar_giro).toBe(true)
    confirmar.mockResolvedValue('cancelar')
    expect(await decidirGiroTiff(base, confirmar)).toBeNull()
  })

  it('todas verticales: el recomendado es Cancelar', async () => {
    prevuelo.mockResolvedValue({ ok: true, aplica: true, total: 2, verticales: 2 })
    const confirmar = vi.fn(async () => 'cancelar')
    await decidirGiroTiff(base, confirmar)
    const [texto, opciones] = confirmar.mock.calls[0]
    expect(texto).toMatch(/^2 de 2 TIFF ya están en vertical/)
    expect(opciones.find((o) => o.primario).texto).toBe('Cancelar')
  })

  it('fallo del prevuelo: muestra el error y permite seguir sin forzar', async () => {
    prevuelo.mockRejectedValue(new Error('boom'))
    const confirmar = vi.fn(async () => 'seguir')
    const r = await decidirGiroTiff(base, confirmar)
    expect(confirmar.mock.calls[0][0]).toMatch(/boom/)
    expect(r.forzar_giro).toBe(false)
    confirmar.mockResolvedValue('cancelar')
    expect(await decidirGiroTiff(base, confirmar)).toBeNull()
  })
})
