"use strict";

// Panel de motion-recorder. Sin dependencias.

const ESCALARES = ["MOTION_THRESHOLD", "MOTION_CONFIRM", "MOTION_END_SECONDS", "PRE_ROLL", "POST_ROLL"];
const PUNTOS = 120;            // segundos de historial en la gráfica
const estado = {
  config: null,
  camaras: {},
  clips: [],
  retencion: null,
  clipActual: null,
  borrando: new Set(),         // rutas con un borrado en curso
  firmaEventos: "",
  erroresClips: [],
};

const $ = (sel, raiz = document) => raiz.querySelector(sel);
const el = (etiqueta, clase, texto) => {
  const n = document.createElement(etiqueta);
  if (clase) n.className = clase;
  if (texto !== undefined) n.textContent = texto;
  return n;
};

async function api(ruta, opciones = {}) {
  const r = await fetch(ruta, {
    credentials: "same-origin",
    ...opciones,
    headers: { "X-Panel": "1", ...(opciones.body ? { "Content-Type": "application/json" } : {}) },
  });
  let datos = null;
  try { datos = await r.json(); } catch (_) { /* sin cuerpo JSON */ }
  if (!r.ok) {
    const error = new Error((datos && datos.error) || `HTTP ${r.status}`);
    error.status = r.status;
    throw error;
  }
  return datos;
}

function mensaje(texto, tipo = "") {
  const m = $("#mensaje");
  m.textContent = texto;
  m.className = `mensaje ${tipo}`;
}

// Colores del tema activo (variables CSS), para dibujar en los canvas.
function color(nombre) {
  return getComputedStyle(document.documentElement).getPropertyValue(`--${nombre}`).trim();
}

// Color fijo por cámara (por su posición en la configuración).
function claseCamara(titulo) {
  const lista = (estado.config && estado.config.camaras) || [];
  let i = lista.indexOf(titulo);
  if (i < 0) i = [...titulo].reduce((h, c) => (h * 31 + c.charCodeAt(0)) >>> 0, 7);
  return `cam-${i % 6}`;
}

function icono(caminos, ancho = 18) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", String(ancho));
  svg.setAttribute("height", String(ancho));
  svg.setAttribute("aria-hidden", "true");
  for (const d of caminos) {
    const p = document.createElementNS(ns, "path");
    p.setAttribute("d", d);
    p.setAttribute("fill", "none");
    p.setAttribute("stroke", "currentColor");
    p.setAttribute("stroke-width", "2");
    p.setAttribute("stroke-linecap", "round");
    p.setAttribute("stroke-linejoin", "round");
    svg.appendChild(p);
  }
  return svg;
}
const PAPELERA = ["M3 6h18", "M8 6V4h8v2", "M6 6l1 14h10l1-14", "M10 10v7", "M14 10v7"];
const CANDADO = ["M6 11h12v10H6z", "M8 11V7a4 4 0 0 1 8 0v4"];

// Un clip se identifica por su destino (normal o cifrado) y su ruta.
const clave = (c) => `${c.destino}|${c.ruta}`;

// ---------------------------------------------------------------- arranque
document.addEventListener("DOMContentLoaded", () => {
  for (const b of document.querySelectorAll(".pestana")) {
    b.addEventListener("click", () => { location.hash = b.dataset.vista; });
  }
  window.addEventListener("hashchange", mostrarVista);
  mostrarVista();

  for (const b of document.querySelectorAll(".tema button")) {
    b.addEventListener("click", () => window.mrTema.elegir(b.dataset.opcion));
  }
  marcarTema();
  document.addEventListener("mr-tema", () => {
    marcarTema();
    for (const cam of Object.values(estado.camaras)) { pintarZonas(cam); pintarGrafica(cam); }
  });

  $("#guardar").addEventListener("click", guardar);
  $("#actualizar-clips").addEventListener("click", () => cargarClips(true));
  $("#filtro-camara").addEventListener("change", pintarClips);
  $("#filtro-dia").addEventListener("change", pintarClips);
  $("#video-borrar").addEventListener("click", () => estado.clipActual && borrarClip(estado.clipActual));
  $("#cifrar").addEventListener("change", cambiarCifrado);
  iniciar();
});

