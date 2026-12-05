/* ==========================================================================
   MicroBubble Agent — Swiss / Bauhaus showcase behaviour
   Prototype-only helpers for the design drafts.
   ========================================================================== */
(function () {
  'use strict';

  var $ = function (s, c) { return (c || document).querySelector(s); };
  var $$ = function (s, c) { return Array.prototype.slice.call((c || document).querySelectorAll(s)); };
  var reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* ---------- Scroll progress ---------- */
  var progress = $('#progress');
  function updateProgress() {
    if (!progress) return;
    var max = document.documentElement.scrollHeight - window.innerHeight;
    progress.style.transform = 'scaleX(' + (max > 0 ? Math.min(1, window.scrollY / max) : 0) + ')';
  }

  var ticking = false;
  window.addEventListener('scroll', function () {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(function () { updateProgress(); ticking = false; });
  }, { passive: true });

  /* ---------- Grid overlay ---------- */
  var gridlines = $('#gridlines');
  var gridBtn = $('#gridToggle');
  if (gridBtn && gridlines) {
    gridBtn.addEventListener('click', function () {
      var on = gridlines.classList.toggle('on');
      this.textContent = on ? '隐藏网格 Hide grid' : '显示网格 Show grid';
    });
  }

  /* ---------- Theme swap (light / dark) ---------- */
  var themeBtn = $('#themeToggle');
  if (themeBtn) {
    themeBtn.addEventListener('click', function () {
      var dark = document.documentElement.getAttribute('data-theme') === 'dark';
      document.documentElement.setAttribute('data-theme', dark ? 'light' : 'dark');
      this.textContent = dark ? '暗色 Dark' : '亮色 Light';
    });
  }

  /* ---------- Tabs ---------- */
  $$('[data-tabs]').forEach(function (group) {
    var buttons = $$('button', group);
    buttons.forEach(function (btn) {
      btn.addEventListener('click', function () {
        buttons.forEach(function (b) { b.classList.remove('is-active'); });
        btn.classList.add('is-active');
        var target = btn.getAttribute('data-target');
        if (!target) return;
        $$('[data-panel]').forEach(function (p) {
          p.hidden = p.getAttribute('data-panel') !== target;
        });
      });
    });
  });

  /* ---------- Reveal on scroll ---------- */
  var reveals = $$('[data-rv]');
  if ('IntersectionObserver' in window && !reduceMotion) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) {
        if (en.isIntersecting) { en.target.classList.add('in'); io.unobserve(en.target); }
      });
    }, { threshold: 0.1, rootMargin: '0px 0px -6% 0px' });
    reveals.forEach(function (el) { io.observe(el); });
  } else {
    reveals.forEach(function (el) { el.classList.add('in'); });
  }

  /* ---------- Anchor navigation (account for sticky topbar) ---------- */
  document.addEventListener('click', function (e) {
    var a = e.target.closest('a[href^="#"]');
    if (!a) return;
    var id = a.getAttribute('href');
    if (!id || id === '#') return;
    var target = document.querySelector(id);
    if (!target) return;
    e.preventDefault();
    window.scrollTo({
      top: target.getBoundingClientRect().top + window.scrollY - 74,
      behavior: reduceMotion ? 'auto' : 'smooth'
    });
  });

  updateProgress();
  window.addEventListener('load', updateProgress);
})();
