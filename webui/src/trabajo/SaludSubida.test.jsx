import { describe, it, expect } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { SemaforoSubida, TablaPorPB } from './SaludSubida'
import { textoListado } from './ProgresoSubida'

describe('TablaPorPB', () => {
  const por = [
    { pb: 'General', ficheros_hechos: 1, ficheros_total: 1, bytes_done: 5, bytes_total: 5, fallidas: 0, estado: 'ok' },
    { pb: 'PB10', ficheros_hechos: 2, ficheros_total: 4, bytes_done: 1e9, bytes_total: 2e9, fallidas: 1, pendientes: 1, estado: 'fallo' },
    { pb: 'PB2', ficheros_hechos: 3, ficheros_total: 3, bytes_done: 3e9, bytes_total: 3e9, fallidas: 0, estado: 'ok' },
    { pb: 'PB4', ficheros_hechos: 3, ficheros_total: 3, bytes_done: 3e9, bytes_total: 3e9, fallidas: 0, estado: 'sin_verificar' },
  ]
  const cabecera = (f) => within(f).getAllByRole('rowheader')[0].textContent.trim()

  it('ordena PB numérico; ✓ solo en ok, ✗ rojo con el número en fallo, ámbar sin verificar', () => {
    render(<TablaPorPB porPb={por} />)
    const filas = within(screen.getByTestId('tabla-por-pb')).getAllByRole('row').slice(1)
    expect(filas.map(cabecera)).toEqual(['PB2 ✓', 'PB4 ?', 'PB10 ✗ 2', 'General ✓'])
    expect(filas[2].querySelector('.sub-pb-fallo')).toBeTruthy()
    expect(filas[1].querySelector('.sub-pb-ambar')).toBeTruthy()
    expect(filas[2].textContent).toContain('2 / 4')
    expect(filas[2].textContent).toContain('1,00 / 2,00 GB')
  })

  it('nunca pone ✓ por `terminado` ni sin verificar contra el bucket', () => {
    render(<TablaPorPB porPb={[
      { pb: 'PB1', ficheros_hechos: 2, ficheros_total: 2, bytes_done: 1, bytes_total: 1, fallidas: 0, terminado: true },
      { pb: 'PB2', ficheros_hechos: 2, ficheros_total: 2, bytes_done: 1, bytes_total: 1, fallidas: 0, estado: 'en_curso' },
    ]} />)
    expect(screen.queryByLabelText('subido y verificado')).toBeNull()
  })

  it('PB al que le falta un tipo (RGB/térmica) sale ✗ con el motivo aunque no haya fallidas', () => {
    render(<TablaPorPB porPb={[{ pb: 'PB6', ficheros_hechos: 3, ficheros_total: 3, bytes_done: 1, bytes_total: 1, fallidas: 0, estado: 'fallo', motivo_par: 'falta térmica en el bucket (RGB 3, térmica 0)' }]} />)
    const fila = screen.getByText(/PB6/).closest('th')
    expect(fila.textContent).toContain('✗ 1')
    expect(fila.textContent).toContain('falta térmica')
  })

  it('PB con todo fallido sale ✗ rojo, no ✓', () => {
    render(<TablaPorPB porPb={[{ pb: 'PB3', ficheros_hechos: 0, ficheros_total: 5, bytes_done: 0, bytes_total: 5, fallidas: 5, estado: 'fallo' }]} />)
    expect(screen.getByText(/✗ 5/)).toBeTruthy()
    expect(screen.queryByText('✓')).toBeNull()
  })

  it('no pinta nada sin datos', () => {
    const { container } = render(<TablaPorPB porPb={undefined} />)
    expect(container.firstChild).toBeNull()
  })
})

describe('SemaforoSubida y texto del listado', () => {
  it('pinta nivel, título y motivo', () => {
    render(<SemaforoSubida salud={{ nivel: 'rojo', titulo: 'Parado', motivo: '0 bytes nuevos en 61 s' }} />)
    const el = screen.getByTestId('semaforo-subida')
    expect(el.dataset.nivel).toBe('rojo')
    expect(el.textContent).toContain('Parado')
    expect(el.textContent).toContain('0 bytes nuevos en 61 s')
  })

  it('«Listando bucket: N objetos (p páginas)»', () => {
    expect(textoListado({ listados: 12500, paginas: 3 })).toBe('Listando bucket: 12.500 objetos (3 páginas)')
    expect(textoListado({ listados: 10, paginas: 1 })).toBe('Listando bucket: 10 objetos (1 página)')
    expect(textoListado({})).toBe('')
  })
})