function marcarTema() {
  const elegido = window.mrTema.elegido();
  for (const b of document.querySelectorAll(".tema button")) {
    b.setAttribute("aria-pressed", String(b.dataset.opcion === elegido));
  }
}

function mostrarVista() {
  const vista = location.hash === "#clips" ? "clips" : "detector";
  document.querySelectorAll(".pestana").forEach((x) => {
    const activa = x.dataset.vista === vista;
    x.classList.toggle("activa", activa);
    x.setAttribute("aria-current", activa ? "page" : "false");
  });
  document.querySelectorAll(".vista").forEach((v) => v.classList.toggle("oculta", v.id !== `vista-${vista}`));
  // El video no debe seguir sonando en una pestaña que no se ve.
  if (vista !== "clips") $("#video").pause();
  if (vista === "clips" && !estado.clips.length) cargarClips();
}

async function iniciar() {
  try {
    estado.config = await api("/api/config");
  } catch (e) {
    mensaje(`No se pudo leer la configuración: ${e.message}`, "error");
    return;
  }
  for (const c of ESCALARES) $(`#g-${c}`).value = estado.config[c];
  pintarCifrado();
  for (const titulo of estado.config.camaras) crearCamara(titulo);
  if (estado.clips.length) pintarClips();   // colores por cámara, ya con la configuración
  setInterval(actualizarEstado, 1000);
  setInterval(refrescarImagenes, 5000);
  setInterval(cargarEventos, 30000);
  actualizarEstado();
  cargarEventos();
}

// ---------------------------------------------------------------- cámaras
function crearCamara(titulo) {
  const nodo = $("#plantilla-camara").content.firstElementChild.cloneNode(true);
  nodo.classList.add(claseCamara(titulo));
  $(".nombre", nodo).textContent = titulo;
  $("img", nodo).alt = `Imagen de la cámara ${titulo}`;
  const umbral = $(".umbral", nodo);
  if (estado.config.umbrales[titulo]) umbral.value = estado.config.umbrales[titulo];
  const cam = {
    titulo, nodo, umbral,
    img: $("img", nodo),
    lienzo: $("canvas.zonas", nodo),
    grafica: $("canvas.grafica", nodo),
    zonas: (estado.config.mascaras[titulo] || []).map((z) => z.slice()),
    historial: [],
    arrastre: null,
  };
  estado.camaras[titulo] = cam;
  $("#camaras").appendChild(nodo);

  cam.img.addEventListener("load", () => pintarZonas(cam));
  cam.img.addEventListener("error", () => pintarZonas(cam));
  umbral.addEventListener("input", () => pintarGrafica(cam));
  $(".quitar-zonas", nodo).addEventListener("click", () => { cam.zonas = []; pintarZonas(cam); });
  prepararDibujo(cam);
  refrescarImagen(cam);
  new ResizeObserver(() => { pintarZonas(cam); pintarGrafica(cam); }).observe(nodo);
}

function refrescarImagen(cam) {
  cam.img.src = `/api/imagen/${encodeURIComponent(cam.titulo)}?t=${Date.now()}`;
}
function refrescarImagenes() {
  if ($("#vista-detector").classList.contains("oculta")) return;
  Object.values(estado.camaras).forEach(refrescarImagen);
}

function umbralDe(cam) {
  const propio = parseInt(cam.umbral.value, 10);
  return Number.isFinite(propio) ? propio : parseInt($("#g-MOTION_THRESHOLD").value, 10) || 0;
}

// --- zonas ignoradas (en % de la imagen, enteros 0-100)
function posicion(cam, ev) {
  const r = cam.lienzo.getBoundingClientRect();
  return {
    x: Math.min(100, Math.max(0, ((ev.clientX - r.left) / r.width) * 100)),
    y: Math.min(100, Math.max(0, ((ev.clientY - r.top) / r.height) * 100)),
  };
}

