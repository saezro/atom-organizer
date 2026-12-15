// Puente con el backend Python (pywebview) o con el servidor HTTP+SSE del
// modo `--server` (Raspberry Pi). Todo el acceso a `window.pywebview` pasa
// por aquí para aislar la app de React del shell.

// El Organizer corre en dos shells: pywebview/Qt (Windows) y un navegador
// contra el modo `--server` (Raspberry Pi, donde se sirve la UI por HTTP para
// no arrastrar un segundo Chromium ni depender de dialogos nativos).
// La deteccion es por presencia: si `window.pywebview` no aparece, es servidor.
// No se puede decidir al importar el modulo porque en Qt la inyeccion es
// asincrona; por eso `whenBridgeReady` da un plazo antes de rendirse.
const ESPERA_PYWEBVIEW_MS = 1500
let modoServidor = null

// Token de acceso remoto (movil por el hotspot de la Pi). El backend
// (`atom_core/webserver.py`) exige `X-Atom-Token`/`?t=` a los clientes NO
// loopback; lo leemos una vez al cargar el modulo desde el query string.
// Defensivo con try/catch: en `file://` (pywebview) puede no haber `search`.
let tokenRemotoActual = ''
try {
  tokenRemotoActual = new URLSearchParams(window.location.search).get('t') || ''
} catch {
  tokenRemotoActual = ''
}

export function tokenRemoto() {
  return tokenRemotoActual
}

// Senal POSITIVA y sincrona del modo `--server`: el servidor de la Pi
// (`atom_core/webserver.py`) inyecta esta marca en el `index.html` que sirve.
// Solo la pone quien de verdad es el kiosco.
//
// Antes esto se deducia del protocolo (`file://` = pywebview) y eso YA NO VALE:
// desde pywebview 6, en cuanto la URL es un fichero local el shell de escritorio
// arranca su propio servidor HTTP y la pagina carga por `http://127.0.0.1:PORT`
// aunque `http_server=False` (`webview/__init__.py`, `has_local_urls`). Con la
// regla vieja, Windows se veia como servidor en el primer render y `App.jsx`
// arrancaba en el kiosco de la Pi — sin salida, porque el kiosco no la tiene.
function esServidorDeclarado() {
  return window.__ATOM_SERVIDOR__ === true
}

// Heuristica sincrona para quien necesite el modo antes de que
// `whenBridgeReady` concluya. Sin la marca es escritorio: `window.pywebview`
// no sirve como test porque en Qt se inyecta tarde.
function modoServidorActual() {
  if (modoServidor !== null) return modoServidor
  return esServidorDeclarado()
}

export function isServerMode() {
  return modoServidorActual()
}

// Senal de que esto se ve desde el movil (por el hotspot de la Pi), no desde
// la pantalla propia de la Pi: modo servidor Y el host no es loopback. En
// `file://` (pywebview) `window.location.hostname` es '' y ya cae fuera de
// la lista, pero exigimos ademas `modoServidorActual()` para no dar falsos
// positivos en escritorio.
export function esRemoto() {
  if (!modoServidorActual()) return false
  const host = window.location.hostname
  return host !== '127.0.0.1' && host !== 'localhost' && host !== '::1'
}

// El puente queda "ready" cuando pywebview inyecta `window.pywebview.api`.
// En WebView2 (Windows) el evento one-shot `pywebviewready` puede dispararse
// ANTES de que React registre el listener (carrera de arranque): el evento se
// pierde y ninguna llamada al backend resuelve nunca. Por eso no nos fiamos
// solo del evento: polleamos `window.pywebview.api` con un intervalo y
// resolvemos en cuanto exista, por cualquiera de las tres vías. Inocuo en
// Linux/Qt (ahí gana el check inicial o el evento y el intervalo se limpia).
// La promesa se memoiza: el modo, una vez determinado, es definitivo, y sin
// esto CADA llamada al bridge arrancaba su propio plazo de
// ESPERA_PYWEBVIEW_MS. En pywebview no se notaba (el check inicial
// cortocircuita en cuanto Qt inyecta), pero en modo servidor `window.pywebview`
// no aparece JAMAS, asi que no habia cortocircuito posible y toda llamada
// pagaba 1500 ms integros antes del fetch. Abrir el selector encadenaba dos
// (`pickFolder` + `defaultDir`) = ~3 s de espera pura con el backend
// respondiendo en 4 ms.
let promesaBridge = null

// pywebview crea `window.pywebview.api` ANTES de inyectarle los metodos (la
// inyeccion es asincrona): un `api` vacio NO es un bridge listo. Exigimos al
// menos un metodo funcion.
function apiInyectada() {
  const a = window.pywebview?.api
  return !!a && Object.values(a).some((v) => typeof v === 'function')
}

// Espera a que un metodo concreto exista en `window.pywebview.api`. Si tras el
// plazo no aparece, rechaza: error visible, sin fallback.
const ESPERA_METODO_MS = 15000

function esperarMetodo(method, timeoutMs) {
  const existe = () => typeof window.pywebview?.api?.[method] === 'function'
  if (existe()) return Promise.resolve()
  // Api ya inyectada y falta SOLO este metodo: no hay carrera que esperar.
  if (apiInyectada()) return Promise.reject(new Error(`El bridge no expone «${method}»`))
  const espera = timeoutMs ? Math.min(ESPERA_METODO_MS, timeoutMs) : ESPERA_METODO_MS
  return new Promise((resolve, rechazar) => {
    let timer = null
    let plazo = null
    const limpiar = () => {
      clearInterval(timer)
      clearTimeout(plazo)
      window.removeEventListener('pywebviewready', comprobar)
    }
    const comprobar = () => {
      if (!existe()) return
      limpiar()
      resolve()
    }
    window.addEventListener('pywebviewready', comprobar)
    timer = setInterval(comprobar, 100)
    plazo = setTimeout(() => {
      limpiar()
      rechazar(new Error(`El bridge no expone «${method}»`))
    }, espera)
  })
}

