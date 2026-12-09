// Pantalla «Esperando estadillo» (modo «Recibir del portátil» de
// PasoEstadillo): arranca `estadillo_espera_iniciar` y sondea
// `estadillo_espera_estado` cada 2 s. Fases por color: esperando (amarillo,
// cuenta atrás), conectado (naranja suave), recibiendo (naranja, spinner),
// recibido_ok (verde, sigue solo o botón Empezar), rechazado (rojo, errores,
// sigue esperando) y caducado (gris, Volver a esperar/Cancelar).
import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const estadilloEsperaIniciar = vi.fn()
const estadilloEsperaCancelar = vi.fn()
const estadilloEsperaEstado = vi.fn()

vi.mock('../bridge', () => ({
  api: {
    estadilloEsperaIniciar: (...a) => estadilloEsperaIniciar(...a),
    estadilloEsperaCancelar: (...a) => estadilloEsperaCancelar(...a),
    estadilloEsperaEstado: (...a) => estadilloEsperaEstado(...a),
  },
}))

const EsperaEstadillo = (await import('./EsperaEstadillo.jsx')).default

// Deja correr las promesas pendientes (respuesta del bridge mockeado) y, con
// ellas, los cambios de estado que React tiene que aplicar. Con fake timers
// `await` a secas no basta: hace falta ceder el microtask queue de verdad
// (mismo patrón que PairScreen.test.jsx).
async function flush() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0)
  })
}