function prepararDibujo(cam) {
  const c = cam.lienzo;
  c.addEventListener("pointerdown", (ev) => {
    c.setPointerCapture(ev.pointerId);
    cam.arrastre = { inicio: posicion(cam, ev), fin: posicion(cam, ev) };
  });
  c.addEventListener("pointermove", (ev) => {
    if (!cam.arrastre) return;
    cam.arrastre.fin = posicion(cam, ev);
    pintarZonas(cam);
  });
  c.addEventListener("pointerup", (ev) => {
    if (!cam.arrastre) return;
    const { inicio } = cam.arrastre;
    const fin = posicion(cam, ev);
    cam.arrastre = null;
    if (Math.abs(fin.x - inicio.x) < 1 && Math.abs(fin.y - inicio.y) < 1) {
      // clic: quitar la zona que contiene el punto (la última dibujada primero)
      for (let i = cam.zonas.length - 1; i >= 0; i--) {
        const [x, y, w, h] = cam.zonas[i];
        if (fin.x >= x && fin.x <= x + w && fin.y >= y && fin.y <= y + h) {
          cam.zonas.splice(i, 1);
          break;
        }
      }
    } else {
      const x = Math.floor(Math.min(inicio.x, fin.x));
      const y = Math.floor(Math.min(inicio.y, fin.y));
      const w = Math.max(1, Math.min(100 - x, Math.ceil(Math.max(inicio.x, fin.x)) - x));
      const h = Math.max(1, Math.min(100 - y, Math.ceil(Math.max(inicio.y, fin.y)) - y));
      cam.zonas.push([x, y, w, h]);
    }
    pintarZonas(cam);
  });
}

function ajustarLienzo(c) {
  const escala = window.devicePixelRatio || 1;
  const w = Math.round(c.clientWidth * escala);
  const h = Math.round(c.clientHeight * escala);
  if (c.width !== w) c.width = w;
  if (c.height !== h) c.height = h;
  return escala;
}

function pintarZonas(cam) {
  const c = cam.lienzo;
  const escala = ajustarLienzo(c);
  const g = c.getContext("2d");
  g.clearRect(0, 0, c.width, c.height);
  const rect = ([x, y, w, h]) => [x * c.width / 100, y * c.height / 100, w * c.width / 100, h * c.height / 100];
  g.lineWidth = 2 * escala;
  g.fillStyle = color("zona-relleno");
  g.strokeStyle = color("zona-borde");
  for (const z of cam.zonas) {
    g.fillRect(...rect(z));
    g.strokeRect(...rect(z));
  }
  if (cam.arrastre) {
    const { inicio: a, fin: b } = cam.arrastre;
    g.setLineDash([6 * escala, 4 * escala]);
    g.strokeStyle = "#ffffff";
    g.strokeRect(...rect([Math.min(a.x, b.x), Math.min(a.y, b.y), Math.abs(b.x - a.x), Math.abs(b.y - a.y)]));
    g.setLineDash([]);
  }
}

// --- estado en vivo y gráfica
const ESTADOS = {
  sin_datos: ["sin datos", "mal"],
  negro: ["imagen en negro", "mal"],
  movimiento: ["movimiento", "evento"],
  vigilando: ["vigilando", "ok"],
};