export function whenBridgeReady() {
  if (modoServidor !== null) return Promise.resolve()
  if (promesaBridge) return promesaBridge
  promesaBridge = new Promise((resolve) => {
    if (apiInyectada()) { modoServidor = false; return resolve() }
    // Con la marca del servidor no hay nada que esperar: el kiosco no va a
    // inyectar `window.pywebview` jamas, y antes pagaba el plazo entero en
    // cada arranque.
    if (esServidorDeclarado()) { modoServidor = true; conectarEventos(); return resolve() }
    let done = false
    let timer = null
    const finish = (servidor) => {
      if (done) return
      done = true
      modoServidor = servidor
      if (timer !== null) clearInterval(timer)
      clearTimeout(plazo)
      window.removeEventListener('pywebviewready', alListo)
      if (servidor) conectarEventos()
      resolve()
    }
    const alListo = () => finish(false)
    window.addEventListener('pywebviewready', alListo, { once: true })
    timer = setInterval(() => { if (apiInyectada()) finish(false) }, 100)
    // Si en este plazo no aparecio, no va a aparecer: es un navegador normal.
    // PERO solo si el servidor se declaro: sin marca es pywebview con la
    // inyeccion lenta (arranque en frio de PyInstaller, antivirus). Rendirse
    // por reloj seria irreversible —`finish` limpia intervalo y listener— y
    // dejaria Windows hablando por `fetch` y SSE con el servidor interno de
    // pywebview, que no entiende `/events` ni el RPC. En ese caso seguimos
    // esperando indefinidamente, que es como se comportaba antes del modo
    // servidor.
    const plazo = setTimeout(() => { if (esServidorDeclarado()) finish(true) }, ESPERA_PYWEBVIEW_MS)
  })
  return promesaBridge
}

let fuenteEventos = null
export const EVENTO_SSE_RECONECTADO = 'atom:sse_reconectado'

function conectarEventos() {
  if (fuenteEventos) return
  // EventSource no admite cabeceras propias, asi que no puede llevar
  // `X-Atom-Token` como el fetch de `call()`: si hay token remoto (movil por
  // el hotspot) hay que colarlo por query, que es lo unico que el backend
  // acepta como alternativa para clientes no loopback.
  const url = tokenRemotoActual ? `/events?t=${encodeURIComponent(tokenRemotoActual)}` : '/events'
  fuenteEventos = new EventSource(url)
  // Tras una caída y reconexión del SSE se pierden los eventos que pasaron entre medias (p. ej. la
  // apertura de la pausa de revisión): se avisa a la UI para que consulte el estado real.
  let yaAbierto = false
  fuenteEventos.addEventListener('open', () => {
    if (yaAbierto) window.dispatchEvent(new CustomEvent(EVENTO_SSE_RECONECTADO))
    yaAbierto = true
  })
  for (const canal of ['atom:progress', 'atom:update', 'atom:cloud', 'atom:resultado', 'atom:analisis', 'atom:control_carpeta', 'atom:control_ui']) {
    fuenteEventos.addEventListener(canal, (e) => {
      window.dispatchEvent(new CustomEvent(canal, { detail: JSON.parse(e.data) }))
    })
  }
}

// El SSE se conecta SOLO desde `whenBridgeReady` al confirmar modo servidor.
// No se conecta al cargar el modulo aunque `window.pywebview` aun no exista:
// en Windows la inyeccion de Qt es asincrona y la pagina se carga por `file://`,
// asi que un EventSource especulativo apuntaria a `file:///events`, fallaria y
// se reconectaria en bucle para siempre. Adelantarlo tampoco aporta nada: los
// eventos solo los emite Python en respuesta a una accion, y toda accion pasa
// por `call`, que espera a `whenBridgeReady`.

// Plazo por defecto de toda llamada al bridge: sin esto, una llamada que se
// queda colgada (backend muerto, hilo Qt atascado, fetch que nunca resuelve)
// deja la UI esperando en silencio para siempre — el mismo síntoma que
// `conPlazo` (plazo.js) ya evita en varios call sites concretos, pero aquí a
// nivel de bridge, para que NINGUNA llamada quede desprotegida por olvido.
// `timeoutMs: 0` en `callOpts` lo desactiva para las pocas llamadas donde 20 s
// es demasiado poco por motivos legítimos (ver `TIMEOUTS_METODO` abajo).
const DEFAULT_TIMEOUT_MS = 20000

// Overrides por método: casi todo pasa por el plazo por defecto, pero hay
// llamadas que de verdad pueden tardar más de 20 s sin que nada esté roto:
//   - pick_folder/pick_file: diálogo nativo de Windows, el usuario puede
//     tardar minutos eligiendo carpeta (el propio backend le da 600 s,
//     `_win_dialog`/`app_webview.py`). Sin límite: es interacción humana, no
//     una llamada colgada.
//   - red_conectar: nmcli puede tardar hasta 60 s (y hay un reintento que lo
//     dobla), `app_webview.py:red_conectar`. 75 s de margen en el cliente.
//   - read_estadillo_info: lectura de CSV/EXIF ya protegida en el call site
//     (`App.jsx`, `conPlazo(..., ESPERA_ESTADILLO_MS)` = 60 s); el plazo del
//     bridge no debe disparar antes y tapar ese mensaje con uno genérico.
//   - run_task: arranque del pipeline ya protegido en el call site
//     (`App.jsx`, `conPlazo(..., ESPERA_ARRANQUE_MS)` = 25 s); mismo motivo.
//   - resultado_subir: trabajo síncrono previo a lanzar el hilo de subida.
//   - resultado_credencial: consulta de credencial (red), margen holgado.
//   (`resultado_inspeccionar_destino_start` y `resultado_prechequeo_start` son asíncronos con su propio plazo.)
const TIMEOUTS_METODO = {
  pick_folder: 0,
  pick_file: 0,
  red_conectar: 75000,
  read_estadillo_info: 65000,
  // Lee EXIF de todas las fotos del origen: el plazo real lo pone el call site (App.jsx).
  calendario_previo: 0,
  run_task: 30000,
  resultado_subir: 120000,
  resultado_credencial: 60000,
}

