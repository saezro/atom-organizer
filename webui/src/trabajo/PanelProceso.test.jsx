import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, act, within } from '@testing-library/react'

vi.mock('../bridge', () => {
  const sub = (canal) => (h) => {
    const w = (e) => h(e.detail)
    window.addEventListener(canal, w)
    return () => window.removeEventListener(canal, w)
  }
  return {
    api: {
      procesoActual: vi.fn(),
      colaSubidasReintentar: vi.fn().mockResolvedValue({ ok: true }),
      colaSubidasQuitar: vi.fn().mockResolvedValue({ ok: true }),
      colaListar: vi.fn().mockResolvedValue({ ok: true, jobs: [], pausada: false }),
      colaQuitar: vi.fn().mockResolvedValue({ ok: true }),
      colaReintentar: vi.fn().mockResolvedValue({ ok: true }),
      colaReanudar: vi.fn().mockResolvedValue({ ok: true }),
      runCancelar: vi.fn().mockResolvedValue({ ok: true }),
    },
    onProgress: sub('atom:progress'),
    onResultado: sub('atom:resultado'),
    onCloud: sub('atom:cloud'),
  }
})
import { api } from '../bridge'
import PanelProceso, { fechaMadrid, REFRESCO_MS } from './PanelProceso'

const vacio = (extra = {}) => ({
  ok: true, vivo: {}, max_intentos: 3,
  snapshot: { procesos: {}, avisos: [] },
  cola_subidas: { pendientes: [] },
  cola_organizar: { ok: true, jobs: [] },
  ...extra,
})
const emitir = (canal, detail) => act(() => { window.dispatchEvent(new CustomEvent(canal, { detail })) })

beforeEach(() => { vi.clearAllMocks() })
afterEach(() => { vi.useRealTimers() })