async function actualizarEstado() {
  const s = $("#servicio");
  let datos;
  try {
    datos = await api("/api/estado");
  } catch (_) {
    s.textContent = "panel sin conexión";
    s.className = "etiqueta mal";
    return;
  }
  const activo = datos.servicio === "active";
  s.textContent = activo ? "servicio activo" : `servicio: ${datos.servicio}`;
  s.className = `etiqueta ${activo ? "ok" : "mal"}`;
  for (const [titulo, e] of Object.entries(datos.camaras)) {
    const cam = estado.camaras[titulo];
    if (!cam) continue;
    const vivo = e && e.edad < 5;
    const nivel = vivo && e.niveles.length ? Math.max(...e.niveles) : null;
    cam.historial.push(nivel);
    if (cam.historial.length > PUNTOS) cam.historial.shift();
    const clave = !vivo ? "sin_datos" : e.negro ? "negro" : e.en_evento ? "movimiento" : "vigilando";
    const [texto, tipo] = ESTADOS[clave];
    const etiqueta = $(".estado", cam.nodo);
    etiqueta.textContent = texto;
    etiqueta.className = `estado etiqueta ${tipo}`;

    const ahora = $(".nivel-ahora", cam.nodo);
    ahora.firstChild.textContent = nivel === null ? "—" : String(nivel);
    const max = Math.max(0, ...cam.historial.filter((n) => n !== null));
    $(".nivel", cam.nodo).textContent = vivo
      ? `máx. ${PUNTOS / 60} min: ${max} ‰ · umbral en uso: ${e.umbral} ‰`
      : "el servicio no está enviando datos";
    pintarGrafica(cam);
  }
}

function pintarGrafica(cam) {
  const c = cam.grafica;
  const escala = ajustarLienzo(c);
  const g = c.getContext("2d");
  g.clearRect(0, 0, c.width, c.height);
  const umbral = umbralDe(cam);
  const datos = cam.historial.filter((n) => n !== null);
  const tope = Math.max(umbral * 2, 20, ...datos) * 1.15;
  const alto = c.height - 2 * escala;
  const y = (v) => c.height - (v / tope) * alto;

  // rejilla suave
  g.strokeStyle = color("grafica-rejilla");
  g.lineWidth = 1;
  for (let f = 1; f < 4; f++) {
    const py = Math.round((c.height * f) / 4) + .5;
    g.beginPath();
    g.moveTo(0, py);
    g.lineTo(c.width, py);
    g.stroke();
  }

  // barras: por encima del umbral, en el color de aviso
  const paso = c.width / PUNTOS;
  const x0 = c.width - cam.historial.length * paso;
  const normal = color("grafica-barra");
  const alta = color("grafica-alta");
  cam.historial.forEach((v, i) => {
    if (v === null || v === 0) return;
    g.fillStyle = v >= umbral ? alta : normal;
    const px = x0 + i * paso;
    g.fillRect(px + paso * .15, y(v), Math.max(paso * .7, 1), c.height - y(v));
  });

  // línea del umbral
  const peligro = color("peligro");
  g.strokeStyle = peligro;
  g.lineWidth = 1.5 * escala;
  g.setLineDash([5 * escala, 4 * escala]);
  g.beginPath();
  g.moveTo(0, y(umbral));
  g.lineTo(c.width, y(umbral));
  g.stroke();
  g.setLineDash([]);
  g.fillStyle = peligro;
  g.font = `600 ${10.5 * escala}px ${getComputedStyle(document.body).fontFamily}`;
  g.fillText(`umbral ${umbral} ‰`, 6 * escala, Math.max(12 * escala, y(umbral) - 5 * escala));
}

// --- eventos (plegables por cámara)
function mediana(nums) {
  const v = nums.slice().sort((a, b) => a - b);
  return v.length ? v[Math.floor(v.length / 2)] : 0;
}