async function call(method, ...args) {
  await whenBridgeReady()
  const timeoutMs = method in TIMEOUTS_METODO ? TIMEOUTS_METODO[method] : DEFAULT_TIMEOUT_MS
  const ejecutar = async () => {
    if (modoServidor) {
      const headers = { 'Content-Type': 'application/json' }
      if (tokenRemotoActual) headers['X-Atom-Token'] = tokenRemotoActual
      let r
      try {
        r = await fetch(`/api/${method}`, {
          method: 'POST',
          headers,
          body: JSON.stringify({ args }),
          signal: timeoutMs ? AbortSignal.timeout(timeoutMs) : undefined,
        })
      } catch (e) {
        if (e?.name === 'TimeoutError' || e?.name === 'AbortError') {
          throw new Error('El Organizer no responde.')
        }
        throw e
      }
      const cuerpo = await r.json()
      if (!r.ok) throw new Error(cuerpo.error || `Error llamando a «${method}»`)
      return cuerpo.result
    }
    await esperarMetodo(method, timeoutMs)
    return window.pywebview.api[method](...args)
  }
  // La rama pywebview no admite `AbortSignal` (no hay red real que cortar):
  // se acota con un `Promise.race`, igual que `conPlazo` (plazo.js), que sí
  // deja resolver la llamada real si acaba llegando tarde pero ya no importa.
  if (!timeoutMs || modoServidor) return ejecutar()
  let temporizador = null
  try {
    return await Promise.race([
      ejecutar().finally(() => clearTimeout(temporizador)),
      new Promise((_, rechazar) => {
        temporizador = setTimeout(() => rechazar(new Error('El Organizer no responde.')), timeoutMs)
      }),
    ])
  } finally {
    clearTimeout(temporizador)
  }
}

// En modo servidor (Raspberry Pi) no hay diálogo nativo de ficheros: la webui
// registra aquí su propio explorador (`FolderPicker`) y `pickFolder`/`pickFile`
// lo usan en su lugar, sin que los call sites tengan que enterarse. Bajo
// pywebview (Windows) `pickerUI` se queda a null y la ruta nativa sigue igual.
let pickerUI = null

export function registerPicker(fn) {
  pickerUI = fn
}

// El modo se consulta con `whenBridgeReady` YA resuelto, no con la heuristica
// sincrona: elegir explorador es una decision funcional, y bajo `file://` la
// heuristica puede decir «servidor» en falso mientras Qt inyecta.
async function pick(mode, method, ...args) {
  await whenBridgeReady()
  if (modoServidor && pickerUI) return pickerUI(mode)
  return call(method, ...args)
}

let _tokenDestino = 0
export const TIMEOUT_DESTINO_MS = 75000
let _tokenPrechequeo = 0
export const TIMEOUT_PRECHEQUEO_SIN_EVENTO_MS = 120000

