(function () {
  "use strict";

  function initParticleMesh(canvasId) {
    const canvas = document.getElementById(canvasId);
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let w = 0, h = 0, dpr = 1;
    const count = window.innerWidth < 700 ? 28 : 48;
    const pts = [];

    function resize() {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      w = window.innerWidth;
      h = window.innerHeight;
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    resize();
    window.addEventListener("resize", resize);

    for (let i = 0; i < count; i++) {
      pts.push({
        x: Math.random() * w,
        y: Math.random() * h,
        vx: (Math.random() - 0.5) * 0.35,
        vy: (Math.random() - 0.5) * 0.35,
        r: Math.random() * 1.6 + 1.0,
      });
    }

    function frame() {
      ctx.clearRect(0, 0, w, h);
      for (let i = 0; i < pts.length; i++) {
        const p = pts[i];
        p.x += p.vx;
        p.y += p.vy;
        if (p.x < 0 || p.x > w) p.vx *= -1;
        if (p.y < 0 || p.y > h) p.vy *= -1;

        ctx.beginPath();
        ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
        ctx.fillStyle = "rgba(129, 140, 248, 0.55)";
        ctx.fill();

        for (let j = i + 1; j < pts.length; j++) {
          const q = pts[j];
          const dx = p.x - q.x;
          const dy = p.y - q.y;
          const dist = Math.hypot(dx, dy);
          if (dist < 135) {
            ctx.beginPath();
            ctx.moveTo(p.x, p.y);
            ctx.lineTo(q.x, q.y);
            ctx.strokeStyle = `rgba(99, 102, 241, ${(1 - dist / 135) * 0.22})`;
            ctx.lineWidth = 1;
            ctx.stroke();
          }
        }
      }
      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  }

  function initTypewriter(el, phrases) {
    if (!el || !phrases || !phrases.length) return;
    let pIdx = 0, cIdx = 0, deleting = false;
    function tick() {
      const target = phrases[pIdx];
      if (!deleting) {
        cIdx++;
        el.textContent = target.slice(0, cIdx);
        if (cIdx >= target.length) {
          deleting = true;
          setTimeout(tick, 1700);
          return;
        }
        setTimeout(tick, 42);
      } else {
        cIdx--;
        el.textContent = target.slice(0, cIdx);
        if (cIdx <= 0) {
          deleting = false;
          pIdx = (pIdx + 1) % phrases.length;
          setTimeout(tick, 320);
          return;
        }
        setTimeout(tick, 22);
      }
    }
    tick();
  }

  function initCarousel(root, opts) {
    if (!root) return null;
    const track = root.querySelector(".carousel-track");
    const slides = Array.from(root.querySelectorAll(".carousel-slide"));
    const dotsWrap = root.querySelector(".carousel-dots");
    const prevBtn = root.querySelector("[data-prev]");
    const nextBtn = root.querySelector("[data-next]");
    if (!track || !slides.length) return null;

    let idx = 0;
    let timer = null;
    const autoplayMs = (opts && opts.autoplayMs) || 0;

    if (dotsWrap) {
      dotsWrap.innerHTML = slides.map((_, i) =>
        `<button type="button" class="carousel-dot${i === 0 ? " active" : ""}" aria-label="Slide ${i + 1}"></button>`
      ).join("");
      dotsWrap.querySelectorAll(".carousel-dot").forEach((d, i) => {
        d.addEventListener("click", () => go(i));
      });
    }

    function go(nextIdx) {
      idx = (nextIdx + slides.length) % slides.length;
      track.style.transform = `translateX(-${idx * 100}%)`;
      if (dotsWrap) {
        dotsWrap.querySelectorAll(".carousel-dot").forEach((d, i) => {
          d.classList.toggle("active", i === idx);
        });
      }
    }

    if (prevBtn) prevBtn.addEventListener("click", () => go(idx - 1));
    if (nextBtn) nextBtn.addEventListener("click", () => go(idx + 1));

    // Pointer / touch drag
    let startX = 0, deltaX = 0, dragging = false;
    track.addEventListener("pointerdown", (e) => {
      if (e.target.closest("button, a, input")) return;
      dragging = true;
      startX = e.clientX;
      deltaX = 0;
      track.classList.add("dragging");
      track.setPointerCapture(e.pointerId);
    });
    track.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      deltaX = e.clientX - startX;
      const pct = (deltaX / Math.max(track.clientWidth, 1)) * 100;
      track.style.transform = `translateX(calc(-${idx * 100}% + ${pct}%))`;
    });
    function endDrag() {
      if (!dragging) return;
      dragging = false;
      track.classList.remove("dragging");
      if (Math.abs(deltaX) > 45) go(deltaX < 0 ? idx + 1 : idx - 1);
      else go(idx);
    }
    track.addEventListener("pointerup", endDrag);
    track.addEventListener("pointercancel", endDrag);

    if (autoplayMs > 0 && slides.length > 1) {
      timer = setInterval(() => { if (!dragging) go(idx + 1); }, autoplayMs);
      root.addEventListener("mouseenter", () => clearInterval(timer));
      root.addEventListener("mouseleave", () => {
        clearInterval(timer);
        timer = setInterval(() => { if (!dragging) go(idx + 1); }, autoplayMs);
      });
    }
    return { go };
  }

  function animateScoreGauges(scope) {
    const root = scope || document;
    root.querySelectorAll("[data-score-gauge]").forEach((box) => {
      const target = Number(box.dataset.scoreGauge);
      const numEl = box.querySelector("[data-count-to]");
      const fg = box.querySelector(".gauge-fg");
      const r = fg ? Number(fg.getAttribute("r") || 38) : 38;
      const circ = 2 * Math.PI * r;
      if (fg) {
        fg.style.strokeDasharray = String(circ);
        fg.style.strokeDashoffset = String(circ);
      }
      if (!Number.isFinite(target)) {
        if (numEl) numEl.textContent = "—";
        return;
      }
      const clamped = Math.max(0, Math.min(100, target));
      requestAnimationFrame(() => {
        if (fg) fg.style.strokeDashoffset = String(circ * (1 - clamped / 100));
      });
      if (numEl) {
        const start = performance.now();
        const dur = 850;
        function step(now) {
          const p = Math.min(1, (now - start) / dur);
          const eased = 1 - Math.pow(1 - p, 3);
          numEl.textContent = String(Math.round(clamped * eased));
          if (p < 1) requestAnimationFrame(step);
        }
        requestAnimationFrame(step);
      }
    });
  }

  window.HubUI = {
    initParticleMesh,
    initTypewriter,
    initCarousel,
    animateScoreGauges,
  };
})();