async function cargarEventos() {
  let datos;
  try { datos = await api("/api/eventos?horas=24"); } catch (_) { return; }
  // Si nada cambió, no se repinta: así no se pierden el scroll ni el foco.
  const firma = JSON.stringify(datos.eventos);
  if (firma === estado.firmaEventos) return;
  estado.firmaEventos = firma;

  const cont = $("#eventos");
  const abiertas = new Map([...cont.querySelectorAll("details")].map(
    (d) => [d.dataset.camara, { open: d.open, scroll: $(".tabla", d)?.scrollTop || 0 }]));
  cont.replaceChildren();
  const porCamara = new Map();
  for (const e of datos.eventos) {
    if (!porCamara.has(e.camara)) porCamara.set(e.camara, []);
    porCamara.get(e.camara).push(e);
  }
  if (!porCamara.size) {
    const vacio = el("div", "tarjeta vacio", "Sin eventos en las últimas 24 h.");
    cont.appendChild(vacio);
    return;
  }
  const camaras = [...porCamara.keys()].sort((a, b) => a.localeCompare(b, "es"));
  for (const camara of camaras) {
    const eventos = porCamara.get(camara);
    const niveles = eventos.map((e) => e.nivel_max);
    const umbral = eventos[eventos.length - 1].umbral;
    const tipico = mediana(niveles);
    const det = el("details", `tarjeta grupo ${claseCamara(camara)}`);
    det.dataset.camara = camara;
    const previo = abiertas.get(camara);
    det.open = Boolean(previo && previo.open);

    const sum = el("summary");
    const nombre = el("span", "camara-nombre");
    nombre.append(el("span", "punto-camara"), el("strong", "", camara));
    const resumen = el("span", "resumen");
    const clips = eventos.filter((e) => e.clip).length;
    resumen.append(
      el("span", "chip", cuenta(eventos.length, "evento", "eventos")),
      el("span", "chip", cuenta(clips, "clip", "clips")),
      el("span", tipico < umbral * 2 ? "chip alto" : "chip", `típico ${tipico} ‰`),
      el("span", "chip", `máximo ${Math.max(...niveles)} ‰`),
      el("span", "chip", `umbral ${umbral} ‰`),
    );
    sum.append(nombre, resumen);
    det.appendChild(sum);

    const caja = el("div", "tabla");
    const tabla = el("table");
    const thead = el("thead");
    const cab = el("tr");
    for (const t of ["Hora", "Duración", "Nivel máximo", "Umbral", "Clip"]) cab.appendChild(el("th", "", t));
    thead.appendChild(cab);
    const tbody = el("tbody");
    for (const e of eventos.slice().reverse()) {
      const fila = el("tr");
      fila.append(
        el("td", "", new Date(e.t * 1000).toLocaleString("es-MX", { dateStyle: "short", timeStyle: "medium" })),
        el("td", "", `${e.duracion} s`),
        el("td", e.nivel_max >= e.umbral * 4 ? "alto" : "", `${e.nivel_max} ‰`),
        el("td", "", `${e.umbral} ‰`),
        el("td", e.clip ? "" : "sin-clip", e.clip || "—"),
      );
      tbody.appendChild(fila);
    }
    tabla.append(thead, tbody);
    caja.appendChild(tabla);
    det.appendChild(caja);
    cont.appendChild(det);
    if (previo && previo.scroll) caja.scrollTop = previo.scroll;
  }
}

// --- guardar
async function guardar() {
  const cambios = { umbrales: {}, mascaras: {} };
  for (const c of ESCALARES) {
    const v = parseInt($(`#g-${c}`).value, 10);
    if (!Number.isFinite(v)) { mensaje(`Valor inválido en ${c}`, "error"); return; }
    cambios[c] = v;
  }
  for (const cam of Object.values(estado.camaras)) {
    const u = parseInt(cam.umbral.value, 10);
    if (cam.umbral.value.trim() && !Number.isFinite(u)) {
      mensaje(`Umbral inválido en ${cam.titulo}`, "error");
      return;
    }
    if (Number.isFinite(u)) cambios.umbrales[cam.titulo] = u;
    if (cam.zonas.length) cambios.mascaras[cam.titulo] = cam.zonas;
  }
  const boton = $("#guardar");
  boton.disabled = true;
  try {
    mensaje("Guardando…");
    const r = await api("/api/config", { method: "POST", body: JSON.stringify(cambios) });
    estado.config = r.config;
    mensaje("Reiniciando el servicio…");
    await api("/api/reiniciar", { method: "POST", body: "{}" });
    Object.values(estado.camaras).forEach((cam) => { cam.historial = []; });
    mensaje("Guardado. El servicio se reinició con la nueva configuración.", "ok");
  } catch (e) {
    mensaje(`No se guardó: ${e.message}`, "error");
  } finally {
    boton.disabled = false;
  }
}