describe('PanelProceso', () => {
  it('al montar pide el estado y, sin nada en marcha, lo dice', async () => {
    api.procesoActual.mockResolvedValue(vacio())
    render(<PanelProceso />)
    expect(await screen.findByText('No hay ningún proceso en curso.')).toBeTruthy()
    expect(screen.getByText('No hay subidas en cola.')).toBeTruthy()
    expect(api.procesoActual).toHaveBeenCalledTimes(1)
  })

  it('pinta el proceso en curso: fase, hechos/total, fichero actual, ETA, MB/s, fallidas y por PB', async () => {
    api.procesoActual.mockResolvedValue(vacio({
      snapshot: {
        avisos: [],
        procesos: {
          resultado: {
            estado: 'en_curso', fase: 'urgentes', hechos: 40, total: 100, fichero_actual: 'TERMICA/PB3/x_T.tiff',
            eta: 125, mbps: 80, fallidas: 2, bytes_done: 4e9, bytes_total: 1e10,
            por_pb: [{ pb: 'PB3', ficheros_hechos: 40, ficheros_total: 100, bytes_done: 4e9, bytes_total: 1e10, fallidas: 2, terminado: false }],
          },
        },
      },
    }))
    render(<PanelProceso />)
    const card = await screen.findByTestId('proceso-resultado')
    expect(within(card).getByText('Subiendo el resultado')).toBeTruthy()
    expect(within(card).getByText('En curso')).toBeTruthy()
    expect(within(card).getByText('Fase: urgentes')).toBeTruthy()
    expect(within(card).getAllByText(/40 \/ 100/).length).toBeGreaterThan(0)
    expect(within(card).getByText(/10 MB\/s/)).toBeTruthy()
    expect(within(card).getByText(/ETA ~02:05/)).toBeTruthy()
    expect(within(card).getByText(/2 fallidas/)).toBeTruthy()
    expect(within(card).getByText(/Fichero actual: x_T\.tiff/)).toBeTruthy()
    expect(within(card).getByTestId('tabla-por-pb')).toBeTruthy()
    expect(within(card).getByRole('progressbar')).toHaveAttribute('aria-valuenow', '40')
  })

  it('un resultado incompleto enseña «Incompleto» con el motivo y nunca llega al 100 %', async () => {
    api.procesoActual.mockResolvedValue(vacio({
      snapshot: { avisos: [], procesos: { resultado: {
        estado: 'incompleta', ok: false, hechos: 100, total: 100, motivo: '3 ficheros sin clasificar, no subidos.', por_pb: [],
      } } },
    }))
    render(<PanelProceso />)
    const card = await screen.findByTestId('proceso-resultado')
    expect(within(card).getAllByText(/Incompleto/).length).toBeGreaterThan(0)
    expect(within(card).getByText(/3 ficheros sin clasificar, no subidos/)).toBeTruthy()
    expect(within(card).getByRole('progressbar')).toHaveAttribute('aria-valuenow', '99')
    expect(card.textContent).not.toMatch(/100 ?%/)
  })

  it('un proceso interrumpido (huérfano de un cierre) se ve como tal', async () => {
    api.procesoActual.mockResolvedValue(vacio({
      snapshot: { avisos: [], procesos: { organizar: { estado: 'interrumpido', fase: 'Apply', hechos: 5, total: 9, mensaje: 'La aplicación se cerró con este proceso en curso.' } } },
    }))
    render(<PanelProceso />)
    const card = await screen.findByTestId('proceso-organizar')
    expect(within(card).getByText('Interrumpido')).toBeTruthy()
    expect(within(card).getByText(/se cerró con este proceso en curso/)).toBeTruthy()
  })

  it('cola de subida: id, carpeta, tipo, intentos, último error y fecha en hora de Madrid', async () => {
    // 2026-12-10T13:03:05Z = 14:03:05 en Madrid (CET, UTC+1)
    const epoch = Date.UTC(2026, 11, 10, 13, 3, 5) / 1000
    api.procesoActual.mockResolvedValue(vacio({
      cola_subidas: { pendientes: [
        { id: 'abc123', folder: '/datos/salida/PLANTA', tipo: 'resultado', intentos: 3, ultimo_error: '3 ficheros sin clasificar, no subidos.', creado_en: epoch },
        { id: 'def456', folder: '/datos/crudos', tipo: 'crudo', intentos: 0, ultimo_error: '', creado_en: epoch },
      ] },
    }))
    render(<PanelProceso />)
    const fila = await screen.findByTestId('subida-abc123')
    expect(within(fila).getByText('abc123')).toBeTruthy()
    expect(within(fila).getByText('PLANTA')).toBeTruthy()
    expect(within(fila).getByText('Resultado')).toBeTruthy()
    expect(within(fila).getByText(/3 ficheros sin clasificar/)).toBeTruthy()
    expect(within(fila).getByText('10/12/2026, 14:03:05')).toBeTruthy()
    expect(fila).toHaveAttribute('data-agotado', '1')
    expect(within(fila).getByText(/sin reintento automático/)).toBeTruthy()
    expect(within(screen.getByTestId('subida-def456')).getByText('Sin organizar')).toBeTruthy()
    expect(screen.getByTestId('subida-def456')).toHaveAttribute('data-agotado', '0')
  })

  it('job cancelado por el usuario: etiqueta propia «Cancelada» (sigue en la cola)', async () => {
    api.procesoActual.mockResolvedValue(vacio({
      cola_subidas: { pendientes: [
        { id: 'can1', folder: '/datos/salida/P', tipo: 'resultado', intentos: 3, ultimo_error: 'Cancelada por el usuario.', cancelada: true, creado_en: 1 },
      ] },
    }))
    render(<PanelProceso />)
    const fila = await screen.findByTestId('subida-can1')
    expect(within(fila).getByTestId('cancelada-can1')).toHaveTextContent('Cancelada')
    expect(within(fila).queryByText(/sin reintento automático/)).toBeNull()
    expect(within(fila).getByRole('button', { name: 'Reintentar' })).toBeTruthy()
    expect(within(fila).getByRole('button', { name: 'Quitar' })).toBeTruthy()
  })

  it('fechaMadrid respeta el horario de verano', () => {
    expect(fechaMadrid(Date.UTC(2026, 6, 1, 10, 0, 0) / 1000)).toBe('01/07/2026, 12:00:00')
    expect(fechaMadrid(0)).toBe('')
  })

  it('Reintentar y Quitar llaman al backend con el id y recargan', async () => {
    api.procesoActual.mockResolvedValue(vacio({
      cola_subidas: { pendientes: [{ id: 'abc123', folder: '/x/y', tipo: 'resultado', intentos: 1, ultimo_error: 'e', creado_en: 1 }] },
    }))
    render(<PanelProceso />)
    const fila = await screen.findByTestId('subida-abc123')
    fireEvent.click(within(fila).getByText('Reintentar'))
    await waitFor(() => expect(api.colaSubidasReintentar).toHaveBeenCalledWith('abc123'))
    fireEvent.click(within(fila).getByText('Quitar'))
    await waitFor(() => expect(api.colaSubidasQuitar).toHaveBeenCalledWith('abc123'))
    await waitFor(() => expect(api.procesoActual.mock.calls.length).toBeGreaterThanOrEqual(3))
  })

  it('un fallo de la acción es visible', async () => {
    api.colaSubidasQuitar.mockResolvedValueOnce({ ok: false, error: 'Esa subida está en curso: cancélala antes de quitarla.' })
    api.procesoActual.mockResolvedValue(vacio({
      cola_subidas: { pendientes: [{ id: 'z', folder: '/x/y', tipo: 'resultado', intentos: 0, creado_en: 1 }] },
    }))
    render(<PanelProceso />)
    fireEvent.click(await screen.findByText('Quitar'))
    expect(await screen.findByText(/cancélala antes de quitarla/)).toBeTruthy()
  })

  it('si el backend falla lo enseña con Reintentar, no se queda en blanco', async () => {
    api.procesoActual.mockRejectedValueOnce(new Error('boom')).mockResolvedValue(vacio())
    render(<PanelProceso />)
    expect(await screen.findByText(/No se pudo leer el estado del proceso: boom/)).toBeTruthy()
    fireEvent.click(screen.getByText('Reintentar'))
    expect(await screen.findByText('No hay ningún proceso en curso.')).toBeTruthy()
  })

  it('avisos del backend (fichero de estado corrupto, cola ilegible) se muestran', async () => {
    api.procesoActual.mockResolvedValue(vacio({
      snapshot: { procesos: {}, avisos: ['El estado de procesos estaba corrupto.'] },
      cola_subidas: { pendientes: [], aviso_cola: 'Cola de subidas ilegible: x' },
    }))
    render(<PanelProceso />)
    expect(await screen.findByText('El estado de procesos estaba corrupto.')).toBeTruthy()
    expect(screen.getByText('Cola de subidas ilegible: x')).toBeTruthy()
  })

  it('los eventos refrescan, como mucho una vez por segundo, y los irrelevantes no', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    api.procesoActual.mockResolvedValue(vacio())
    render(<PanelProceso />)
    await waitFor(() => expect(api.procesoActual).toHaveBeenCalledTimes(1))
    emitir('atom:cloud', { kind: 'log', text: 'x' })
    emitir('atom:resultado', { kind: 'aviso', text: 'x' })
    await act(async () => { await vi.advanceTimersByTimeAsync(REFRESCO_MS + 50) })
    expect(api.procesoActual).toHaveBeenCalledTimes(1)
    for (let i = 0; i < 5; i++) emitir('atom:resultado', { kind: 'estado' })
    emitir('atom:progress', { kind: 'phase', data: {} })
    await act(async () => { await vi.advanceTimersByTimeAsync(REFRESCO_MS + 50) })
    expect(api.procesoActual).toHaveBeenCalledTimes(2)
  })

  it('reutiliza la cola de organizar: enseña sus trabajos', async () => {
    api.procesoActual.mockResolvedValue(vacio())
    api.colaListar.mockResolvedValue({
      ok: true, pausada: false,
      jobs: [{ id: 'j1', estado: 'pendiente', resumen: '', error: '', params: { origen: '/o/vuelo1', destino: '/d/vuelo1' } }],
    })
    render(<PanelProceso />)
    expect(await screen.findByTestId('cola-job-j1')).toBeTruthy()
  })

  it('historial: runs recientes desplegables con su tabla por PB y los PB sin subir', async () => {
    api.procesoActual.mockResolvedValue(vacio({
      historial: [
        {
          fecha: '2026-12-11T10:15:00+01:00', tipo: 'resultado:normal', prefijo: 'KL05/INSPECCIONES/2026/',
          destino: '/salida', estado: 'incompleta', motivo: 'PB sin subir completos: PB2 (3 fallidas).',
          por_pb: [
            { pb: 'PB1', estado: 'ok', ficheros_hechos: 4, ficheros_total: 4, fallidas: 0, bytes_done: 1, bytes_total: 1 },
            { pb: 'PB2', estado: 'fallo', ficheros_hechos: 1, ficheros_total: 4, fallidas: 3, bytes_done: 1, bytes_total: 4 },
          ],
        },
        { fecha: '2026-12-10T09:00:00+01:00', tipo: 'resultado:urgencia', destino: '/s2', estado: 'ok', por_pb: [] },
      ],
    }))
    render(<PanelProceso />)
    const run = await screen.findByTestId('historial-0')
    expect(run.dataset.estado).toBe('incompleta')
    expect(run.textContent).toContain('1 PB sin subir: PB2')
    const tabla = within(run).getByTestId('tabla-por-pb')
    const cab = within(tabla).getAllByRole('rowheader').map((h) => h.textContent.trim())
    expect(cab).toEqual(['PB1 ✓', 'PB2 ✗ 3'])
    expect(screen.getByTestId('historial-1').dataset.estado).toBe('ok')
  })

  it('historial vacío lo dice', async () => {
    api.procesoActual.mockResolvedValue(vacio({ historial: [] }))
    render(<PanelProceso />)
    expect(await screen.findByText('Aún no hay subidas terminadas.')).toBeTruthy()
  })
})
