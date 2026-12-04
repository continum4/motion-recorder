"use strict";

// Panel de motion-recorder. Sin dependencias.

const ESCALARES = ["MOTION_THRESHOLD", "MOTION_CONFIRM", "MOTION_END_SECONDS", "PRE_ROLL", "POST_ROLL"];
const PUNTOS = 120;            // segundos de historial en la gráfica
const estado = { config: null, camaras: {}, clips: [], clipActual: null };

const $ = (sel, raiz = document) => raiz.querySelector(sel);

async function api(ruta, opciones = {}) {
  const r = await fetch(ruta, {
    credentials: "same-origin",
    ...opciones,
    headers: { "X-Panel": "1", ...(opciones.body ? { "Content-Type": "application/json" } : {}) },
  });
  let datos = null;
  try { datos = await r.json(); } catch (_) { /* sin cuerpo JSON */ }
  if (!r.ok) throw new Error((datos && datos.error) || `HTTP ${r.status}`);
  return datos;
}

function mensaje(texto, tipo = "") {
  const m = $("#mensaje");
  m.textContent = texto;
  m.className = tipo;
}

// ---------------------------------------------------------------- pestañas
document.addEventListener("DOMContentLoaded", () => {
  for (const b of document.querySelectorAll(".pestana")) {
    b.addEventListener("click", () => { location.hash = b.dataset.vista; });
  }
  window.addEventListener("hashchange", mostrarVista);
  mostrarVista();
  $("#guardar").addEventListener("click", guardar);
  $("#actualizar-clips").addEventListener("click", () => cargarClips(true));
  $("#filtro-camara").addEventListener("change", pintarClips);
  $("#filtro-dia").addEventListener("change", pintarClips);
  $("#video-borrar").addEventListener("click", () => estado.clipActual && borrarClip(estado.clipActual));
  iniciar();
});

function mostrarVista() {
  const vista = location.hash === "#clips" ? "clips" : "detector";
  document.querySelectorAll(".pestana").forEach((x) => x.classList.toggle("activa", x.dataset.vista === vista));
  document.querySelectorAll(".vista").forEach((v) => v.classList.toggle("oculta", v.id !== `vista-${vista}`));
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
  for (const titulo of estado.config.camaras) crearCamara(titulo);
  setInterval(actualizarEstado, 1000);
  setInterval(refrescarImagenes, 5000);
  setInterval(cargarEventos, 30000);
  actualizarEstado();
  cargarEventos();
}