// ---------------------------------------------------------------- clips
function megas(bytes) { return `${(bytes / 1e6).toFixed(1)} MB`; }
function cuenta(n, singular, plural) { return `${n} ${n === 1 ? singular : plural}`; }

function nombreDia(fecha) {
  const d = new Date(`${fecha}T00:00:00`);
  const hoy = new Date(); hoy.setHours(0, 0, 0, 0);
  const dias = Math.round((hoy - d) / 86400000);
  const largo = d.toLocaleDateString("es-MX", { weekday: "long", day: "numeric", month: "long" });
  if (dias === 0) return `Hoy · ${largo}`;
  if (dias === 1) return `Ayer · ${largo}`;
  return largo.charAt(0).toUpperCase() + largo.slice(1);
}

function pintarResumenClips() {
  const total = estado.clips.reduce((a, c) => a + c.bytes, 0);
  const cifrados = estado.clips.filter((c) => c.cifrado).length;
  const dias = estado.retencion ? ` · se conservan ${estado.retencion} días` : "";
  const desglose = cifrados ? ` (${cifrados} cifrados)` : "";
  const aviso = estado.erroresClips.length ? ` · no se pudo leer: ${estado.erroresClips.join("; ")}` : "";
  $("#resumen-clips").textContent =
    `${cuenta(estado.clips.length, "clip", "clips")}${desglose} · ${megas(total)} en Drive${dias}${aviso}`;
}

function actualizarFiltros() {
  rellenarFiltro("#filtro-camara", [...new Set(estado.clips.map((c) => c.camara))].sort((a, b) => a.localeCompare(b, "es")));
  rellenarFiltro("#filtro-dia", [...new Set(estado.clips.map((c) => c.fecha))].sort().reverse());
}

async function cargarClips(forzar = false) {
  $("#resumen-clips").textContent = "Cargando…";
  try {
    const datos = await api(`/api/clips${forzar ? "?actualizar=1" : ""}`);
    estado.clips = datos.clips;
    estado.retencion = datos.retencion_dias;
    estado.erroresClips = datos.errores || [];
  } catch (e) {
    $("#resumen-clips").textContent = `Error: ${e.message}`;
    return;
  }
  pintarResumenClips();
  actualizarFiltros();
  pintarClips();
}

function rellenarFiltro(sel, valores) {
  const s = $(sel);
  const actual = s.value;
  while (s.options.length > 1) s.remove(1);
  for (const v of valores) s.add(new Option(v, v));
  s.value = valores.includes(actual) ? actual : "";
}

function clipsVisibles() {
  const cam = $("#filtro-camara").value;
  const dia = $("#filtro-dia").value;
  return estado.clips.filter((c) => (!cam || c.camara === cam) && (!dia || c.fecha === dia));
}

function pintarClips() {
  const lista = $("#lista-clips");
  lista.replaceChildren();
  const visibles = clipsVisibles();
  const porDia = new Map();
  for (const c of visibles) {
    if (!porDia.has(c.fecha)) porDia.set(c.fecha, []);
    porDia.get(c.fecha).push(c);
  }
  for (const [fecha, clips] of porDia) {
    const dia = el("li", "dia", nombreDia(fecha));
    dia.appendChild(el("span", "", `${cuenta(clips.length, "clip", "clips")} · ${megas(clips.reduce((a, c) => a + c.bytes, 0))}`));
    lista.appendChild(dia);
    for (const c of clips) lista.appendChild(filaClip(c));
  }
  if (!visibles.length) {
    lista.appendChild(el("li", "vacio", estado.clips.length ? "Ningún clip con este filtro." : "No hay clips en Drive."));
  }
}