export const api = {
  ping: (who) => call('ping', who),
  pickFolder: () => pick('folder', 'pick_folder'),
  // `filtro` (opcional): 'csv_xlsx' restringe el diálogo nativo a
  // CSV/XLSX/XLS (elegir estadillo a mano en escritorio). En modo servidor
  // (Pi, `pickerUI`) se ignora: ese picker in-app no filtra por extensión.
  pickFile: (filtro) => pick('file', 'pick_file', filtro ?? null),
  // Listado de un directorio para el explorador in-app (`FolderPicker`), la
  // alternativa al diálogo nativo en modo servidor. Sin argumento lista el
  // home del usuario. Devuelve {ok, path, parent, dirs[], files[]} |
  // {ok:false, error}; `parent` es null en la raíz.
  listDir: (path) => call('list_dir', path ?? null),
  // Carpeta con la que debe arrancar el explorador (`FolderPicker`). En
  // Windows/pywebview siempre el home; en la Pi, el disco USB de
  // inspecciones si hay uno montado. En Linux devuelve el mismo shape que
  // listDir ({ok, path, parent, dirs[], files[]}), o sea con el listado ya
  // dentro: una sola llamada HTTP en vez de dos encadenadas. Solo se usa en
  // modo servidor; en escritorio el picker ni la llama.
  defaultDir: () => call('default_dir'),
  runOrganize: (params, advanced) => call('run_organize', params, advanced ?? null),
  runTask: (task, params, advanced) => call('run_task', task, params, advanced ?? null),
  // Pide parar el run en curso (cooperativo: termina el fichero en curso).
  runCancelar: () => call('run_cancelar'),
  // Modo cola: varios «Organizar» uno tras otro (`Api.cola_*`). colaListar ->
  // {ok, jobs[], pausada, corriendo, job_actual}; colaEncolar -> {ok, job, avisos[]} |
  // {ok:false, error}. `estadillo` va empaquetado (string), como en runTask.
  colaListar: () => call('cola_listar'),
  colaEncolar: (params, advanced) => call('cola_encolar', params, advanced ?? null),
  colaQuitar: (id) => call('cola_quitar', id),
  colaReintentar: (id) => call('cola_reintentar', id),
  colaReanudar: () => call('cola_reanudar'),
  // Pestaña «Proceso» (`Api.proceso_actual`): foto del estado vivo (`snapshot.procesos` por
  // organizar|resultado|crudos: estado, fase, hechos/total, por_pb, fichero_actual, eta, mbps,
  // fallidas), `vivo`, `cola_subidas` ({pendientes[]}) y `cola_organizar` (= colaListar).
  // colaSubidasQuitar/Reintentar actúan sobre un job de `cola_subidas` -> {ok, error?}.
  procesoActual: () => call('proceso_actual'),
  colaSubidasQuitar: (id) => call('cola_subidas_quitar', id),
  colaSubidasReintentar: (id) => call('cola_subidas_reintentar', id),
  // Lectura sincrónica del estadillo para el modal previo (pilotos, dron,
  // nº de vuelos, franjas horarias). Devuelve el dict de info o {error}.
  readEstadilloInfo: (path) => call('read_estadillo_info', path),
  // Calendario del modal previo a Ejecutar: {ok, vuelos(dron, piloto), libres, ...} o {ok:false, error}.
  // `advanced`: el mismo panel avanzado del run (sufijos T/RGB, desfase) para clasificar como el índice.
  calendarioPrevio: (origen, estadillo, advanced) => call('calendario_previo', origen, estadillo, advanced ?? null),
  // Variante en streaming: devuelve {started} al instante (o {started:false, error}); el esqueleto,
  // los parciales y el resultado llegan por `onCalendarioPrevio` (kind esqueleto|parcial|done|error).
  calendarioPrevioIniciar: (origen, estadillo, advanced, reqId) =>
    call('calendario_previo_iniciar', origen, estadillo, advanced ?? null, reqId ?? null),
  calendarioPrevioCancelar: () => call('calendario_previo_cancelar'),
  // Autodetección del sufijo de separación desde los nombres de la carpeta
  // origen (DJI: térmicas `_T`). Devuelve {ok, thermal, rgb, tokens, total}.
  detectSuffixes: (origen) => call('detect_suffixes', origen),
  // Variante en hilo de detectSuffixes: no bloquea la ventana en carpetas
  // grandes. Devuelve {started} al instante; el resultado llega por el
  // evento `atom:analisis` (kind 'done'), el avance por kind 'scan'.
  detectSuffixesStart: (origen) => call('detect_suffixes_start', origen),
  analisisCancel: () => call('analisis_cancel'),
  analisisReset: () => call('analisis_reset'),
  // ¿La carpeta de salida está vacía? Feedback previo al arrancar (el backend
  // igualmente rechaza no-vacía). Devuelve {exists, empty, count}.
  folderIsEmpty: (path, origen) => call('folder_is_empty', path, origen || ''),
  // Fotos fuera de rango del estadillo (`atom_core/sin_colocar.py`). Listar devuelve
  // {ok, destino, grupos[], filas[], zona_horaria} | {ok:false, error}; las horas
  // van en hora EXIF del dron. Asignar: `fila` entero, o null = dejar en SIN_ORDENAR.
  // `destino` vacio = el del ultimo run.
  sinColocarListar: (destino, incluirFotos) =>
    call('sin_colocar_listar', destino || '', !!incluirFotos),
  sinColocarAsignar: (grupoId, fila, destino) =>
    call('sin_colocar_asignar', grupoId, fila ?? null, destino || ''),
  // Revisión del índice (calendario de fotos sin colocar): mismas funciones que la ruta HTTP
  // `/api/control/revision/*`. `destino` vacío = el del último run.
  revisionIndiceEstado: () => call('revision_indice_estado'),
  revisionIndiceCalendario: (destino) => call('revision_indice_calendario', destino || ''),
  revisionIndiceAsignar: (claves, fila, destino) =>
    call('revision_indice_asignar', claves, fila ?? null, destino || ''),
  revisionIndiceAceptar: (ids, destino) => call('revision_indice_aceptar', ids, destino || ''),
  revisionIndiceLatido: () => call('revision_indice_latido'),
  revisionIndiceGuardarEspera: (minutos) => call('revision_indice_guardar_espera', minutos),
  revisionIndiceContinuar: (modo) => call('revision_indice_continuar', modo),
  // Configuración persistente: ruta de ThermoViewer.exe + % de recorte RGB por
  // modelo de dron. read devuelve {ruta_thermoviewer, percentage_by_models (override), recortes_efectivos, recortes_tabla};
  // write persiste y devuelve {ok, path} | {ok:false, error}.
  readConfig: () => call('read_config'),
  writeConfig: (data) => call('write_config', data),
  // Aceleración gráfica (WebView2/Qt). renderEstado devuelve {modo:
  // 'auto'|'gpu'|'software', pendiente, fallos, activa}; renderConfirmar la
  // llama la propia UI en cuanto pinta su primer frame (si no se llama, el
  // siguiente arranque asume pantalla negra y degrada a software);
  // renderSetModo cambia el modo para el próximo arranque: {ok, reiniciar:
  // true} | {ok:false, error}.
  renderEstado: () => call('render_estado'),
  renderConfirmar: () => call('render_confirmar'),
  renderSetModo: (modo) => call('render_set_modo', modo),
  // Actualizaciones (GitHub Releases). appVersion devuelve {version, platform};
  // checkUpdate {ok, update_available, current, latest, notes, asset_url,
  // asset_size, can_install}; downloadUpdate arranca la descarga (el progreso
  // llega por el evento `atom:update`); installUpdate lanza el instalador
  // silencioso, que cierra y reabre la app.
  appVersion: () => call('app_version'),
  checkUpdate: () => call('check_update'),
  downloadUpdate: (url, size) => call('download_update', url, size ?? 0),
  installUpdate: (path) => call('install_update', path ?? null),
  // Último aviso "hay versión nueva" cacheado del chequeo automático de
  // arranque, o null. El modal que llega tarde (tras el login) lo consulta al
  // montarse por si el evento `atom:update` ya se disparó al vacío.
  getUltimoUpdate: () => call('get_ultimo_update'),
  // Resultado del ultimo chequeo automatico, INCLUIDOS los fallos: {ok, error?,
  // current, latest, update_available, cuando} o {pendiente:true} si aun no ha
  // corrido ninguno. Es lo unico que permite ver por que el updater no avisa.
  estadoUpdate: () => call('estado_update'),
  // Subida al bucket «datos para organizar». cloudStatus devuelve
  // {configured, logged_in, email, bucket, help?}; cloudLogin abre el navegador
  // y responde por el evento `atom:cloud`; cloudPrepare {ok, prefix, files,
  // bytes, existing}; cloudUpload arranca la subida (progreso por `atom:cloud`).
  // cloudInspecciones devuelve el catálogo {ok, inspecciones[], origen, error}.
  // `origen` dice de dónde salió y hay que enseñarlo: 'api' es ATOM Suite (al
  // día), 'bucket' es el `_inspecciones.json` de respaldo (se genera a mano y
  // puede estar viejo) y 'cache' es la última descarga local. El prefijo
  // destino ya NO se deriva del nombre de la carpeta: lo manda la UI con la
  // inspección elegida.
  // cloudStatus dice lo que se sabe SIN red (hay token guardado y de quién);
  // cloudVerify pregunta a Google si ese token sigue sirviendo y contesta por
  // el evento `atom:cloud` (kind 'session'). Son dos cosas distintas y la UI
  // las enseña por separado: «sesión recordada» no es «sesión válida».
  // `cloud_status` puede traer ademas `pairing: true`: senal de que este
  // equipo (Raspberry Pi) solo puede identificarse por vinculo QR con el
  // movil, nunca abriendo un navegador propio a Google. cloudPairStart arranca
  // un vinculo nuevo ({ok, pair_id, url, expires_in} | {ok:false, error});
  // cloudPairPoll consulta su estado ({estado: 'pendiente'|'expirado'|'listo',
  // email?}) — con 'listo' la sesion YA esta activa por dentro, la UI solo
  // tiene que refrescar `cloudStatus`.
  cloudStatus: () => call('cloud_status'),
  cloudVerify: () => call('cloud_verify'),
  cloudComprobar: () => call('cloud_comprobar'),
  cloudPendientes: () => call('cloud_pendientes'),
  cloudDrenar: () => call('cloud_drenar'),
  cloudLogin: () => call('cloud_login'),
  cloudLogout: () => call('cloud_logout'),
  // Login usuario+contraseña (modo adicional a Google). Misma forma de
  // respuesta que cloudLogin.
  cloudLoginPassword: (usuario, password) => call('cloud_login_password', usuario, password),
  cloudPairStart: () => call('cloud_pair_start'),
  cloudPairPoll: (pairId) => call('cloud_pair_poll', pairId),
  // PIN local del kiosco (dispositivo, no usuario). El backend nunca
  // devuelve el hash: solo {ok, hay_pin, bloqueado, espera_segundos}.
  pinEstado: () => call('pin_estado'),
  pinFijar: (nuevo) => call('pin_fijar', nuevo),
  pinVerificar: (pin) => call('pin_verificar', pin),
  pinCambiar: (actual, nuevo) => call('pin_cambiar', actual, nuevo),
  // Telemetria de un intento completo de PIN (ver KioskLock.jsx), para saber
  // en campo si reaparece el fallo "PIN correcto falla al primer intento".
  // Fire-and-forget: el llamador debe tragar el error, nunca bloquear la UI.
  // NUNCA lleva los digitos del PIN ni su longitud/composicion.
  pinTelemetria: (datos) => call('pin_telemetria', datos),
  // Si Python descarta la sesión (401), se avisa con un evento para que App
  // refresque la sesión y reaparezca la pantalla de entrada (vale para todo
  // consumidor del catálogo).
  cloudInspecciones: async () => {
    const r = await call('cloud_inspecciones')
    if (r && r.auth_invalida) window.dispatchEvent(new CustomEvent('atom:auth-invalida'))
    return r
  },
  // Sugerencia de inspección por carpeta + estadillo (ruta, lista de rutas o ''):
  // {estado: 'unica'|'varias'|'ninguna'|'conflicto'|'error', prefijo?, candidatos[], motivo?, mensaje?}
  inspeccionSugerir: (carpeta, estadilloPath) =>
    call('inspeccion_sugerir', carpeta, estadilloPath || ''),
  cloudPrepare: (folder, prefix) => call('cloud_prepare', folder, prefix ?? null),
  cloudPrepareStart: (folder, prefix) => call('cloud_prepare_start', folder, prefix ?? null),
  cloudUpload: (folder, force, prefix, inspeccionId, confirmarSubidaExtra) =>
    call('cloud_upload', folder, force ?? false, prefix ?? null, inspeccionId ?? null,
        confirmarSubidaExtra ?? false),
  cloudCancel: () => call('cloud_cancel'),
  // Subida del RESULTADO organizado a plantas_pv_nl (atom_core/subida_resultado.py).
  // Progreso por el canal propio `atom:resultado` (onResultado), nunca por `atom:cloud`.
  resultadoSubir: (folder, inspeccionId, modo, seguirEnNormal, forzar) =>
    call('resultado_subir', folder, inspeccionId ?? null, modo ?? 'urgencia', seguirEnNormal ?? false,
      ...(forzar ? [true] : [])),
  resultadoCancelar: () => call('resultado_cancelar'),
  resultadoEncadenar: (activo) => call('resultado_encadenar', Boolean(activo)),
  // Credencial de subida: {ok, reason?}. Sin ok no se puede publicar (se muestra reason).
  resultadoCredencial: () => call('resultado_credencial'),
  // Checks previos a subir: [{id, titulo, estado:'ok'|'aviso'|'error'|'no_comprobable', detalle}].
  // Corre en un hilo del backend (`resultado_prechequeo_start`): sin plazo total, solo se rechaza
  // si no llega ningún evento en TIMEOUT_PRECHEQUEO_SIN_EVENTO_MS. `onProgreso` (opcional) recibe
  // {check_id, etiqueta, i, n, estado:'en_curso'|'ok'|'aviso'|'error'|'no_comprobable', t_s} por paso.
  resultadoPrechequeo: (destino, onProgreso) =>
    new Promise((resolve, reject) => {
      const token = `${Date.now()}-${++_tokenPrechequeo}`
      let timer = null
      let actual = 'inicio'
      const quitar = () => {
        window.removeEventListener('atom:resultado', escucha)
        if (timer) clearTimeout(timer)
      }
      const armar = () => {
        if (timer) clearTimeout(timer)
        timer = setTimeout(() => {
          quitar()
          reject(new Error(`Prechequeo sin respuesta ${TIMEOUT_PRECHEQUEO_SIN_EVENTO_MS / 1000} s en ${actual}`))
        }, TIMEOUT_PRECHEQUEO_SIN_EVENTO_MS)
      }
      function escucha(e) {
        const d = e.detail
        if (!d || d.token !== token) return
        if (d.kind === 'prechequeo_progreso') {
          actual = d.etiqueta || d.check_id || actual
          armar()
          if (typeof onProgreso === 'function') {
            const { kind: _k, token: _t, ...resto } = d
            try { onProgreso(resto) } catch { /* el progreso nunca rompe el prechequeo */ }
          }
        } else if (d.kind === 'prechequeo') {
          quitar()
          if (d.error) reject(new Error(d.error))
          else resolve(d.resultado)
        }
      }
      window.addEventListener('atom:resultado', escucha)
      armar()
      call('resultado_prechequeo_start', destino, token)
        .then((r) => {
          if (!r || r.started === false) {
            quitar()
            reject(new Error((r && r.reason) || 'No se pudo iniciar el prechequeo.'))
          }
        })
        .catch((err) => { quitar(); reject(err) })
    }),
  // Qué hay ya en el bucket para esa inspección: {existe, n_objetos, bytes, sobrescribe[], detalle}.
  // Corre en un hilo del backend (el listado del bucket puede tardar y bloqueaba la UI); el
  // resultado llega por `atom:resultado` {kind:'destino', token, ...} y aquí se resuelve la promesa.
  // `signal` (AbortSignal, opcional) cancela la espera: quita el listener y rechaza con AbortError.
  // Sin respuesta en TIMEOUT_DESTINO_MS también se quita el listener y se rechaza (error visible).
  resultadoInspeccionarDestino: (destino, inspeccionId, signal) =>
    new Promise((resolve, reject) => {
      const token = `${Date.now()}-${++_tokenDestino}`
      let timer = null
      const quitar = () => {
        window.removeEventListener('atom:resultado', escucha)
        if (timer) clearTimeout(timer)
        if (signal) signal.removeEventListener('abort', abortar)
      }
      function escucha(e) {
        const d = e.detail
        if (!d || d.kind !== 'destino' || d.token !== token) return
        quitar()
        const { kind: _k, token: _t, ...resto } = d
        resolve(resto)
      }
      function abortar() {
        quitar()
        const err = new Error('Inspección del destino cancelada.')
        err.name = 'AbortError'
        reject(err)
      }
      if (signal?.aborted) return abortar()
      if (signal) signal.addEventListener('abort', abortar)
      window.addEventListener('atom:resultado', escucha)
      timer = setTimeout(() => {
        quitar()
        reject(new Error(`El backend no respondió a la inspección del destino en ${TIMEOUT_DESTINO_MS / 1000} s.`))
      }, TIMEOUT_DESTINO_MS)
      call('resultado_inspeccionar_destino_start', destino, inspeccionId ?? null, token)
        .then((r) => {
          if (!r || r.started === false) {
            quitar()
            reject(new Error((r && r.reason) || 'No se pudo iniciar la inspección del destino.'))
          }
        })
        .catch((err) => { quitar(); reject(err) })
    }),
  // Encadenada tras una subida al bucket completada con éxito, solo en el
  // destino «nube» (Task cablear PanelSubida): lanza la organización del lado
  // servidor. Fail-open: {ok:false, error} NO significa que la subida haya
  // fallado, solo que no se pudo arrancar la organización automática.
  cloudOrganizar: (inspeccionId) => call('cloud_organizar', inspeccionId ?? null),
  // Ubicación canónica del estadillo en el bucket (independiente de organizar
  // y de la subida de jornada). estadilloValidar es síncrono y no sube nada:
  // devuelve {ok, error, vuelos_detectados, filas_con_problemas} para enseñar
  // qué se ha entendido ANTES de permitir subir. estadilloSubir arranca la
  // subida en background (progreso por `atom:cloud`, `scope: 'estadillo'`) y
  // el primer argumento es el PREFIJO de la inspección elegida (no una carpeta
  // local): internamente se pasa a `prefijo_desde_carpeta`, igual que
  // `cloudUpload`/`cloudPrepare`.
  estadilloValidar: (rutas) => call('estadillo_validar', rutas),
  estadilloSubir: (prefijo, rutas) => call('estadillo_subir', prefijo, rutas),
  // Detecta si la inspección ya tiene un estadillo subido en el bucket.
  // Fail-open: {existe, error} — con `error` relleno se trata como `existe:
  // false` sin bloquear al operador (ver App.jsx, useEffect sobre `prefijo`).
  estadilloExistente: (prefijo) => call('estadillo_existente', prefijo),
  // Baja a disco el/los estadillo(s) ya subidos de esa inspección (contraparte
  // de lectura de `estadilloSubir`). SOLO escritorio: no está en
  // `METODOS_EXPUESTOS` de `webserver.py`, así que en modo servidor (Pi) esta
  // llamada ni siquiera resuelve. Devuelve {ok, rutas:[{ruta, nombre}], error}.
  estadilloBajarNube: (prefijo) => call('estadillo_bajar_nube', prefijo),
  // Escanea una carpeta (2 niveles) y devuelve los estadillos que encuentra YA
  // resumidos: {rutas, n_estadillos, info, error}, con `info` = el mismo objeto
  // de `read_estadillo_info` (fechas, pilotos, drones, num_vuelos...). No
  // encontrar ninguno no es un error: `n_estadillos: 0`, `info: null`.
  // `incluirRecibidos` (opcional, solo `PasoEstadillo.jsx` en escritorio): si
  // es `true` suma como candidatos los CSV/XLSX sueltos en la carpeta de
  // "Estadillo Digital" recibidos por LAN (`estadillos_recibidos_dir()`), no
  // solo los de la carpeta del vuelo. El kiosco nunca lo pasa.
  estadillosDetectar: (carpeta, incluirRecibidos) =>
    call('estadillos_detectar', carpeta, incluirRecibidos ?? false),
  // Variante en hilo de estadillosDetectar: no bloquea la ventana en carpetas
  // grandes. Devuelve {started} al instante; el resultado llega por el
  // evento `atom:analisis` (scope 'estadillos', kind 'done').
  estadillosDetectarStart: (carpeta) => call('estadillos_detectar_start', carpeta),
  // Modo «recibir del portátil»: en vez de elegir el fichero a mano, se
  // espera a que otro equipo de la misma red (`organizer.local`) lo envíe.
  // `estadilloEsperaIniciar` arranca la espera para la inspección elegida;
  // `estadilloEsperaEstado` se poll-ea desde `EsperaEstadillo` cada 2 s y
  // devuelve {esperando, inspeccion, fotos:{total, primera, ultima,
  // calculando}, recibido, rutas, errores}. Al ver `recibido:true` el front
  // toma `rutas` y sigue por el mismo camino de validación que un CSV
  // elegido a mano.
  estadilloEsperaIniciar: (carpeta, inspeccion) => call('estadillo_espera_iniciar', carpeta, inspeccion),
  estadilloEsperaCancelar: () => call('estadillo_espera_cancelar'),
  estadilloEsperaEstado: () => call('estadillo_espera_estado'),
  // Cambia la carpeta de la espera EN CURSO sin tocar su caducidad ni
  // reiniciarla (a diferencia de volver a llamar `estadilloEsperaIniciar`):
  // pensado para arrancar la espera sin carpeta y elegirla después, o para
  // cambiarla mientras se sigue esperando. `carpeta` a `null`/`undefined` la
  // quita (vuelve a quedar sin carpeta seleccionada).
  estadilloEsperaCarpeta: (carpeta) => call('estadillo_espera_carpeta', carpeta ?? null),
  // Estado único de la carpeta de trabajo en el servidor: lo leen las rutas
  // remotas `/api/control/*` (el portátil elige carpeta/lanza organizar sin
  // tocar la pantalla del kiosco). `null` la limpia. El propio backend emite
  // el evento `atom:control_carpeta` cuando la fija por esa vía remota (ver
  // `onControlCarpeta` más abajo); esta llamada es la dirección contraria,
  // desde el kiosco hacia el servidor.
  carpetaTrabajoFijar: (carpeta) => call('carpeta_trabajo_fijar', carpeta ?? null),
  // Apaga o reinicia el EQUIPO (la Pi), no la app. `modo` in {poweroff,
  // reboot}; el backend valida y no necesita sudo (polkit).
  sistemaApagar: (modo) => call('sistema_apagar', modo),
  // App «Red» del kiosco (KioskRed.jsx): escaneo y conexión WiFi.
  // redListar devuelve {ok, actual: string|null, redes:[{ssid, senal:0-100,
  // segura, activa}]} | {ok:false, error}. redConectar {ok:true} | {ok:false,
  // error}; `password` va a null en redes abiertas (sin segura).
  redListar: () => call('red_listar'),
  redConectar: (ssid, password) => call('red_conectar', ssid, password ?? null),
  // Hotspot ATOM-Organizer para que el movil entre a la webui sin router
  // (pantalla del kiosco). redApEstado devuelve {ok, activo, ssid, password,
  // ip, token} | {ok:false, error}. redApActivar levanta el AP y programa su
  // autoapagado a los 600 s: {ok, ssid, password, ip:'10.42.0.1', token} |
  // {ok:false, error}. redApDesactivar lo apaga y restaura la wifi previa:
  // {ok:true} | {ok:false, error}.
  redApEstado: () => call('red_ap_estado'),
  // redConexion devuelve {ok, tipo: 'wifi'|'cable'|'ninguna', ssid, senal:
  // 0-100|null, ip} | {ok:false, error}. Consumido por `EstadoRed.jsx`.
  redConexion: () => call('red_conexion'),
  redApActivar: () => call('red_ap_activar'),
  redApDesactivar: () => call('red_ap_desactivar'),
  // discoEstado devuelve {ok, conectado: bool} | {ok:false, error}. Consumido
  // por `BarraEstado.jsx`.
  discoEstado: () => call('disco_estado'),
  // Historial de procesos (`logs/HistorialRuns.jsx`). logsListar devuelve
  // {ok, runs:[{nombre, fecha, planta, task, origen, destino, estadillo,
  // version, bytes, errores, estado: 'ok'|'error'|'incompleto', duracion}],
  // error?} — sin volcar ningún log entero. logsLeer(nombre) devuelve
  // {ok, texto, truncado, bytes} | {ok:false, error} — `nombre` DEBE ser el
  // basename tal cual lo devolvió logsListar (el backend rechaza rutas).
  // logsCarpeta devuelve {ok, ruta} | {ok:false, error}.
  // Prevuelo de «Girar TIFF»: {ok, aplica, total, horizontales, verticales, ilegibles} | {ok:false, error}.
  tiffPrevueloGiro: (carpeta, giro) => call('tiff_prevuelo_giro', carpeta, giro),
  logsListar: () => call('logs_listar'),
  logsLeer: (nombre) => call('logs_leer', nombre),
  logsCarpeta: () => call('logs_carpeta'),
  // Selector de perfiles tipo Netflix en la pantalla de entrada: varias
  // cuentas Google (o el invitado) pueden haber iniciado sesión antes en este
  // mismo equipo, y el backend recuerda su credencial para no repetir el
  // consentimiento de Google en cada cambio de usuario. listarPerfiles
  // devuelve [{email, nombre, picture, modo, tiene_credencial}] (picture ya
  // resuelta como data URI, o ''). activarPerfil intenta reusar la
  // credencial guardada: {ok:true} si sigue sirviendo, {ok:false} si ha
  // caducado (la UI debe caer a un login de Google normal). borrarPerfil
  // olvida el perfil (y su credencial) del equipo.
  listarPerfiles: () => call('listar_perfiles'),
  activarPerfil: (email) => call('activar_perfil', email),
  borrarPerfil: (email) => call('borrar_perfil', email),
  // Sesión remota (SSH/benchmark) usando la máquina en este momento. Sin
  // argumentos. Devuelve {activa, motivo, desde} — la UI se bloquea con un
  // overlay (`SesionRemota.jsx`) mientras `activa` sea true.
  sesionRemota: () => call('sesion_remota'),
}

