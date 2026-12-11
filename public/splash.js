(() => {
  const retry = document.getElementById("retry-wake");
  const status = document.getElementById("status");
  const note = document.querySelector(".note");
  const destination = "https://mini-shop-h1i9.onrender.com/";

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
  let deadline;
  let attempt = 0;
  const visit = Math.random().toString(36).slice(2);

  function probe() {
    const remaining = deadline - Date.now();
    if (remaining <= 0) {
      status.textContent = "Запуск триває довше, ніж зазвичай";
      note.textContent = "Спробуйте запустити магазин ще раз. Ви залишитесь на цій сторінці.";
      retry.hidden = false;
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
        setTimeout(probe, 2500);
      }
    }
    // A cold Render request can stay pending through the platform startup.
    const timer = setTimeout(() => complete(false), Math.min(25_000, remaining));
    img.onerror = () => complete(false);
    img.onload = () => complete(img.naturalWidth > 0);
    probeUrl.searchParams.set("ready", visit + "-" + ++attempt);
    img.src = probeUrl.href;
  }

  function start() {
    retry.hidden = true;
    status.textContent = "Магазин завантажується";
    note.textContent = "Зачекайте трохи. Магазин відкриється автоматично.";
    deadline = Date.now() + 150_000;
    probe();
  }
  retry.addEventListener("click", start);
  start();
})();
