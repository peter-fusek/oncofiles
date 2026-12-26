/* Oncofiles / Zdravomat public pages: ONE script for the home page and every
   subpage (landing-v2). Extracted from the landing's inline script; each module
   starts only when its element is on the page.

   No inline event-handler attributes: interactions are data-action="fn|arg"
   routed through one dispatcher (same pattern as dashboard.js, #525). DOM
   updates use textContent/attributes only, never innerHTML. */
(function () {
  'use strict';
  var root = document.documentElement;
  root.classList.add('js');
  // A page rendered for one site (site_lang: data-site) is already in its
  // language; the client-side switch exists only while the Slovak site is off.
  var serverRendered = root.hasAttribute('data-site');
  var lang = (root.getAttribute('lang') || 'sk').slice(0, 2) === 'en' ? 'en' : 'sk';
  function store(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } }
  function load(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var narrow = window.matchMedia ? window.matchMedia('(max-width: 1023px)') : { matches: false };

  /* Provenance card (home, /how-it-works) */
  var NOTE = {
    machine: ['Číslo a jednotka sú vytlačené na tomto riadku a dátum odberu na tej istej strane.', 'The number and unit are printed on this line and the sample date on the same page.'],
    human: ['Hodnotu skontroloval človek podľa zdrojového riadku.', 'A person checked the value against the source line.'],
    unverified: ['Pri tejto hodnote je uvedený iný dátum odberu ako pri ostatných a nepodarilo sa ho k nej spoľahlivo priradiť. Do trendov sa nepočíta.', 'This value names a different sample date than the rest, and the date could not be matched to it reliably. It stays out of trends.']
  };
  var current = null;
  function pickValue(key) {
    var row = document.querySelector('.vrow[data-line="' + key + '"]');
    if (!row) return;
    current = row;
    document.querySelectorAll('.vrow').forEach(function (r) { r.setAttribute('aria-pressed', r === row ? 'true' : 'false'); });
    document.querySelectorAll('.sheet .ln[data-src]').forEach(function (l) { l.classList.toggle('on', l.getAttribute('data-src') === key); });
    var n = NOTE[row.getAttribute('data-state')] || NOTE.machine;
    var note = document.getElementById('pf-note');
    if (!note) return;
    note.textContent = lang === 'sk' ? n[0] : n[1];
    note.setAttribute('data-sk', n[0]); note.setAttribute('data-en', n[1]);
  }
  var LINE_NOTE = {
    sample: ['Riadok 4 uvádza čas odberu, ku ktorému patria hodnoty krvného obrazu.', 'Line 4 gives the sample time the blood count values belong to.']
  };
  function showSource(key) {
    var sheet = document.querySelector('.sheet');
    if (!sheet) return;  // the source sheet is not on this page
    var row = document.querySelector('.vrow[data-line="' + key + '"]');
    if (row) {
      pickValue(key);
    } else {
      current = null;
      document.querySelectorAll('.vrow').forEach(function (r) { r.setAttribute('aria-pressed', 'false'); });
      document.querySelectorAll('.sheet .ln[data-src]').forEach(function (l) { l.classList.toggle('on', l.getAttribute('data-src') === key); });
      var n = LINE_NOTE[key];
      var note = document.getElementById('pf-note');
      if (n && note) {
        note.textContent = lang === 'sk' ? n[0] : n[1];
        note.setAttribute('data-sk', n[0]); note.setAttribute('data-en', n[1]);
      }
    }
    var target = document.querySelector('.sheet .ln[data-src="' + key + '"]') || document.getElementById('provenance');
    if (target) target.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'center' });
  }

  /* Client status labels ("coming soon" hides once a frame is verified) */
  document.querySelectorAll('[data-client]').forEach(function (frame) {
    var v = frame.getAttribute('data-verified') === 'true' ? 'true' : 'false';
    document.querySelectorAll('[data-client-ref="' + frame.getAttribute('data-client') + '"]').forEach(function (n) { n.setAttribute('data-verified', v); });
  });

  /* Language (only while the Slovak site is off: the page is bilingual) */
  function applyLang(l) {
    lang = l;
    store('oncofiles_lang', l);
    root.lang = l;
    var btn = document.getElementById('lang-toggle');
    if (btn && btn.tagName === 'BUTTON') btn.textContent = l === 'sk' ? 'EN' : 'SK';
    document.querySelectorAll('[data-' + l + ']').forEach(function (el) {
      if (el.hasAttribute('data-html')) return;
      var val = el.getAttribute('data-' + l);
      if (el.tagName === 'META') el.setAttribute('content', val);
      else if (el.childElementCount === 0 || el.tagName === 'TITLE' || el.tagName === 'CODE') el.textContent = val;
      else el.textContent = val;
    });
    ['placeholder', 'alt', 'label', 'title', 'href'].forEach(function (kind) {
      var attr = kind === 'label' ? 'aria-label' : kind;
      var sel = kind === 'placeholder' ? '[data-placeholder-' + l + ']' : '[data-' + l + '-' + kind + ']';
      document.querySelectorAll(sel).forEach(function (el) {
        el.setAttribute(attr, el.getAttribute(kind === 'placeholder' ? 'data-placeholder-' + l : 'data-' + l + '-' + kind));
      });
    });
    document.querySelectorAll('img[data-' + l + '-src]').forEach(function (img) { img.setAttribute('src', img.getAttribute('data-' + l + '-src')); });
    document.querySelectorAll('video[data-' + l + '-src]').forEach(function (v) {
      var src = v.getAttribute('data-' + l + '-src');
      if (v.getAttribute('src') === src) return;
      v.setAttribute('poster', v.getAttribute('data-' + l + '-poster'));
      v.setAttribute('src', src);
      v.load();
    });
    restartStage();
  }
  function toggleLang() { applyLang(lang === 'sk' ? 'en' : 'sk'); }

  /* Hero animation (home): measure where each file flies, then run the CSS
     animation. It starts and ends on the filed state, runs two cycles and
     stops (WCAG 2.2.2); the pause button stops or restarts it. */
  var stage = document.getElementById('stage');
  var stageBtn = document.getElementById('stage-pause');
  var STAGE_LABEL = { pause: ['Zastaviť animáciu', 'Pause animation'], play: ['Spustiť animáciu', 'Play animation'] };
  var stageEnded = false;
  function setStageLabel(kind) {
    if (!stageBtn) return;
    var l = STAGE_LABEL[kind];
    stageBtn.setAttribute('data-sk', l[0]); stageBtn.setAttribute('data-en', l[1]);
    stageBtn.textContent = lang === 'sk' ? l[0] : l[1];
  }
  function toggleStage() {
    if (!stage) return;
    if (stageEnded) { stageEnded = false; stage.classList.remove('held'); restartStage(); setStageLabel('pause'); return; }
    var held = stage.classList.toggle('held');
    setStageLabel(held ? 'play' : 'pause');
  }
  function measure() {
    if (!stage) return;
    var proc = document.querySelector('#proc .scan');
    if (!proc) return;
    var pr = proc.getBoundingClientRect();
    stage.querySelectorAll('.paper').forEach(function (p) {
      var row = stage.querySelector('.gd-row[data-k="' + p.getAttribute('data-k') + '"]');
      if (!row) return;
      var r = p.getBoundingClientRect(), rr = row.getBoundingClientRect();
      var cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      p.style.setProperty('--mx', Math.round(pr.left + pr.width / 2 - cx) + 'px');
      p.style.setProperty('--my', Math.round(pr.top + pr.height / 2 - cy) + 'px');
      p.style.setProperty('--tx', Math.round(rr.left + 40 - cx) + 'px');
      p.style.setProperty('--ty', Math.round(rr.top + rr.height / 2 - cy) + 'px');
    });
  }
  function restartStage() {
    if (!stage || !stage.classList.contains('run')) return;
    stage.classList.remove('run'); measure(); void stage.offsetWidth; stage.classList.add('run');
    stageEnded = false; stage.classList.remove('held'); setStageLabel('pause');
  }
  function startStage() {
    if (!stage || reduceMotion) return;
    measure();
    stage.classList.add('run');
    if (stageBtn) {
      stageBtn.hidden = false;
      var last = stage.querySelector('.gd-row[data-k="4"]');
      if (last) last.addEventListener('animationend', function () { stageEnded = true; setStageLabel('play'); });
    }
    var t = null;
    window.addEventListener('resize', function () { clearTimeout(t); t = setTimeout(restartStage, 200); });
    if ('IntersectionObserver' in window) {
      new IntersectionObserver(function (entries) {
        entries.forEach(function (e) { stage.classList.toggle('paused', !e.isIntersecting); });
      }).observe(stage);
    }
  }

  /* Menu (below 1024 px): a disclosure. Focus moves into the panel, the page
     behind it is inert; Escape and any outside click close it. */
  var menuBtn = document.getElementById('menu-toggle');
  var panel = document.getElementById('nav-links');
  function behind() { return [document.getElementById('main'), document.querySelector('footer'), document.getElementById('sticky-cta')]; }
  function setMenu(open) {
    if (!menuBtn || !panel) return;
    menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    panel.classList.toggle('open', open);
    document.body.classList.toggle('menu-open', open && narrow.matches);
    behind().forEach(function (el) { if (!el) return; if (open && narrow.matches) el.setAttribute('inert', ''); else el.removeAttribute('inert'); });
    if (open && narrow.matches) {
      var first = panel.querySelector('a, button');
      if (first) first.focus();
    }
    updateSticky();
  }
  function menuOpen() { return !!menuBtn && menuBtn.getAttribute('aria-expanded') === 'true'; }
  function toggleMenu() { setMenu(!menuOpen()); }
  function closeMenu(refocus) {
    if (!menuOpen()) return;
    setMenu(false);
    if (refocus && menuBtn) menuBtn.focus();
  }

  /* Header actions (home): the hero already offers both paths, so the header
     button and the demo link step back while the hero buttons are in view. */
  (function () {
    var trial = document.getElementById('trial');
    if (!trial || document.body.getAttribute('data-page') !== 'landing' || !('IntersectionObserver' in window)) return;
    new IntersectionObserver(function (es) {
      document.body.classList.toggle('hero-cta-in-view', es[es.length - 1].isIntersecting);
    }).observe(trial);
  })();

  /* Bug report */
  function updateBugLink() {
    var t = encodeURIComponent(document.getElementById('bug-title').value.trim() || 'Website bug report');
    var body = document.getElementById('bug-desc').value.trim();
    var parts = ['**Page:** ' + location.href, '**Browser:** ' + navigator.userAgent];
    if (body) parts.push('\n' + body);
    document.getElementById('bug-submit').href = 'https://github.com/peter-fusek/oncofiles/issues/new?labels=bug&title=' + t + '&body=' + encodeURIComponent(parts.join('\n'));
  }
  function openBug() {
    var o = document.getElementById('bug-overlay');
    if (!o) return;
    o.classList.add('open');
    document.getElementById('bug-title').value = '';
    document.getElementById('bug-desc').value = '';
    updateBugLink();
    document.getElementById('bug-title').focus();
  }
  function closeBug() { var o = document.getElementById('bug-overlay'); if (o) o.classList.remove('open'); }

  /* Copy the welcome address (/start) */
  var welcomeAddr = '';
  function copyWelcomeAddress() {
    if (!welcomeAddr) return;
    var done = function () {
      var said = lang === 'sk' ? 'Skopírované' : 'Copied';
      document.querySelectorAll('[data-action="copyWelcomeAddress"]').forEach(function (b) { b.textContent = said; });
      var live = document.getElementById('copy-live') || document.getElementById('live-note');
      if (live) live.textContent = said;
    };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(welcomeAddr).then(done, function () { /* blocked */ });
  }

  var ACTIONS = { toggleStage: toggleStage, toggleMenu: toggleMenu, pickValue: pickValue, toggleLang: toggleLang, openBug: openBug, closeBug: closeBug, showSource: showSource, copyWelcomeAddress: copyWelcomeAddress };
  function dispatch(spec) {
    if (!spec) return;
    var parts = String(spec).split('|');
    var fn = ACTIONS[parts[0]];
    if (typeof fn === 'function') fn.apply(null, parts.slice(1));
  }
  document.addEventListener('click', function (e) {
    var el = e.target.closest('[data-action]');
    // the footer link keeps its GitHub href for pages without script
    if (el && el.tagName === 'A' && el.getAttribute('data-action') === 'openBug') e.preventDefault();
    if (el) dispatch(el.getAttribute('data-action'));
    if (e.target.id === 'bug-overlay') closeBug();
    if (!e.target.closest('#menu-toggle') && !(panel && panel.contains(e.target) && !e.target.closest('a'))) closeMenu(false);
  });
  document.addEventListener('focusin', function (e) {
    var row = e.target.closest('.vrow');
    if (row && row !== current) dispatch(row.getAttribute('data-action'));
    updateSticky();
  });
  document.addEventListener('focusout', function () { setTimeout(updateSticky, 0); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') { closeBug(); closeMenu(true); }
  });
  document.addEventListener('input', function (e) {
    if (e.target.id === 'bug-title' || e.target.id === 'bug-desc') updateBugLink();
  });

  /* Trial paths: one GET of /api/public-config (no auth, env only).
     The static page is the open state; a config with another mode shows the
     closed state, whose text exists only here (never in the static HTML).
     The e-mail path needs "open" AND a live welcome address. "nomail" = the
     config answered and the welcome address is off. */
  var WELCOME_RE = /^[a-z0-9._+-]+@[a-z0-9.-]+\.[a-z]{2,}$/i;
  var SUPPORT_MAILTO = { sk: 'mailto:podpora@zdravomat.sk', en: 'mailto:support@oncofiles.com' };
  var CLOSED_NOTE = [
    ['S vlastnými dokumentmi je to zatiaľ na pozvanie.', 'Using your own documents is by invitation for now.'],
    [' ', ' '],
    ['Napíšte nám', 'Write to us', 'support'],
    [' a pošleme vám pozvánku, alebo si zatiaľ pozrite ', ' and we will send you an invitation, or meanwhile see the '],
    ['ukážku', 'demo', '/demo'],
    ['.', '.']
  ];
  function fillClosedNote(p) {
    while (p.firstChild) p.removeChild(p.firstChild);
    CLOSED_NOTE.forEach(function (part) {
      var node = document.createElement(part[2] ? 'a' : 'span');
      if (part[2] === 'support') {
        node.setAttribute('href', SUPPORT_MAILTO[lang]);
        node.setAttribute('data-sk-href', SUPPORT_MAILTO.sk);
        node.setAttribute('data-en-href', SUPPORT_MAILTO.en);
      } else if (part[2]) node.setAttribute('href', part[2]);
      node.setAttribute('data-sk', part[0]);
      node.setAttribute('data-en', part[1]);
      node.textContent = lang === 'en' ? part[1] : part[0];
      p.appendChild(node);
    });
  }
  function applyTrialConfig(cfg) {
    var closed = !!cfg && typeof cfg.onboarding_mode === 'string' && cfg.onboarding_mode !== 'open';
    var open = !closed;
    var addr = cfg && typeof cfg.welcome_address === 'string' ? cfg.welcome_address : '';
    var mail = !!cfg && open && cfg.inbound_welcome_enabled === true && WELCOME_RE.test(addr);
    welcomeAddr = mail ? addr : '';
    if (closed) document.querySelectorAll('[data-closed-note]').forEach(fillClosedNote);
    document.querySelectorAll('[data-when="open"]').forEach(function (el) { el.hidden = !open; });
    document.querySelectorAll('[data-when="closed"]').forEach(function (el) { el.hidden = open; });
    document.querySelectorAll('[data-when="mail"]').forEach(function (el) { el.hidden = !mail; });
    document.querySelectorAll('[data-when="nomail"]').forEach(function (el) { el.hidden = !(cfg && open && !mail); });
    document.querySelectorAll('[data-welcome-address]').forEach(function (a) {
      if (mail) { a.textContent = addr; a.setAttribute('href', 'mailto:' + addr); }
      else { a.textContent = ''; a.removeAttribute('href'); }
    });
    // From 760 px the main button opens Gmail compose in a new tab (only Gmail
    // senders get a reply); on phones it stays a mailto with "Open in Gmail"
    // next to it (.gmail-link is shown on phones only).
    var compose = 'https://mail.google.com/mail/?view=cm&fs=1&to=' + encodeURIComponent(addr);
    var wide = !!(window.matchMedia && window.matchMedia('(min-width: 760px)').matches);
    document.querySelectorAll('[data-welcome-mailto]').forEach(function (a) {
      if (!mail) { a.removeAttribute('href'); a.removeAttribute('target'); return; }
      if (wide) { a.setAttribute('href', compose); a.setAttribute('target', '_blank'); a.setAttribute('rel', 'noreferrer noopener'); }
      else { a.setAttribute('href', 'mailto:' + addr); a.removeAttribute('target'); }
    });
    document.querySelectorAll('[data-welcome-gmail]').forEach(function (a) {
      if (mail) a.setAttribute('href', compose);
      else a.removeAttribute('href');
    });
  }
  if (document.querySelector('[data-when]')) {
    fetch('/api/public-config', { credentials: 'omit' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(applyTrialConfig)
      .catch(function () { /* keep the open state (the static page) */ });
  }

  /* Sticky action bar (phone, the six listed pages): appears once the hero
     buttons (#trial) or the page band leave the viewport; hides while the
     cookie bar or the menu is open, a field has focus, or the closing block
     (#join / .closing) is in view. Never shown without JS (hidden markup). */
  var sticky = document.getElementById('sticky-cta');
  var stickyState = { past: false, nearEnd: false };
  function cookieOpen() { var c = document.getElementById('cookie-banner'); return !!c && !c.hidden; }
  function fieldFocused() { var a = document.activeElement; return !!a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName); }
  function updateSticky() {
    if (!sticky) return;
    var show = stickyState.past && !stickyState.nearEnd && !cookieOpen() && !menuOpen() && !fieldFocused();
    sticky.hidden = !show;
    document.body.classList.toggle('has-sticky', show);
  }
  if (sticky && 'IntersectionObserver' in window) {
    var start = document.getElementById('trial') || document.getElementById('band');
    var end = document.getElementById('join') || document.getElementById('closing');
    if (start) new IntersectionObserver(function (es) {
      var e = es[es.length - 1];
      stickyState.past = !e.isIntersecting && e.boundingClientRect.top < 0;
      updateSticky();
    }).observe(start);
    if (end) new IntersectionObserver(function (es) {
      stickyState.nearEnd = es[es.length - 1].isIntersecting;
      updateSticky();
    }).observe(end);
    var cb = document.getElementById('cookie-banner');
    if (cb && 'MutationObserver' in window) new MutationObserver(updateSticky).observe(cb, { attributes: true, attributeFilter: ['hidden'] });
  }

  /* Deep links (#849): scroll to the #hash again once fonts and the page have
     loaded (text reflows after the first jump). Never after the person
     scrolled, typed or touched. */
  (function () {
    var userActed = false;
    function markActed() { userActed = true; }
    ['wheel', 'touchstart', 'keydown', 'pointerdown', 'mousedown'].forEach(function (type) {
      window.addEventListener(type, markActed, { capture: true, passive: true });
    });
    function settleHash() {
      if (userActed || location.hash.length < 2) return;
      var target = null;
      try { target = document.getElementById(decodeURIComponent(location.hash.slice(1))); } catch (e) { /* malformed hash */ }
      if (target) target.scrollIntoView({ behavior: 'instant', block: 'start' });
    }
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(settleHash);
    window.addEventListener('load', function () { settleHash(); setTimeout(settleHash, 400); });
  })();

  /* Showcase video (#830) on /use-cases: starts when at least half of it is in
     view, from data-start; never by itself under reduced motion or save-data. */
  (function () {
    var v = document.getElementById('atlas-video');
    if (!v) return;
    var start = parseFloat(v.getAttribute('data-start')) || 0;
    var conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    var saveData = !!(conn && conn.saveData);
    var auto = !reduceMotion && !saveData && 'IntersectionObserver' in window;
    var visible = false, userPaused = false, scriptPause = false, pendingStart = true;
    function seekToStart() { try { v.currentTime = start > 0 && start < v.duration ? start : 0; } catch (e) { /* not seekable yet */ } }
    function applyStart() { if (!pendingStart || v.readyState < 1) return; pendingStart = false; if (v.currentTime < start) seekToStart(); }
    function tryPlay() {
      if (!auto || !visible || userPaused || !v.paused) return;
      var p = v.play();
      if (p && typeof p.catch === 'function') p.catch(function () { /* blocked */ });
    }
    v.addEventListener('loadedmetadata', function () { if (!v.paused) applyStart(); });
    v.addEventListener('play', function () { userPaused = false; applyStart(); });
    v.addEventListener('pause', function () { if (scriptPause) { scriptPause = false; return; } if (!v.ended) userPaused = true; });
    v.addEventListener('seeking', function () { if (v.paused && v.readyState >= 1) pendingStart = false; });
    v.addEventListener('ended', function () { seekToStart(); if (!auto) return; var p = v.play(); if (p && typeof p.catch === 'function') p.catch(function () { /* noop */ }); });
    v.addEventListener('emptied', function () { pendingStart = true; userPaused = false; scriptPause = false; tryPlay(); });
    if (!auto) return;
    new IntersectionObserver(function (entries) {
      var e = entries[entries.length - 1];
      visible = e.isIntersecting && e.intersectionRatio >= 0.5;
      if (visible) tryPlay();
      else if (!v.paused) { scriptPause = true; v.pause(); }
    }, { threshold: [0, 0.5] }).observe(v);
    var near = new IntersectionObserver(function (entries) {
      if (!entries.some(function (e) { return e.isIntersecting; })) return;
      v.preload = 'auto';
      near.disconnect();
    }, { rootMargin: '600px 0px' });
    near.observe(v);
  })();

  var urlLang = null;
  try { var q = new URLSearchParams(location.search).get('lang'); if (q === 'en' || q === 'sk') urlLang = q; } catch (e) { /* noop */ }
  current = document.querySelector('.vrow[aria-pressed="true"]');
  if (!serverRendered) {
    var initial = urlLang || load('oncofiles_lang') || 'sk';
    lang = 'sk';
    if (initial === 'en') applyLang('en');
  }
  if (document.readyState === 'complete') startStage();
  else window.addEventListener('load', startStage);
})();