// Reenvia errores del front al log de Python (`Api.log_front`) para poder
// diagnosticar por SSH. Fire-and-forget; no-op sin pywebview (tests, navegador).
export function logFront(nivel, mensaje, detalle) {
  try {
    const fn = window.pywebview?.api?.log_front
    if (typeof fn !== 'function') return
    const r = fn(String(nivel || 'error'), String(mensaje ?? ''), detalle == null ? null : String(detalle))
    if (r && typeof r.catch === 'function') r.catch(() => {})
  } catch {
    // nunca romper por el log
  }
}

// Python empuja progreso del pipeline con:
//   window.dispatchEvent(new CustomEvent('atom:progress', {detail: {...}}))
// detail = { kind, text?, value?, data? }
//   kind 'log'|'summary' -> text
//   kind 'progress'      -> value (% de la fase activa)
//   kind 'plant'         -> text (nombre de planta, título del modal)
//   kind 'plan'          -> data (list[str] de fases activas)
//   kind 'phase'         -> data ({index, total, name})
//   kind 'stats'         -> data ({phase_index, phase_name, done, total, rgb,
//                           termica, rot270, rot90, rot_none}) — imágenes
//                           analizadas de la fase y rotaciones del run
//   kind 'done'|'error'  -> (error trae text)
export function onProgress(handler) {
  const wrapped = (e) => handler(e.detail)
  window.addEventListener('atom:progress', wrapped)
  return () => window.removeEventListener('atom:progress', wrapped)
}