function filaClip(c) {
  const li = el("li", `clip ${claseCamara(c.camara)}`);
  li.dataset.clave = clave(c);
  if (estado.clipActual && clave(estado.clipActual) === clave(c)) li.classList.add("activo");
  if (estado.borrando.has(clave(c))) li.classList.add("borrando");

  const abrir = el("button", "clip-abrir");
  abrir.setAttribute("aria-label", `Reproducir ${c.camara} ${c.fecha} ${c.hora}`);
  const vence = c.vence_en_h < 24 ? ` · vence en ${Math.max(0, Math.round(c.vence_en_h))} h` : "";
  abrir.append(
    el("span", "punto-camara"),
    el("span", "clip-hora", c.hora),
    el("span", "clip-camara", c.camara),
  );
  abrir.addEventListener("click", () => reproducir(c));
  const meta = el("span", "clip-meta", `${megas(c.bytes)}${vence}`);
  if (c.cifrado) {
    const candado = el("span", "candado");
    candado.title = "Cifrado en Drive";
    candado.appendChild(icono(CANDADO, 13));
    meta.prepend(candado);
    abrir.setAttribute("aria-label", `Reproducir ${c.camara} ${c.fecha} ${c.hora} (cifrado)`);
  }

  const borrar = el("button", "borrar");
  borrar.title = "Eliminar (a la papelera de Drive)";
  borrar.setAttribute("aria-label", `Eliminar el clip ${c.camara} ${c.fecha} ${c.hora}`);
  borrar.disabled = estado.borrando.has(clave(c));
  borrar.appendChild(icono(PAPELERA, 17));
  borrar.addEventListener("click", () => borrarClip(c));
  li.append(abrir, meta, borrar);
  return li;
}

function mensajeClips(texto, tipo = "") {
  const m = $("#mensaje-clips");
  m.textContent = texto;
  m.className = `mensaje ${tipo}`;
}

function cerrarReproductor() {
  const v = $("#video");
  v.removeAttribute("src");
  v.controls = false;
  v.load();
  estado.clipActual = null;
  $("#espera").classList.remove("oculta");
  $("#video-titulo").textContent = "Ningún clip seleccionado";
  $("#video-detalle").textContent = "";
  $("#video-descargar").classList.add("oculta");
  $("#video-borrar").classList.add("oculta");
}

function quitarDeLaLista(id) {
  // Para devolver el foco a una fila cercana tras borrar.
  const filas = [...document.querySelectorAll("#lista-clips li.clip")];
  const i = filas.findIndex((f) => f.dataset.clave === id);
  const vecina = filas[i + 1] || filas[i - 1];
  const rutaVecina = vecina ? vecina.dataset.clave : null;

  estado.clips = estado.clips.filter((c) => clave(c) !== id);
  if (estado.clipActual && clave(estado.clipActual) === id) cerrarReproductor();
  pintarResumenClips();
  actualizarFiltros();
  pintarClips();
  const destino = rutaVecina && [...document.querySelectorAll("#lista-clips li.clip")]
    .find((f) => f.dataset.clave === rutaVecina);
  if (destino) $(".borrar", destino).focus();
}

async function borrarClip(clip) {
  const id = clave(clip);
  if (estado.borrando.has(id)) return;
  if (!confirm(`¿Enviar a la papelera de Drive el clip ${clip.camara} ${clip.fecha} ${clip.hora}?\n\n` +
               "Se puede recuperar desde la papelera de Drive durante 30 días.")) return;
  estado.borrando.add(id);
  const esActual = () => estado.clipActual && clave(estado.clipActual) === id;
  if (esActual()) $("#video-borrar").disabled = true;
  pintarClips();
  mensajeClips("Eliminando…");
  try {
    await api("/api/clips/borrar", {
      method: "POST", body: JSON.stringify({ ruta: clip.ruta, destino: clip.destino }),
    });
    estado.borrando.delete(id);
    mensajeClips("Clip enviado a la papelera.", "ok");
    quitarDeLaLista(id);
  } catch (e) {
    estado.borrando.delete(id);
    if (e.status === 404) {
      mensajeClips("Ese clip ya no estaba en Drive.", "ok");
      quitarDeLaLista(id);
    } else {
      mensajeClips(`No se eliminó: ${e.message}`, "error");
      pintarClips();
    }
  } finally {
    if (esActual()) $("#video-borrar").disabled = false;
  }
}