describe('EsperaEstadillo', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    estadilloEsperaIniciar.mockReset().mockResolvedValue({ started: true })
    estadilloEsperaCancelar.mockReset().mockResolvedValue({ ok: true })
    estadilloEsperaEstado.mockReset()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('fase ESPERANDO (derivada, sin campo fase): cuenta atrás, direcciones sin puerto (80) y fotos', async () => {
    estadilloEsperaEstado.mockResolvedValue({
      esperando: true,
      recibido: false,
      fotos: { total: 5, calculando: false, primera: '2026-09-21T08:00:00Z', ultima: '2026-09-21T08:10:00Z' },
      errores: [],
      red: { hostname: 'organizer.local', puerto: 80, ips: [{ interfaz: 'wlan0', ip: '10.42.0.1' }] },
    })

    render(<EsperaEstadillo carpeta="/c" inspeccion={{ etiqueta: 'ACME--P--2026--T' }} onRecibido={vi.fn()} onCancelar={vi.fn()} />)
    await flush()

    expect(estadilloEsperaIniciar).toHaveBeenCalledWith('/c', { etiqueta: 'ACME--P--2026--T' })
    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'esperando')
    expect(screen.getByText('Esperando estadillo del portátil')).toBeInTheDocument()
    expect(screen.getByText('http://organizer.local')).toBeInTheDocument()
    expect(screen.getByText('http://10.42.0.1 (Wifi)')).toBeInTheDocument()
    expect(screen.getByText(/5 fotos/)).toBeInTheDocument()
    // Cuenta atrás desde los 10 min por defecto (sin caduca_en/segundos_restantes).
    expect(document.querySelector('.espera-contador')).toHaveTextContent(/^(09:5\d|10:00)$/)
  })

  it('fase CONECTADO (explícita del backend): título con ip y sigue esperando', async () => {
    estadilloEsperaEstado.mockResolvedValue({
      fase: 'conectado',
      ultimo_contacto: { ip: '10.42.0.7', cuando: '2026-09-21T08:00:00Z', accion: 'ping' },
    })

    render(<EsperaEstadillo carpeta="/c" inspeccion={null} onRecibido={vi.fn()} onCancelar={vi.fn()} />)
    await flush()

    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'conectado')
    expect(screen.getByText('Portátil conectado · 10.42.0.7')).toBeInTheDocument()
  })

  it('fase RECIBIENDO (explícita del backend): spinner y sin cuenta atrás', async () => {
    estadilloEsperaEstado.mockResolvedValue({
      fase: 'recibiendo',
      ultimo_contacto: { ip: '10.42.0.7', cuando: '2026-09-21T08:00:00Z', accion: 'envio' },
    })

    render(<EsperaEstadillo carpeta="/c" inspeccion={null} onRecibido={vi.fn()} onCancelar={vi.fn()} />)
    await flush()

    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'recibiendo')
    expect(screen.getByText('Recibiendo estadillo…')).toBeInTheDocument()
    expect(document.querySelector('.espera-contador')).not.toBeInTheDocument()
  })

  it('fase RECIBIDO_OK: check verde con resumen, sigue solo tras el retraso, y "Empezar" adelanta el aviso', async () => {
    estadilloEsperaEstado
      .mockResolvedValueOnce({ esperando: true, recibido: false, errores: [] })
      .mockResolvedValueOnce({
        esperando: false,
        recibido: true,
        rutas: ['/estadillo.xlsx'],
        info: { pilotos: ['Juan'], drones: ['Dron1'], num_vuelos: 3 },
      })

    const onRecibido = vi.fn()
    render(<EsperaEstadillo carpeta="/c" inspeccion={null} onRecibido={onRecibido} onCancelar={vi.fn()} />)
    await flush()
    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'esperando')

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000)
    })
    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'recibido_ok')
    expect(screen.getByText('Estadillo recibido · 3 vuelos')).toBeInTheDocument()
    expect(screen.getByText('Juan')).toBeInTheDocument()
    expect(onRecibido).not.toHaveBeenCalled()

    fireEvent.click(screen.getByText('Empezar'))
    expect(onRecibido).toHaveBeenCalledWith(['/estadillo.xlsx'])
    expect(onRecibido).toHaveBeenCalledTimes(1)

    // El temporizador automático ya no debe volver a avisar (se canceló).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000)
    })
    expect(onRecibido).toHaveBeenCalledTimes(1)
  })

  it('fase RECHAZADO (explícita del backend): errores legibles y sigue esperando reenvío', async () => {
    estadilloEsperaEstado.mockResolvedValue({
      fase: 'rechazado',
      errores: ['Fila 3: fecha inválida'],
    })

    render(<EsperaEstadillo carpeta="/c" inspeccion={null} onRecibido={vi.fn()} onCancelar={vi.fn()} />)
    await flush()

    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'rechazado')
    expect(screen.getByText('Fila 3: fecha inválida')).toBeInTheDocument()
    expect(screen.getByText('El portátil puede reenviarlo; se sigue esperando.')).toBeInTheDocument()
  })

  it('fase CADUCADO: aviso gris y "Volver a esperar" rearranca la espera', async () => {
    estadilloEsperaEstado.mockResolvedValue({ esperando: true, recibido: false, caducado: true, errores: [] })

    render(<EsperaEstadillo carpeta="/c" inspeccion={null} onRecibido={vi.fn()} onCancelar={vi.fn()} />)
    await flush()

    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'caducado')
    expect(screen.getByText('Tiempo de espera agotado')).toBeInTheDocument()
    expect(estadilloEsperaIniciar).toHaveBeenCalledTimes(1)

    estadilloEsperaEstado.mockResolvedValue({ esperando: true, recibido: false, errores: [] })
    fireEvent.click(screen.getByText('Volver a esperar'))
    await flush()

    expect(estadilloEsperaIniciar).toHaveBeenCalledTimes(2)
    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'esperando')
  })

  it('errores de validación en curso (sin fase explícita) se muestran sin dejar de esperar', async () => {
    estadilloEsperaEstado.mockResolvedValue({
      esperando: true,
      recibido: false,
      errores: ['Fila 3: fecha inválida'],
    })

    render(<EsperaEstadillo carpeta="/c" inspeccion={null} onRecibido={vi.fn()} onCancelar={vi.fn()} />)
    await flush()

    expect(screen.getByTestId('espera-estadillo')).toHaveAttribute('data-fase', 'esperando')
    expect(screen.getByText('Fila 3: fecha inválida')).toBeInTheDocument()
  })

  it('registro de actividad: últimos eventos, el más reciente arriba', async () => {
    estadilloEsperaEstado.mockResolvedValue({
      esperando: true,
      recibido: false,
      errores: [],
      eventos: [
        { cuando: '2026-09-21T08:00:00Z', ip: '10.42.0.7', tipo: 'ping' },
        { cuando: '2026-09-21T08:00:05Z', ip: '10.42.0.7', tipo: 'consulta', detalle: 'GET /estado' },
      ],
    })

    render(<EsperaEstadillo carpeta="/c" inspeccion={null} onRecibido={vi.fn()} onCancelar={vi.fn()} />)
    await flush()

    const registro = screen.getByTestId('espera-registro')
    const lineas = registro.querySelectorAll('.espera-registro-linea')
    expect(lineas).toHaveLength(2)
    // El más reciente (consulta) va primero.
    expect(lineas[0]).toHaveTextContent('consulta · GET /estado')
    expect(lineas[1]).toHaveTextContent('ping')
  })

  it('Cancelar avisa al backend y al padre', async () => {
    estadilloEsperaEstado.mockResolvedValue({ esperando: true, recibido: false, errores: [] })
    const onCancelar = vi.fn()

    render(<EsperaEstadillo carpeta="/c" inspeccion={null} onRecibido={vi.fn()} onCancelar={onCancelar} />)
    await flush()

    fireEvent.click(screen.getByText('Cancelar'))
    expect(estadilloEsperaCancelar).toHaveBeenCalled()
    expect(onCancelar).toHaveBeenCalled()
  })
})