// Eventos del updater (Python → JS), canal aparte del progreso del pipeline:
//   kind 'available'  -> data (resultado de check_update)
//   kind 'progress'   -> value (%), done, total (bytes)
//   kind 'downloaded' -> path del instalador en %TEMP%
//   kind 'error'      -> text
export function onUpdate(handler) {
  const wrapped = (e) => handler(e.detail)
  window.addEventListener('atom:update', wrapped)
  return () => window.removeEventListener('atom:update', wrapped)
}

// Eventos de la subida al bucket (Python → JS), canal propio:
//   kind 'login'   -> ok, email | text (error)
//   kind 'session' -> ok (la sesión guardada sigue valiendo), email,
//                     validada_en (epoch), text (motivo si ok=false)
//   kind 'start' -> files, bytes, prefix
//   kind 'log'   -> text (línea ya formateada por cloud_upload)
//   kind 'done'  -> ok, uploaded, skipped, bytes, elapsed, mbps, failed[]
//   kind 'error' -> text
export function onCloud(handler) {
  const wrapped = (e) => handler(e.detail)
  window.addEventListener('atom:cloud', wrapped)
  return () => window.removeEventListener('atom:cloud', wrapped)
}

// Eventos de la subida del resultado (Python → JS), canal propio `atom:resultado`:
//   kind 'start'  -> modo
//   kind 'estado' -> modo, fase ('urgentes'|'resto'), urgentes{hechos,total}, resto{hechos,total}, mbps, eta
//   kind 'done'   -> ok, estado ('ok'|'incompleta'|'cancelada'), motivo (si no ok), pbs_faltantes[], csv_faltantes[],
//                    manifiesto_error, cancelled, modo, continua, urgentes, resto, conflictos[[ruta,motivo]],
//                    fallidas[[ruta,error]], avisos[], sin_clasificar, sin_clasificar_lista[{ruta,motivo}],
//                    csv_nombre_invalido[], pb_sin_vuelo[], sin_terminar{n,pbs}
//   kind 'aviso' / 'error' -> text
export function onResultado(handler) {
  const wrapped = (e) => handler(e.detail)
  window.addEventListener('atom:resultado', wrapped)
  return () => window.removeEventListener('atom:resultado', wrapped)
}