// --- cifrado de los clips nuevos (se puede activar y desactivar cuando se quiera)
function pintarCifrado() {
  const c = (estado.config && estado.config.cifrado) || { disponible: false, activo: false };
  const caja = $("#cifrar");
  caja.checked = c.activo;
  caja.disabled = !c.disponible;
  $("#cifrado-detalle").textContent = !c.disponible
    ? "No configurado: falta RCLONE_CRYPT_REMOTE en recorder.conf (ver README)."
    : c.activo
      ? "Activo: los clips nuevos se suben cifrados. En la web de Drive no se pueden ver."
      : "Inactivo: los clips nuevos se suben sin cifrar. Los ya cifrados se siguen viendo aquí.";
}

async function cambiarCifrado() {
  const caja = $("#cifrar");
  const activar = caja.checked;
  const texto = activar
    ? "¿Cifrar los clips nuevos?\n\nLos clips ya subidos no cambian. Para verlos cifrados hará falta este panel o rclone. Se reiniciará el servicio."
    : "¿Dejar de cifrar los clips nuevos?\n\nLos clips ya cifrados se siguen viendo aquí hasta que caduquen. Se reiniciará el servicio.";
  if (!confirm(texto)) { caja.checked = !activar; return; }
  const m = $("#mensaje-cifrado");
  caja.disabled = true;
  m.className = "mensaje";
  m.textContent = "Guardando…";
  try {
    const r = await api("/api/config", { method: "POST", body: JSON.stringify({ ENCRYPT_CLIPS: activar ? 1 : 0 }) });
    estado.config = r.config;
    m.textContent = "Reiniciando el servicio…";
    await api("/api/reiniciar", { method: "POST", body: "{}" });
    m.className = "mensaje ok";
    m.textContent = activar ? "Cifrado activado." : "Cifrado desactivado.";
  } catch (e) {
    caja.checked = !activar;
    m.className = "mensaje error";
    m.textContent = `No se cambió: ${e.message}`;
  } finally {
    pintarCifrado();
  }
}

function reproducir(clip) {
  estado.clipActual = clip;
  mensajeClips("");
  document.querySelectorAll("#lista-clips li.activo").forEach((x) => x.classList.remove("activo"));
  const fila = [...document.querySelectorAll("#lista-clips li.clip")].find((f) => f.dataset.clave === clave(clip));
  if (fila) fila.classList.add("activo");
  const url = `/api/video?ruta=${encodeURIComponent(clip.ruta)}&destino=${encodeURIComponent(clip.destino)}`;
  const v = $("#video");
  v.controls = true;
  v.src = url;
  v.play().catch(() => { /* el navegador puede exigir un clic */ });
  $("#espera").classList.add("oculta");
  $("#video-titulo").textContent = `${clip.camara} · ${clip.hora}`;
  const vence = clip.vence_en_h < 24
    ? `se borra en ${Math.max(0, Math.round(clip.vence_en_h))} h`
    : `se borra en ${Math.round(clip.vence_en_h / 24)} días`;
  $("#video-detalle").textContent =
    `${nombreDia(clip.fecha)} · ${megas(clip.bytes)} · ${vence}${clip.cifrado ? " · cifrado en Drive" : ""}`;
  const a = $("#video-descargar");
  a.href = `${url}&descargar=1`;
  a.classList.remove("oculta");
  const b = $("#video-borrar");
  b.classList.remove("oculta");
  b.disabled = estado.borrando.has(clave(clip));
}