// ---------------------------------------------------------------- cámaras
function crearCamara(titulo) {
  const nodo = $("#plantilla-camara").content.firstElementChild.cloneNode(true);
  $(".nombre", nodo).textContent = titulo;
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
  new ResizeObserver(() => pintarZonas(cam)).observe(cam.lienzo);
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

function pintarZonas(cam) {
  const c = cam.lienzo;
  const escala = window.devicePixelRatio || 1;
  c.width = Math.round(c.clientWidth * escala);
  c.height = Math.round(c.clientHeight * escala);
  const g = c.getContext("2d");
  g.clearRect(0, 0, c.width, c.height);
  const rect = ([x, y, w, h]) => [x * c.width / 100, y * c.height / 100, w * c.width / 100, h * c.height / 100];
  g.lineWidth = 2 * escala;
  for (const z of cam.zonas) {
    g.fillStyle = "rgba(220, 38, 38, 0.35)";
    g.strokeStyle = "rgba(220, 38, 38, 0.9)";
    g.fillRect(...rect(z));
    g.strokeRect(...rect(z));
  }
  if (cam.arrastre) {
    const { inicio: a, fin: b } = cam.arrastre;
    g.setLineDash([6 * escala, 4 * escala]);
    g.strokeStyle = "#fff";
    g.strokeRect(...rect([Math.min(a.x, b.x), Math.min(a.y, b.y), Math.abs(b.x - a.x), Math.abs(b.y - a.y)]));
    g.setLineDash([]);
  }
}

// --- estado en vivo y gráfica
async function actualizarEstado() {
  let datos;
  try {
    datos = await api("/api/estado");
  } catch (_) {
    $("#servicio").textContent = "panel sin conexión";
    $("#servicio").className = "etiqueta mal";
    return;
  }
  const s = $("#servicio");
  s.textContent = `servicio: ${datos.servicio}`;
  s.className = `etiqueta ${datos.servicio === "active" ? "ok" : "mal"}`;
  for (const [titulo, e] of Object.entries(datos.camaras)) {
    const cam = estado.camaras[titulo];
    if (!cam) continue;
    const etiqueta = $(".estado", cam.nodo);
    const vivo = e && e.edad < 5;
    const nivel = vivo && e.niveles.length ? Math.max(...e.niveles) : null;
    cam.historial.push(nivel);
    if (cam.historial.length > PUNTOS) cam.historial.shift();
    if (!vivo) {
      etiqueta.textContent = "sin datos";
      etiqueta.className = "estado etiqueta mal";
    } else if (e.negro) {
      etiqueta.textContent = "imagen en negro";
      etiqueta.className = "estado etiqueta mal";
    } else if (e.en_evento) {
      etiqueta.textContent = "movimiento";
      etiqueta.className = "estado etiqueta evento";
    } else {
      etiqueta.textContent = "vigilando";
      etiqueta.className = "estado etiqueta ok";
    }
    const max = Math.max(0, ...cam.historial.filter((n) => n !== null));
    $(".nivel", cam.nodo).textContent = vivo
      ? `nivel ahora ${nivel} ‰ · máximo en ${PUNTOS / 60} min: ${max} ‰ · en uso: ${e.umbral} ‰`
      : "";
    pintarGrafica(cam);
  }
}

function pintarGrafica(cam) {
  const c = cam.grafica;
  const escala = window.devicePixelRatio || 1;
  c.width = Math.round(c.clientWidth * escala);
  c.height = Math.round(c.clientHeight * escala);
  const g = c.getContext("2d");
  g.clearRect(0, 0, c.width, c.height);
  const umbral = umbralDe(cam);
  const datos = cam.historial.filter((n) => n !== null);
  const tope = Math.max(umbral * 2, 20, ...datos) * 1.1;
  const y = (v) => c.height - (v / tope) * c.height;
  const paso = c.width / (PUNTOS - 1);
  const x0 = c.width - (cam.historial.length - 1) * paso;
  g.fillStyle = "rgba(37, 99, 235, 0.25)";
  g.strokeStyle = "#2563eb";
  g.lineWidth = 1.5 * escala;
  g.beginPath();
  cam.historial.forEach((v, i) => {
    if (v === null) return;
    const px = x0 + i * paso;
    g.fillRect(px - paso / 2, y(v), Math.max(paso, 1), c.height - y(v));
  });
  // línea del umbral
  g.strokeStyle = "#dc2626";
  g.setLineDash([6 * escala, 4 * escala]);
  g.beginPath();
  g.moveTo(0, y(umbral));
  g.lineTo(c.width, y(umbral));
  g.stroke();
  g.setLineDash([]);
  g.fillStyle = "#dc2626";
  g.font = `${11 * escala}px system-ui`;
  g.fillText(`umbral ${umbral} ‰`, 4 * escala, Math.max(12 * escala, y(umbral) - 4 * escala));
}

// --- eventos (plegables por cámara; se conserva qué secciones estaban abiertas)
function mediana(nums) {
  const v = nums.slice().sort((a, b) => a - b);
  return v.length ? v[Math.floor(v.length / 2)] : 0;
}

async function cargarEventos() {
  let datos;
  try { datos = await api("/api/eventos?horas=24"); } catch (_) { return; }
  const cont = $("#eventos");
  const abiertas = new Set([...cont.querySelectorAll("details[open]")].map((d) => d.dataset.camara));
  cont.replaceChildren();
  const porCamara = new Map();
  for (const e of datos.eventos) {
    if (!porCamara.has(e.camara)) porCamara.set(e.camara, []);
    porCamara.get(e.camara).push(e);
  }
  if (!porCamara.size) {
    const p = document.createElement("p");
    p.className = "vacio";
    p.textContent = "Sin eventos en las últimas 24 h.";
    cont.appendChild(p);
    return;
  }
  for (const [camara, eventos] of [...porCamara].sort()) {
    const niveles = eventos.map((e) => e.nivel_max);
    const det = document.createElement("details");
    det.dataset.camara = camara;
    det.open = abiertas.has(camara);
    const sum = document.createElement("summary");
    const nombre = document.createElement("strong");
    nombre.textContent = camara;
    const resumen = document.createElement("span");
    resumen.className = "resumen";
    const clips = eventos.filter((e) => e.clip).length;
    resumen.textContent = `${eventos.length} eventos · ${clips} clips · nivel típico ${mediana(niveles)} ‰ · máximo ${Math.max(...niveles)} ‰ · umbral ${eventos[eventos.length - 1].umbral} ‰`;
    sum.append(nombre, resumen);
    det.appendChild(sum);

    const caja = document.createElement("div");
    caja.className = "tabla";
    const tabla = document.createElement("table");
    const cab = document.createElement("tr");
    for (const t of ["Hora", "Duración", "Nivel máximo", "Umbral", "Clip"]) {
      const th = document.createElement("th");
      th.textContent = t;
      cab.appendChild(th);
    }
    tabla.appendChild(cab);
    for (const e of eventos.slice().reverse()) {
      const fila = document.createElement("tr");
      const celdas = [
        new Date(e.t * 1000).toLocaleString("es-MX", { dateStyle: "short", timeStyle: "medium" }),
        `${e.duracion} s`, `${e.nivel_max} ‰`, `${e.umbral} ‰`, e.clip || "—",
      ];
      celdas.forEach((texto, i) => {
        const td = document.createElement("td");
        td.textContent = texto;
        if (i === 2 && e.nivel_max >= e.umbral * 4) td.className = "alto";
        fila.appendChild(td);
      });
      tabla.appendChild(fila);
    }
    caja.appendChild(tabla);
    det.appendChild(caja);
    cont.appendChild(det);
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
async function cargarClips(forzar = false) {
  $("#resumen-clips").textContent = "Cargando…";
  try {
    const datos = await api(`/api/clips${forzar ? "?actualizar=1" : ""}`);
    estado.clips = datos.clips;
    const mb = (datos.total_bytes / 1e6).toFixed(1);
    $("#resumen-clips").textContent =
      `${datos.clips.length} clips, ${mb} MB en Drive · se conservan ${datos.retencion_dias} días`;
  } catch (e) {
    $("#resumen-clips").textContent = `Error: ${e.message}`;
    return;
  }
  rellenarFiltro("#filtro-camara", [...new Set(estado.clips.map((c) => c.camara))].sort());
  rellenarFiltro("#filtro-dia", [...new Set(estado.clips.map((c) => c.fecha))].sort().reverse());
  pintarClips();
}

function rellenarFiltro(sel, valores) {
  const s = $(sel);
  const actual = s.value;
  while (s.options.length > 1) s.remove(1);
  for (const v of valores) s.add(new Option(v, v));
  if (valores.includes(actual)) s.value = actual;
}

function clipsVisibles() {
  const cam = $("#filtro-camara").value;
  const dia = $("#filtro-dia").value;
  return estado.clips.filter((c) => (!cam || c.camara === cam) && (!dia || c.fecha === dia));
}

function pintarClips() {
  const lista = $("#lista-clips");
  lista.replaceChildren();
  let diaActual = null;
  const visibles = clipsVisibles();

  for (const c of visibles) {
    if (c.fecha !== diaActual) {
      diaActual = c.fecha;
      const li = document.createElement("li");
      li.className = "dia";
      li.textContent = c.fecha;
      lista.appendChild(li);
    }
    const li = document.createElement("li");
    li.className = "clip";
    const izq = document.createElement("span");
    izq.textContent = `${c.hora} · ${c.camara}`;
    const der = document.createElement("span");
    der.className = "detalle";
    const vence = c.vence_en_h < 24 ? ` · vence en ${Math.max(0, Math.round(c.vence_en_h))} h` : "";
    der.textContent = `${(c.bytes / 1e6).toFixed(1)} MB${vence}`;
    const borrar = document.createElement("button");
    borrar.className = "borrar peligro";
    borrar.title = "Eliminar (a la papelera de Drive)";
    borrar.setAttribute("aria-label", `Eliminar el clip ${c.camara} ${c.fecha} ${c.hora}`);
    borrar.appendChild(iconoPapelera());
    borrar.addEventListener("click", (ev) => { ev.stopPropagation(); borrarClip(c, borrar); });
    const derecha = document.createElement("span");
    derecha.className = "derecha";
    derecha.append(der, borrar);
    li.append(izq, derecha);
    li.addEventListener("click", () => reproducir(c, li));
    lista.appendChild(li);
  }
  if (!visibles.length) {
    const li = document.createElement("li");
    li.className = "clip";
    li.textContent = "No hay clips.";
    lista.appendChild(li);
  }
}

function mensajeClips(texto, tipo = "") {
  const m = $("#mensaje-clips");
  m.textContent = texto;
  m.className = tipo;
}

// Icono de papelera (SVG en línea, sin archivos ni estilos externos).
function iconoPapelera() {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "16");
  svg.setAttribute("height", "16");
  svg.setAttribute("aria-hidden", "true");
  for (const d of ["M3 6h18", "M8 6V4h8v2", "M6 6l1 14h10l1-14", "M10 10v7", "M14 10v7"]) {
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

async function borrarClip(clip, boton) {
  if (!confirm(`¿Enviar a la papelera de Drive el clip ${clip.camara} ${clip.fecha} ${clip.hora}?\n\n` +
               "Se puede recuperar desde la papelera de Drive durante 30 días.")) return;
  const botones = [$("#video-borrar"), boton].filter(Boolean);
  botones.forEach((b) => { b.disabled = true; });
  mensajeClips("Eliminando…");
  try {
    const r = await api("/api/clips/borrar", { method: "POST", body: JSON.stringify({ rutas: [clip.ruta] }) });
    if (estado.clipActual && estado.clipActual.ruta === clip.ruta) {
      const v = $("#video");
      v.removeAttribute("src");
      v.load();
      estado.clipActual = null;
      $("#video-titulo").textContent = "Elige un clip de la lista.";
      $("#video-descargar").classList.add("oculta");
      $("#video-borrar").classList.add("oculta");
    }
    mensajeClips(r.borrados.length ? "Clip enviado a la papelera." : "El clip ya no estaba en Drive.", "ok");
    estado.clips = estado.clips.filter((c) => c.ruta !== clip.ruta);
    pintarClips();
  } catch (e) {
    mensajeClips(`No se eliminó: ${e.message}`, "error");
  } finally {
    botones.forEach((b) => { b.disabled = false; });
  }
}

function reproducir(clip, li) {
  estado.clipActual = clip;
  mensajeClips("");
  document.querySelectorAll("#lista-clips li.activo").forEach((x) => x.classList.remove("activo"));
  li.classList.add("activo");
  const url = `/api/video?ruta=${encodeURIComponent(clip.ruta)}`;
  const v = $("#video");
  v.src = url;
  v.play().catch(() => { /* el navegador puede exigir un clic */ });
  $("#video-titulo").textContent = `${clip.camara} · ${clip.fecha} ${clip.hora}`;
  const a = $("#video-descargar");
  a.href = `${url}&descargar=1`;
  a.classList.remove("oculta");
  $("#video-borrar").classList.remove("oculta");
}