// Eventos del análisis en hilo (Python → JS), canal propio:
//   kind 'scan'      -> scope, done (imágenes escaneadas, cada 250)
//   kind 'done'      -> scope, data (dict exacto de detect_suffixes /
//                       cloud_prepare / estadillos_detectar según scope)
//   kind 'error'     -> scope, text
//   kind 'cancelled' -> scope
// scope 'estadillos' no emite 'scan' (estadillos_detectar_start no reporta
// avance): solo llegan 'done' o 'error'.
export function onAnalisis(handler) {
  const wrapped = (e) => handler(e.detail)
  window.addEventListener('atom:analisis', wrapped)
  return () => window.removeEventListener('atom:analisis', wrapped)
}

// Calendario previo en streaming (`calendarioPrevioIniciar`): eventos `atom:analisis` con
// scope 'calendario_previo' y `req_id` (el de la petición). kind 'esqueleto' | 'parcial' | 'done'
// -> data (modelo del calendario, acumulado); kind 'error' -> text. Devuelve la baja.
export function onCalendarioPrevio(handler) {
  return onAnalisis((d) => {
    if (d && d.scope === 'calendario_previo') handler(d)
  })
}

// El portátil fija la carpeta de trabajo del kiosco por `/api/control/carpeta`
// (remoto, sin tocar la pantalla): el servidor lo refleja con este evento para
// que el kiosco actualice su carpeta elegida como si hubiera sido un toque en
// pantalla. detail = { path }.
export function onControlCarpeta(handler) {
  const wrapped = (e) => handler(e.detail)
  window.addEventListener('atom:control_carpeta', wrapped)
  return () => window.removeEventListener('atom:control_carpeta', wrapped)
}

// El portátil también dispara acciones "como si las hiciera una persona"
// delante del kiosco (login, elegir carpeta, organizar, cancelar): el
// servidor las refleja con este evento para que la pantalla las VISUALICE
// (rellenar el PIN paso a paso, marco de "control remoto activo"…), no solo
// para que surtan efecto en silencio. detail = { accion, path? }.
export function onControlUi(handler) {
  const wrapped = (e) => handler(e.detail)
  window.addEventListener('atom:control_ui', wrapped)
  return () => window.removeEventListener('atom:control_ui', wrapped)
}
