import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

import ProgressModal from './ProgressModal.jsx'

// Props mínimas comunes: solo se sobreescribe lo que cada test necesita.
function renderModal(props = {}) {
  return render(
    <ProgressModal
      plant="ALPHA"
      phases={[]}
      progress={0}
      stats={null}
      detail={[]}
      finished={null}
      recursosTotales={null}
      maquina={null}
      onClose={() => {}}
      {...props}
    />
  )
}

describe('ProgressModal — métricas de disco/CPU por fase', () => {
  it('fase con recursos muestra MB/s y CPU', () => {
    renderModal({
      phases: [
        {
          name: 'Copiando',
          status: 'done',
          duration: 12.4,
          errors: 0,
          recursos: { mb_leidos: 100, mb_escritos: 50, mb_por_segundo: 48, cpu_pct: 21, nucleos: 8, veredicto: null },
        },
      ],
    })

    expect(screen.getByText('48 MB/s · CPU 21%')).toBeTruthy()
  })

  it('fase sin recursos no pinta la línea y no revienta', () => {
    renderModal({
      phases: [
        { name: 'Copiando', status: 'done', duration: 12.4, errors: 0 },
      ],
    })

    expect(screen.queryByText(/MB\/s/)).toBeNull()
    expect(screen.getByText('Copiando')).toBeTruthy()
  })
})

describe('ProgressModal — veredicto de cuello de botella del run', () => {
  it('veredicto "disco" muestra el aviso de cuello de botella', () => {
    renderModal({
      finished: { ok: true },
      recursosTotales: {
        mb_leidos: 1200,
        mb_escritos: 3400,
        mb_por_segundo: 48,
        cpu_pct: 21,
        nucleos: 8,
        veredicto: 'disco',
      },
    })

    expect(screen.getByText('⚠ Cuello de botella: disco')).toBeTruthy()
  })

  it('veredicto null no pinta ninguna línea de veredicto', () => {
    renderModal({
      finished: { ok: true },
      recursosTotales: {
        mb_leidos: 1200,
        mb_escritos: 3400,
        mb_por_segundo: 48,
        cpu_pct: 21,
        nucleos: 8,
        veredicto: null,
      },
    })

    expect(screen.queryByText(/Cuello de botella/)).toBeNull()
  })
})

describe('ProgressModal — sonda inicial de la máquina', () => {
  it('pinta el texto de la sonda', () => {
    renderModal({
      maquina: {
        disco_origen: { tipo: 'HDD', modelo: 'X', unidad: 'C:' },
        disco_destino: { tipo: 'SSD', modelo: 'Y', unidad: 'D:' },
        mismo_disco: false,
        nucleos: 8,
        ram_total_gb: 16,
        ram_libre_gb: 4,
        cpu_ocupada_pct: 30,
        maquina_ocupada: false,
        texto: 'Origen HDD · Destino SSD · 8 núcleos',
      },
    })

    expect(screen.getByText('Origen HDD · Destino SSD · 8 núcleos')).toBeTruthy()
  })
})

describe('ProgressModal — veredicto EN VIVO', () => {
  it('veredicto "disco" en vivo muestra el aviso con cifras mientras el run no ha terminado', () => {
    renderModal({
      finished: null,
      stats: {
        recursos_vivo: {
          mb_por_segundo: 36.4,
          cpu_pct: 47,
          nucleos: 8,
          tipo_disco: 'HDD',
          veredicto: 'disco',
        },
      },
    })

    expect(
      screen.getByText('⚠ El disco es el cuello de botella — 36,4 MB/s (HDD)')
    ).toBeTruthy()
  })

  it('no aparece el aviso en vivo si recursos_vivo es null', () => {
    renderModal({
      finished: null,
      stats: { recursos_vivo: null },
    })

    expect(screen.queryByText(/cuello de botella/i)).toBeNull()
  })

  it('el resumen final sigue funcionando aunque haya recursos_vivo (run ya terminado)', () => {
    renderModal({
      finished: { ok: true },
      stats: {
        recursos_vivo: {
          mb_por_segundo: 36.4,
          cpu_pct: 47,
          nucleos: 8,
          tipo_disco: 'HDD',
          veredicto: 'disco',
        },
      },
      recursosTotales: {
        mb_leidos: 1200,
        mb_escritos: 3400,
        mb_por_segundo: 48,
        cpu_pct: 21,
        nucleos: 8,
        veredicto: 'disco',
      },
    })

    expect(screen.getByText('⚠ Cuello de botella: disco')).toBeTruthy()
    expect(screen.queryByText(/El disco es el cuello de botella/)).toBeNull()
  })
})

describe('ProgressModal — botón Cancelar', () => {
  it('pide confirmación propia, llama a onCancel y muestra Cancelando…', async () => {
    const onCancel = vi.fn().mockResolvedValue({ ok: true })
    const confirmar = vi.spyOn(window, 'confirm')
    renderModal({ onCancel })

    fireEvent.click(screen.getByRole('button', { name: 'Cancelar' }))
    expect(screen.getByText(/¿Cancelar el run\?/)).toBeTruthy()
    expect(onCancel).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Sí, cancelar' }))

    expect(confirmar).not.toHaveBeenCalled()
    await waitFor(() => expect(onCancel).toHaveBeenCalledOnce())
    expect(screen.getByRole('button', { name: 'Cancelando…' }).disabled).toBe(true)
    // El cierre en segundo plano sigue disponible.
    expect(screen.getByText('Cerrar (el proceso sigue en segundo plano)')).toBeTruthy()
    confirmar.mockRestore()
  })

  it('«No» vuelve atrás sin cancelar', () => {
    const onCancel = vi.fn()
    renderModal({ onCancel })

    fireEvent.click(screen.getByRole('button', { name: 'Cancelar' }))
    fireEvent.click(screen.getByRole('button', { name: 'No' }))

    expect(onCancel).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Cancelar' })).toBeTruthy()
  })

  it('terminado como cancelado: sin botón y con estado propio', () => {
    renderModal({
      onCancel: () => {},
      finished: { ok: true, cancelled: true, hechas: 3, total: 10, elapsed: 5 },
    })

    expect(screen.queryByRole('button', { name: 'Cancelar' })).toBeNull()
    expect(screen.getByText(/Cancelado por el usuario · 3\/10 imágenes organizadas/)).toBeTruthy()
  })
})

