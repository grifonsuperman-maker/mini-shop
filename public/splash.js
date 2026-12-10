(() => {
  const entry = document.getElementById("open-shop");
  const status = document.getElementById("status");
  const note = document.querySelector(".note");
  const destination = entry.href;

  const params = new URLSearchParams(window.location.search);
  const preview = params.get("preview") === "1";
  const motionToggle = document.getElementById("motion-toggle");
  const root = document.documentElement;
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
  let explicitMotion = preview && params.get("motion") === "1" ? true : null;

  function applyMotion() {
    root.classList.toggle("motion-on", explicitMotion === true);
    root.classList.toggle("motion-off", explicitMotion === false);
    const playing = explicitMotion ?? !reduced.matches;
    motionToggle.hidden = !(preview || reduced.matches || explicitMotion !== null);
    motionToggle.textContent = playing ? "Призупинити пульсацію" : "Увімкнути пульсацію";
  }

  motionToggle.addEventListener("click", () => {
    explicitMotion = !(explicitMotion ?? !reduced.matches);
    applyMotion();
  });
  reduced.addEventListener?.("change", applyMotion);
  applyMotion();

  if (preview) {
    status.textContent = "Неонова заставка";
    note.textContent = "Перегляд анімації без автоматичного переходу.";
    return;
  }

  // A real image load proves that Render is serving the shop app, rather than
  // its HTML wake-up screen. This works across origins without cookies or CORS.
  const probeUrl = new URL("/static/brand/miniseshka-satin.webp", destination);
  const deadline = Date.now() + 100_000;
  let attempt = 0;

  function probe() {
    if (Date.now() >= deadline) {
      status.textContent = "Запуск триває довше, ніж зазвичай";
      note.textContent = "Спробуйте перейти до магазину або оновіть цю сторінку.";
      return;
    }
    const img = new Image();
    img.referrerPolicy = "no-referrer";
    let settled = false;
    function complete(ready) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      img.onload = img.onerror = null;
      if (ready) {
        window.location.replace(destination);
      } else {
        setTimeout(probe, 3500);
      }
    }
    const timer = setTimeout(() => complete(false), 8500);
    img.onerror = () => complete(false);
    img.onload = () => complete(img.naturalWidth > 0);
    probeUrl.searchParams.set("ready", Date.now() + "-" + ++attempt);
    img.src = probeUrl.href;
  }

  probe();
})();
