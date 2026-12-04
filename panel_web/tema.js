"use strict";

// Tema claro u oscuro del panel. Se carga sin `defer` en <head> para aplicar el
// tema antes de pintar la página (sin destello). La elección se guarda en el
// navegador; "sistema" sigue la preferencia del escritorio y cambia con ella.
(function () {
  const CLAVE = "mr-tema";
  const OPCIONES = ["claro", "oscuro", "sistema"];
  const oscuroDelSistema = window.matchMedia("(prefers-color-scheme: dark)");

  function elegido() {
    try {
      const v = localStorage.getItem(CLAVE);
      return OPCIONES.includes(v) ? v : "sistema";
    } catch (_) {
      return "sistema";
    }
  }

  function aplicar(opcion) {
    const raiz = document.documentElement;
    const tema = opcion === "sistema" ? (oscuroDelSistema.matches ? "oscuro" : "claro") : opcion;
    raiz.dataset.tema = tema;
    raiz.dataset.temaElegido = opcion;
    document.dispatchEvent(new CustomEvent("mr-tema", { detail: tema }));
  }

  window.mrTema = {
    elegido,
    elegir(opcion) {
      if (!OPCIONES.includes(opcion)) return;
      try { localStorage.setItem(CLAVE, opcion); } catch (_) { /* modo privado */ }
      aplicar(opcion);
    },
  };

  oscuroDelSistema.addEventListener("change", () => {
    if (elegido() === "sistema") aplicar("sistema");
  });
  aplicar(elegido());
})();
