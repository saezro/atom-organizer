import { useCallback, useRef, useState } from 'react'

// Confirmación propia en React. `window.confirm` no se muestra en QtWebEngine
// (pywebview gui="qt") y devuelve false en silencio, así que la acción se
// perdía sin avisar. Uso: `const [confirmar, dialogo] = useConfirmar()`; render
// `{dialogo}` en el componente y `await confirmar('texto')` → true/false.
// Con `opciones` ([{texto, valor, primario?}]) se sustituyen No/Sí por esos
// botones y la promesa resuelve con el `valor` del pulsado.
// Reutiliza las clases del modal de progreso (`pm-*`) y `btn-ghost`/`btn-run`.
export default function useConfirmar() {
  const [texto, setTexto] = useState(null)
  const [opciones, setOpciones] = useState(null)
  const resolver = useRef(null)

  const confirmar = useCallback(
    (mensaje, opcs = null) =>
      new Promise((resolve) => {
        resolver.current = resolve
        setOpciones(opcs)
        setTexto(mensaje)
      }),
    []
  )

  function responder(valor) {
    const r = resolver.current
    resolver.current = null
    setTexto(null)
    if (r) r(valor)
  }

  const dialogo =
    texto == null ? null : (
      <div className="pm-overlay" role="dialog" aria-modal="true">
        <div className="pm-card">
          <p className="pm-title">{texto}</p>
          <div className="pm-actions">
            {opciones ? (
              opciones.map((o, i) => (
                <button
                  key={i}
                  type="button"
                  className={o.primario ? 'btn-run' : 'btn-ghost'}
                  onClick={() => responder(o.valor)}
                >
                  {o.texto}
                </button>
              ))
            ) : (
              <>
                <button type="button" className="btn-ghost" onClick={() => responder(false)}>
                  No
                </button>
                <button type="button" className="btn-run" onClick={() => responder(true)}>
                  Sí
                </button>
              </>
            )}
          </div>
        </div>
      </div>
    )

  return [confirmar, dialogo]
}
