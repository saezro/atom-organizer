import { describe, it, expect } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import AvisosPanel from './AvisosPanel.jsx'
import { agruparAvisos, cabeceraAvisos } from './textoCierre.js'

const ejemplos = Array.from({ length: 10 }, (_, i) => `/destino/img_${i}.jpg`)
const avisos = [
  { codigo: 'sin_fichero_destino', severidad: 'error', n: 500, ejemplos,
    etiqueta: 'imágenes sin fichero en destino', accion: 'Revisa el destino y vuelve a organizar.' },
  { codigo: 'dias_sin_estadillo', severidad: 'aviso', n: 30, ejemplos: ['2026-01-02 (30 fotos)'],
    etiqueta: 'imágenes en días sin estadillo', accion: 'Añade el estadillo.' },
]

describe('AvisosPanel', () => {
  it('una fila por categoría con N, etiqueta y acción; cabecera por errores', () => {
    render(<AvisosPanel avisos={avisos} csv="/out/LOGS/AVISOS_x.csv" />)
    expect(screen.getByTestId('avisos-cabecera')).toHaveTextContent('✖ 1 error')
    const fila = screen.getByTestId('aviso-sin_fichero_destino')
    expect(fila).toHaveTextContent('500 imágenes sin fichero en destino')
    expect(fila).toHaveTextContent('Revisa el destino')
    expect(fila.className).toContain('sev-error')
    expect(screen.getByTestId('aviso-dias_sin_estadillo').className).toContain('sev-aviso')
    expect(screen.getAllByRole('listitem').length).toBeGreaterThan(2)
    expect(screen.getByTestId('avisos-csv')).toHaveTextContent('/out/LOGS/AVISOS_x.csv')
  })

  it('ejemplos con tope de 10 y aviso de que hay más en el CSV', () => {
    render(<AvisosPanel avisos={[{ ...avisos[0], ejemplos: [...ejemplos, '/extra.jpg'] }]} />)
    const fila = screen.getByTestId('aviso-sin_fichero_destino')
    expect(within(fila).queryByText('/extra.jpg')).toBeNull()
    expect(within(fila).getAllByText(/img_\d\.jpg/)).toHaveLength(10)
    expect(within(fila).getByText(/hay más/)).toBeInTheDocument()
  })

  it('solo avisos: cabecera «tipos de aviso» y nada si no hay filas pintables', () => {
    const { rerender, container } = render(<AvisosPanel avisos={[avisos[1]]} />)
    expect(screen.getByTestId('avisos-cabecera')).toHaveTextContent('⚠ 1 tipo de aviso')
    rerender(<AvisosPanel avisos={[{ codigo: 'paralelismo', severidad: 'info', n: 3, ejemplos: [] }]} />)
    expect(container).toBeEmptyDOMElement()
  })
})

describe('cabeceraAvisos / agruparAvisos', () => {
  it('cuenta categorías, no líneas', () => {
    expect(cabeceraAvisos([...avisos, { severidad: 'error' }])).toBe('✖ 2 errores')
    expect(cabeceraAvisos([avisos[1], { severidad: 'aviso' }])).toBe('⚠ 2 tipos de aviso')
    expect(cabeceraAvisos([])).toBe('')
  })
  it('agrupa líneas iguales salvo cifras', () => {
    const g = agruparAvisos(['3 fotos del grupo 1', '5 fotos del grupo 2', 'otra cosa'])
    expect(g).toHaveLength(2)
    expect(g[0].veces).toBe(2)
  })
})