describe('ProgressModal — fallos por fase', () => {
  it('fase con errors>0 se pinta en rojo con badge "N fallos" y la lista', () => {
    const { container } = renderModal({
      phases: [
        { name: 'Imágenes RGB', status: 'error', duration: 3, errors: 341, nFallos: 341,
          csv: 'D:/out/LOGS/ERRORES_RGB.csv', rutas: ['a.jpg'] },
      ],
    })

    expect(screen.getByText('341 fallos')).toBeTruthy()
    expect(container.querySelector('.pm-phase.pm-error')).not.toBeNull()
    expect(container.querySelector('.pm-phase.pm-done')).toBeNull()
    expect(screen.getByText(/ERRORES_RGB\.csv/)).toBeTruthy()
  })

  it('resumen final con status errors va en rojo, nunca check verde', () => {
    const { container } = renderModal({
      finished: { ok: true, warn: true, fail: true, kind: 'errors', errors: 689, elapsed: 5 },
    })

    expect(container.querySelector('.pm-status.err')).not.toBeNull()
    expect(container.querySelector('.pm-status.ok')).toBeNull()
    expect(screen.getByText(/689 fallos/)).toBeTruthy()
  })

  it('errors con detalle muestra el resumen real de coherencia', () => {
    renderModal({
      finished: { ok: true, warn: true, fail: true, kind: 'errors', errors: 1, elapsed: 5,
        detalle_errores: ['Incoherente PB1_V1: T 81, tiff 81, meta 79, location 79 (meta != T)'] },
    })
    expect(screen.getByText(/Incoherente PB1_V1: T 81/)).toBeTruthy()
  })

  it('warning ya no muestra el texto fijo de SIN_ORDENAR', () => {
    const { container } = renderModal({
      finished: { ok: true, warn: true, kind: 'warning', warnings: 1, elapsed: 5, detalle_avisos: [] },
    })
    expect(container.querySelector('.pm-status.warn')).not.toBeNull()
    expect(container.textContent).not.toMatch(/SIN_ORDENAR/)
  })

  it('tiff_no_verticales: mensaje con el nº y lista desplegable de rutas', () => {
    const { container } = renderModal({
      finished: { ok: true, warn: true, kind: 'warning', warnings: 0, elapsed: 5,
        tiff_no_verticales: ['/o/a.tiff (640x512)', '/o/b.tiff (640x512)'] },
    })
    expect(screen.getByText(/2 TIFF no quedaron en vertical/)).toBeTruthy()
    const det = container.querySelector('details.pm-tiff-no-verticales')
    expect(det).not.toBeNull()
    expect(det.textContent).toMatch(/b\.tiff/)
  })

  it('tiff_no_verticales truncada: muestra el total y cuántas se ven', () => {
    renderModal({
      finished: { ok: true, warn: true, kind: 'warning', warnings: 0, elapsed: 5,
        tiff_no_verticales: ['/o/a.tiff (640x512)'], tiff_no_verticales_total: 450 },
    })
    expect(screen.getByText(/450 TIFF no quedaron en vertical \(mostrando 1\)/)).toBeTruthy()
  })

  it('sin tiff_no_verticales no pinta el bloque', () => {
    const { container } = renderModal({ finished: { ok: true, elapsed: 5, tiff_no_verticales: [] } })
    expect(container.querySelector('.pm-tiff-no-verticales')).toBeNull()
  })
})

describe('ProgressModal — avisos por categoría', () => {
  const avisos = [
    { codigo: 'sin_fichero_destino', severidad: 'error', n: 500, ejemplos: ['/o/a.jpg'], etiqueta: 'imágenes sin fichero en destino', accion: 'Relanza.' },
    { codigo: 'dias_sin_estadillo', severidad: 'aviso', n: 30, ejemplos: ['2026-01-02 (30 fotos)'], etiqueta: 'imágenes en días sin estadillo', accion: 'Añade el estadillo.' },
  ]

  it('cabecera cuenta categorías (no líneas) y el panel pinta una fila por categoría', () => {
    renderModal({
      finished: { ok: true, fail: true, warn: true, kind: 'errors', errors: 1, avisos, avisosCsv: '/o/LOGS/AVISOS_1.csv',
                  detalle_errores: ['x', 'y', 'z'], n_detalle_errores: 500 },
    })
    expect(screen.getByText(/^✗ Terminado con 1 fallo/)).toBeTruthy()  // errores antes que avisos
    expect(screen.queryByText(/\+\d+ más/)).toBeNull()
    expect(screen.getAllByTestId(/^aviso-/)).toHaveLength(2)
    expect(screen.getByTestId('avisos-csv').textContent).toContain('AVISOS_1.csv')
  })

  it('solo avisos: «⚠ N tipos de aviso»', () => {
    renderModal({ finished: { ok: true, warn: true, kind: 'warning', warnings: 1, avisos: [avisos[1]] } })
    expect(screen.getAllByText(/⚠ 1 tipo de aviso/).length).toBeGreaterThan(0)
  })
})
