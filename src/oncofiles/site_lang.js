/* Zdravomat (zdravomat.sk, Slovak) and Oncofiles (oncofiles.com, English):
   one app, two sites (site_lang.py). Served and referenced only while
   SK_SITE_URL is set; the server renders each page in its site's language and
   marks <html data-site="sk|en" data-site-alt="<same page on the other site>">.

   1. English site: a visitor whose first browser language is Slovak is sent
      ONCE (location.replace, once per tab session) to the Slovak page, unless
      they chose English (?lang=en, or a stored oncofiles_lang = "en") or the
      client is a bot.
   2. oncofiles_lang is kept equal to the site's language, so the page scripts
      (landing, demo, dashboard demo) draw the language the server rendered.
   3. A click on the toggle link to the Slovak site counts as choosing Slovak;
      the link keeps the #fragment (the section ids are the same on both sites).
   4. An explicit choice (?lang=en on the English site, a click on the toggle)
      also sets the first-party cookie oncofiles_lang_choice on this domain
      (an explicit "en" always wins over the Slovak-browser redirect) and, on
      the English site, stores it for a signed-in account
      (POST /api/preferences/lang; without a session the server says 401 and
      nothing happens).
   No inline handler: the CSP stays as strict as before. */
(function () {
  var root = document.documentElement;
  var site = root.getAttribute('data-site');
  if (site !== 'sk' && site !== 'en') return;
  var KEY = 'oncofiles_lang';
  var ONCE = 'oncofiles_site_redirected';

  function load(store, k) { try { return store.getItem(k); } catch (e) { return null; } }
  function save(store, k, v) { try { store.setItem(k, v); } catch (e) { /* private mode */ } }
  function isBot() {
    if (navigator.webdriver) return true;
    return /bot|crawl|spider|slurp|preview|facebookexternalhit|embedly|lighthouse|headless|inspection|mediapartners|validator|whatsapp|telegram/i
      .test(navigator.userAgent || '');
  }
  var CHOICE = 'oncofiles_lang_choice';
  function readChoice() {
    var m = /(?:^|;\s*)oncofiles_lang_choice=(sk|en)(?:;|$)/.exec(document.cookie || '');
    return m ? m[1] : null;
  }
  function choose(lang) {
    try {
      document.cookie = CHOICE + '=' + lang + '; Max-Age=31536000; Path=/; SameSite=Lax' +
        (location.protocol === 'https:' ? '; Secure' : '');
    } catch (e) { /* cookies off */ }
    if (site !== 'en' || !window.fetch) return;
    try {
      fetch('/api/preferences/lang', {
        method: 'POST', credentials: 'same-origin', keepalive: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ lang: lang })
      }).catch(function () { /* not signed in */ });
    } catch (e) { /* old browser */ }
  }
  function prefersSlovak() {
    var first = (navigator.languages && navigator.languages[0]) || navigator.language || '';
    return first.toLowerCase().indexOf('sk') === 0;
  }

  var params = null;
  try { params = new URLSearchParams(location.search); } catch (e) { /* old browser */ }
  var urlLang = params ? params.get('lang') : null;
  var alt = root.getAttribute('data-site-alt');
  // Only an http(s) URL is ever followed (the server writes the other site's
  // address here); anything else, e.g. a javascript: URL, is ignored.
  if (alt && !/^https?:\/\/[^\/\\]/i.test(alt)) alt = null;

  if (site === 'en') {
    if (urlLang === 'en') {
      save(localStorage, KEY, 'en');
      if (readChoice() !== 'en') choose('en');
    } else if (alt && readChoice() !== 'en' && load(localStorage, KEY) !== 'en' &&
               !load(sessionStorage, ONCE) &&
               !isBot() && prefersSlovak()) {
      save(sessionStorage, ONCE, '1');
      if (params) params.delete('lang');
      var qs = params ? params.toString() : '';
      location.replace(alt + (qs ? (alt.indexOf('?') === -1 ? '?' : '&') + qs : '') + location.hash);
      return;
    }
  }
  save(localStorage, KEY, site);

  document.addEventListener('click', function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a.site-switch') : null;
    if (!a) return;
    if (site === 'en') save(localStorage, KEY, 'sk');
    choose(site === 'en' ? 'sk' : 'en');
    if (location.hash.length > 1 && a.href.indexOf('#') === -1) a.href = a.href + location.hash;
  });
})();
