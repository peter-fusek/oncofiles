    /* All data rendered via safe DOM methods — textContent for strings, createElement for structure.
       The esc() helper is used only as a safety net for the few cases where we build HTML strings
       from our own authenticated API responses (numeric/boolean fields). */

    /* ── #525: inline event-handler delegation ────────────────────────
       Pre-#525 every interactive element used `onclick="foo()"` style
       inline handlers, which forced CSP `script-src-attr 'unsafe-inline'`.
       The dispatcher below routes every click / change / input to the
       function named in `data-action` / `data-change` / `data-input`,
       so the HTML carries pure data and CSP can lock attribute-level
       script execution to 'none'.

       Spec format:  "fnName"               → fn()
                     "fnName|arg1|arg2"     → fn('arg1', 'arg2')
                     "fnName|@this"         → fn(targetElement)
                     "fnName|@value"        → fn(targetElement.value)
                     "foo|x|@this|y"        → fn('x', targetElement, 'y')
       Multiple actions chain with `;`:  "setDocFilter|ready;showDocList"
    */
    /* Demo mode (the public /demo page): the same page and script, fed by one
       invented patient from /api/demo-data. No sign-in, nothing is written. */
    var DEMO = document.documentElement.getAttribute('data-demo') === '1';
    var DEMO_ALLOWED_PATHS = ['/api/demo-data'];
    // #1285: the Google Analytics hit, only after the visitor accepted analytics
    // cookies (consent.js), only https, only the GA collect path on its hosts.
    // Nothing of the demo patient is in it (consent.js sends the page path only).
    var DEMO_GA_HOST = /(^|\.)(google-analytics\.com|analytics\.google\.com)$/;
    function demoAnalyticsHit(target) {
      var granted = false;
      try { granted = localStorage.getItem('oncofiles_analytics_consent') === 'granted'; }
      catch (e) { granted = false; }
      return granted && target.protocol === 'https:' && DEMO_GA_HOST.test(target.hostname) &&
        target.pathname === '/g/collect';
    }
    if (DEMO) {
      // Chokepoint: in demo mode the page can reach nothing but the demo data.
      var _nativeFetch = window.fetch.bind(window);
      window.fetch = function (input, init) {
        var target;
        try { target = new URL(typeof input === 'string' ? input : (input && input.url) || '', location.origin); }
        catch (e) { return Promise.reject(new Error('demo: request blocked')); }
        if (demoAnalyticsHit(target)) return _nativeFetch(input, init);
        if (target.origin !== location.origin || DEMO_ALLOWED_PATHS.indexOf(target.pathname) === -1) {
          return Promise.reject(new Error('demo: request blocked: ' + target.pathname));
        }
        return _nativeFetch(input, init);
      };
      // The upload (#921) uses XMLHttpRequest for its progress bar: the same
      // chokepoint for XHR, so no request of the demo can leave this page.
      var _nativeXhrOpen = XMLHttpRequest.prototype.open;
      XMLHttpRequest.prototype.open = function (method, url) {
        var target = new URL(String(url || ''), location.origin);
        if (demoAnalyticsHit(target)) return _nativeXhrOpen.apply(this, arguments);
        if (target.origin !== location.origin || DEMO_ALLOWED_PATHS.indexOf(target.pathname) === -1) {
          throw new Error('demo: request blocked: ' + target.pathname);
        }
        return _nativeXhrOpen.apply(this, arguments);
      };
    }
    // #1618: the only functions markup may call. A data-action naming anything
    // else on `window` is refused, so injected markup cannot reach a browser
    // API or a helper. A new action is added here (tests/test_1618_action_registry.py).
    var ACTIONS = Object.assign(Object.create(null), {
      approveQuarantine: 1, archiveArtifact: 1, askChatSuggestion: 1,
      closeAssistantLink: 1, openAssistantLink: 1, cancelExerciseEdit: 1,
      cancelExerciseLink: 1, cancelHfStepUp: 1, closeBugReport: 1,
      closeHealthFactCorrection: 1, closeQuickLook: 1, closeWizard: 1, confirmAgentRule: 1,
      confirmExercise: 1, dismissAgentRule: 1,
      confirmHealthFact: 1, confirmInboxAsIs: 1, confirmReviewAsIs: 1, connectWithings: 1,
      copyAppleHealthToken: 1, copyBuilderKey: 1, copyInboundAddress: 1, copyPublicLink: 1,
      copyText: 1, createAppleHealthToken: 1, createBuilderKey: 1, createPublicLink: 1,
      curatedNightly: 1, curatedReport: 1, curatedRun: 1, decideOffer: 1,
      deleteChatConversation: 1, disconnectAppleHealth: 1, disconnectDrive: 1,
      disconnectWithings: 1, dismissHealthFact: 1, downloadInboundVcard: 1,
      downloadPatientExport: 1, editExercise: 1, generateConnectToken: 1, hideOnboarding: 1,
      hideOnboardingClosed: 1, hideShareModal: 1, inviteMember: 1, loadSources: 1,
      loadVisitBrief: 1, logout: 1, newChatConversation: 1, onboardingAsk: 1,
      onboardingSendByEmail: 1, onboardingUpload: 1, openBriefSource: 1, openBugReport: 1,
      openChatCitation: 1, openChatConversation: 1, openDocById: 1, openExerciseLink: 1,
      openExerciseSource: 1, openHealthFactCorrection: 1, openSettings: 1,
      pickMemberLang: 1, printVisitBrief: 1, quickLookStep: 1, refresh: 1,
      rejectQuarantine: 1, renewMember: 1, renewPublicLink: 1, resendMember: 1,
      restoreChatConversation: 1, restoreQuarantine: 1, retryChat: 1,
      revokeAllAssistants: 1, revokeAssistant: 1, revokeBuilderKey: 1, revokeLegacyToken: 1,
      revokeMember: 1, revokePublicLink: 1, rotateInboundAddress: 1, rrConfirmCancel: 1,
      rrConfirmCheck: 1, rrConfirmGo: 1, rrSelectPatient: 1, rrStart: 1, rrToggle: 1,
      saveAppleHealthSettings: 1, saveCalendarSelection: 1, saveExerciseCorrection: 1,
      saveExerciseLink: 1, saveGmailLabel: 1, saveHealthFactCorrection: 1,
      savePatientDetails: 1, saveRecordSubject: 1, searchDocs: 1, selectPatient: 1, sendAppleHealthExport: 1,
      sendChat: 1, setDashLang: 1, setDocFilter: 1, setDocView: 1, setGridSort: 1,
      setLifecycleMails: 1, setLlmUsageDays: 1, setLlmUsageGroup: 1, setQuarantineView: 1,
      setSchedFilter: 1, setTipsPref: 1, showDocList: 1, showExercise: 1,
      showGdriveSetup: 1, showOnboarding: 1, showShareModal: 1, showPage: 1,
      skipToContent: 1, sourceConsentCancel: 1, sourceConsentChecked: 1,
      sourceConsentContinue: 1, speakExercise: 1, startSourceConsent: 1,
      stopCalendarSelection: 1, stopChat: 1, stopGmailLabel: 1, switchShareTab: 1,
      toggleAccountMenu: 1, toggleAdminPanel: 1, toggleChatTrace: 1, toggleGeneticsGroup: 1,
      toggleMemberAi: 1, toggleOnboarding: 1, togglePatientArchive: 1,
      toggleQuarantineBody: 1, toggleRowMenu: 1, toggleSortDir: 1, toggleUploadPanel: 1,
      triggerManualSync: 1, unlinkExerciseVideo: 1, uploadAppleHealthExport: 1,
      uploadFromInput: 1, useAnotherAccount: 1, wizardFinish: 1, wizardFinishConnect: 1,
      wizardFolderConfirmBack: 1, wizardFolderConfirmGo: 1, wizardFolderConfirmRetry: 1,
      wizardFolderDobGo: 1, wizardFolderNewToggle: 1, wizardFolderOpen: 1,
      wizardFolderTargetUpdate: 1, wizardFolderUp: 1, wizardSkipToEnd: 1,
      wizardStep1Submit: 1, wizardStep2Auth: 1, wizardStep2LoadFolders: 1,
      wizardStep2SetFolder: 1, wizardTypeChanged: 1
    });

    // Actions that write or need an account: in the demo they only explain themselves.
    var DEMO_BLOCKED_ACTIONS = {
      showOnboarding: 1, showGdriveSetup: 1, triggerManualSync: 1, wizardFinishConnect: 1,
      generateConnectToken: 1, togglePatientArchive: 1, logout: 1, rotateInboundAddress: 1,
      approveQuarantine: 1, rejectQuarantine: 1, restoreQuarantine: 1, confirmReviewAsIs: 1,
      confirmInboxAsIs: 1,
      disconnectDrive: 1, downloadPatientExport: 1,
      // confirming or dismissing a proposed assistant rule writes on the server
      confirmAgentRule: 1, dismissAgentRule: 1,
      // #1173: invitations write on the server and send mail
      inviteMember: 1, resendMember: 1, revokeMember: 1, decideOffer: 1,
      // #1217 / #1219: the AI-connector switch and the renewal write too
      toggleMemberAi: 1, renewMember: 1,
      createPublicLink: 1, revokePublicLink: 1, copyPublicLink: 1, renewPublicLink: 1,
      // #1386: builder keys and the legacy tokens write on the server
      createBuilderKey: 1, copyBuilderKey: 1, revokeBuilderKey: 1, revokeLegacyToken: 1,
      // #1562: revoking a connected assistant (one or all) writes on the server
      revokeAssistant: 1, revokeAllAssistants: 1,
      // #1562: confirming, correcting and dismissing a saved health fact write
      // (and ask Google for a fresh sign-in); opening the form only shows it
      confirmHealthFact: 1, dismissHealthFact: 1, saveHealthFactCorrection: 1,
      // #1305: Apple Health token, settings, disconnect and the export upload write
      createAppleHealthToken: 1, copyAppleHealthToken: 1, disconnectAppleHealth: 1,
      saveAppleHealthSettings: 1, uploadAppleHealthExport: 1, sendAppleHealthExport: 1,
      // #1306: Withings is never shown in the demo; listed for safety
      connectWithings: 1, disconnectWithings: 1,
      // #1318: going to Google, saving a label / calendars and stopping write
      // (the consent step itself only shows its text)
      sourceConsentContinue: 1, saveGmailLabel: 1, stopGmailLabel: 1,
      saveCalendarSelection: 1, stopCalendarSelection: 1,
      // #1353: confirming and correcting an exercise write (reading aloud is
      // local to the browser, so speakExercise is NOT here)
      confirmExercise: 1, saveExerciseCorrection: 1, saveExerciseLink: 1, unlinkExerciseVideo: 1,
      // #1408: archiving a registered artifact writes
      archiveArtifact: 1,
      // confirming or dismissing a rule an assistant proposed writes
      confirmAgentRule: 1, dismissAgentRule: 1,
      // #1557: setting whose record this is writes
      saveRecordSubject: 1,
      // the name, date of birth and record type are written on the server
      savePatientDetails: 1,
      // #1024: sendChat is NOT here: in the demo it answers from the scripted
      // set inside the page (demoSendChat) and never sends anything
      // #1022: deleting and restoring a saved conversation write on the server
      deleteChatConversation: 1, restoreChatConversation: 1
    };

    window._dispatch = function (spec, target) {
      if (!spec) return;
      String(spec).split(';').forEach(function (one) {
        one = one.trim();
        if (!one) return;
        var parts = one.split('|');
        if (DEMO && DEMO_BLOCKED_ACTIONS[parts[0]]) { demoNotice(); return; }
        var fn = ACTIONS[parts[0]] ? window[parts[0]] : null;
        if (typeof fn !== 'function') {
          console.warn('data-action: function not found:', parts[0]);
          return;
        }
        var args = parts.slice(1).map(function (a) {
          if (a === '@this') return target;
          if (a === '@value') return target.value;
          return a;
        });
        try { fn.apply(null, args); } catch (e) { console.error('data-action failed:', parts[0], e); }
      });
    };
    document.addEventListener('click', function (e) {
      var t = e.target.closest('[data-action]');
      if (t) window._dispatch(t.dataset.action, t);
    });
    document.addEventListener('change', function (e) {
      var t = e.target.closest('[data-change]');
      if (t) window._dispatch(t.dataset.change, t);
    });
    document.addEventListener('input', function (e) {
      var t = e.target.closest('[data-input]');
      if (t) window._dispatch(t.dataset.input, t);
    });

    // #529: the session is the HttpOnly `__Host-oncofiles_session` cookie, which
    // every same-origin fetch/XHR carries (fetch's default credentials are
    // 'same-origin'). No script ever holds the session token; `authMode`
    // is only a non-secret "signed in" marker for this tab.
    let authMode = '';  // 'session' when signed in
    // #1645 (B11): the administration is its own page. Same shell, same sign-in;
    // a signed-in person who is no admin is sent to the documents (openAdminPage).
    var ADMIN_PAGE = !DEMO && /^\/dashboard\/admin\/?$/.test(location.pathname);
    var PAGE_REVEAL_MAX_MS = 6000;  // a slow answer never keeps the page back longer
    var pageRevealTimer = null;
    let sortCol = 'uploaded_at';  // newest upload first on load
    let sortAsc = false;
    let docsData = [];
    let autoRefreshTimer = null;

    // ── Helpers ──────────────────────────────────────────────────────────

    /** HTML-escape a string (safety net for API data rendered in HTML context). */
    function esc(s) {
      const d = document.createElement('div');
      d.textContent = s || '';
      return d.innerHTML;
    }

    // ── Language toggle (SK/EN) ─────────────────────────────────────────
    // #1591: a first visit (nothing stored) opens in the language the server
    // rendered the page in (<html lang>): English on oncofiles.com, Slovak for
    // ?lang=sk and on the Slovak site. Anything else is English, never a
    // Slovak page for an English browser.
    function initialDashLang() {
      var stored = null;
      try { stored = localStorage.getItem('oncofiles_lang'); } catch (e) { /* private mode */ }
      if (stored === 'sk' || stored === 'en') return stored;
      var rendered = String(document.documentElement.getAttribute('lang') || '').toLowerCase();
      return rendered === 'sk' ? 'sk' : 'en';
    }
    var dashLang = initialDashLang();
    // ?lang=sk|en of the entry URL (the Slovak site and the site switch link
    // here with it): the "domain" signal of a new account's initial language.
    var entryLang = null;

    // fromServer = true: the account's stored language applied on return, not
    // a choice; a click (the data-action dispatcher) is an explicit choice and
    // is stored for the account (POST /api/preferences/lang).
    function setDashLang(lang, fromServer) {
      dashLang = lang;
      if (fromServer !== true) saveLangChoice(lang);
      localStorage.setItem('oncofiles_lang', dashLang);
      applyDashLang();
      applyMcpUrl();
      syncMemberLang();
      // names, dates and file names are formatted per language: draw them again
      if (typeof relabelPatients === 'function' && patientsCache.length) relabelPatients();
      if (typeof renderTable === 'function' && docsData.length) renderTable();
      if (typeof renderActivity === 'function' && activityData) renderActivity(null);
      if (typeof renderQuickLook === 'function' && quickLook && quickLook.id !== null) renderQuickLook();
      var gate = document.getElementById('auth-gate');
      if (gate && !gate.hidden) renderGoogleButton();
    }

    function saveLangChoice(lang) {
      if (DEMO || authMode !== 'session' || (lang !== 'sk' && lang !== 'en')) return;
      fetch('/api/preferences/lang', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ lang: lang })
      }).catch(function () { /* the choice still applies on this device */ });
    }

    // #1136 phase 2: the account's lifecycle e-mails toggle in the footer
    // (app only; hidden for the operator bearer and until the server knows the
    // account). POST /api/preferences/mail; a failure puts the box back.
    function applyMailPref(on, tips) {
      var row = document.getElementById('mail-pref');
      var box = document.getElementById('mail-pref-box');
      var tipsBox = document.getElementById('tips-pref-box');
      if (!row || !box) return;
      if (DEMO || authMode !== 'session' || typeof on !== 'boolean') { row.hidden = true; return; }
      box.checked = on;
      if (tipsBox) { tipsBox.checked = tips === true; tipsBox.disabled = !on; }
      row.hidden = false;
    }

    // #1136 tips series: opt-in only; off while lifecycle mails are off
    function setTipsPref(box) { saveMailPref(box, 'tips'); }

    function setLifecycleMails(box) {
      var tipsBox = document.getElementById('tips-pref-box');
      if (tipsBox) tipsBox.disabled = !box.checked;
      saveMailPref(box, 'lifecycle_mails');
    }

    function saveMailPref(box, key) {
      var status = document.getElementById('mail-pref-status');
      var want = !!box.checked;
      var payload = {};
      payload[key] = want;
      if (status) status.textContent = '';
      fetch('/api/preferences/mail', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify(payload)
      }).then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        if (status) setI18n(status, 'Uložené.', 'Saved.');
      }).catch(function () {
        box.checked = !want;
        if (status) setI18n(status, 'Nepodarilo sa uložiť. Skúste to znova.', 'Could not save. Please try again.');
      });
    }

    // The account's stored language decides the dashboard language on return:
    // an explicit choice always, a first guess only when the URL named none.
    function applyServerLang(lang, source) {
      if (lang !== 'sk' && lang !== 'en' || lang === dashLang) return;
      if (source !== 'explicit' && entryLang) return;
      setDashLang(lang, true);
    }

    function toggleDashLang() {
      setDashLang(dashLang === 'sk' ? 'en' : 'sk');
    }

    // data-html i18n strings (sign-in legal line, bug paste zone) hold text and
    // same-site links only. They are parsed in an inert document and rebuilt node
    // by node: text as text, <a> only with a site-relative href, anything else as
    // its text. No markup from an attribute is ever assigned as HTML (CodeQL
    // js/xss-through-dom).
    function renderI18nHtml(el, text) {
      var doc = new DOMParser().parseFromString('<body>' + text + '</body>', 'text/html');
      while (el.firstChild) el.removeChild(el.firstChild);
      Array.prototype.forEach.call(doc.body.childNodes, function(node) {
        if (node.nodeType === 1 && node.tagName === 'A') {
          var href = node.getAttribute('href') || '';
          if (href.charAt(0) === '/' && href.charAt(1) !== '/' && href.indexOf('\\') === -1) {
            var a = document.createElement('a');
            a.setAttribute('href', href);
            a.textContent = node.textContent;
            el.appendChild(a);
            return;
          }
        }
        el.appendChild(document.createTextNode(node.textContent));
      });
    }

    function applyDashLang() {
      document.documentElement.lang = dashLang;
      var skBtn = document.getElementById('lang-btn-sk');
      var enBtn = document.getElementById('lang-btn-en');
      if (skBtn && enBtn) {
        skBtn.setAttribute('aria-current', dashLang === 'sk' ? 'true' : 'false');
        enBtn.setAttribute('aria-current', dashLang === 'en' ? 'true' : 'false');
      }
      // NOTE: data-html attribute is only used on developer-controlled elements
      // with hardcoded SK/EN translations — never with user input. This is safe.
      document.querySelectorAll('[data-sk][data-en]').forEach(function(el) {
        var text = dashLang === 'sk' ? el.getAttribute('data-sk')
          : el.getAttribute('data-en');
        if (el.hasAttribute('data-html')) {
          renderI18nHtml(el, text);
        } else {
          el.textContent = text;
        }
      });
      // Links with a page per language (#1008: /sk/privacy vs /privacy)
      document.querySelectorAll('[data-sk-href][data-en-href]').forEach(function(el) {
        el.setAttribute('href', el.getAttribute('data-' + dashLang + '-href'));
      });
      // Placeholder i18n for inputs
      document.querySelectorAll('[data-sk-placeholder][data-en-placeholder]').forEach(function(el) {
        el.placeholder = dashLang === 'sk' ? el.getAttribute('data-sk-placeholder') : el.getAttribute('data-en-placeholder');
      });
      // aria-label i18n (#1023: the chat's suggestion group)
      document.querySelectorAll('[data-sk-label][data-en-label]').forEach(function(el) {
        el.setAttribute('aria-label', el.getAttribute('data-' + dashLang + '-label'));
      });
    }

    // Apply language on load
    applyDashLang();

    /** Give a dynamically built element both languages; applyDashLang() keeps it in sync. */
    function setI18n(el, sk, en) {
      el.setAttribute('data-sk', sk);
      el.setAttribute('data-en', en);
      el.textContent = dashLang === 'sk' ? sk : en;
      return el;
    }

    // ── Armed buttons (#1645 WP11) ───────────────────────────────────────
    // The first click turns the button red and says "Click again"; what the
    // second click does stands in the card's status line. The button keeps its
    // size: the CSS reserves both labels, "Click again" while it rests
    // (data-armable) and the resting label while it is armed (data-rest).
    var ARMED_LABEL = ['Kliknite znova', 'Click again'];

    function armButton(btn) {
      if (!btn) return;
      if (!btn.classList.contains('armed')) btn.setAttribute('data-rest', btn.textContent.trim());
      btn.classList.add('armed');
      setI18n(btn, ARMED_LABEL[0], ARMED_LABEL[1]);
    }

    /** #1645 U-113: the first Tab stop of the page. */
    function skipToContent() {
      var main = document.getElementById('main');
      if (main) main.focus();
    }

    /** "…" at the end of a row: what else can be done with it. */
    function rowMenu(items) {
      var wrap = document.createElement('div');
      wrap.className = 'row-menu';
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-icon';
      btn.setAttribute('data-action', 'toggleRowMenu|@this');
      btn.setAttribute('aria-expanded', 'false');
      btn.setAttribute('data-sk-label', 'Viac');
      btn.setAttribute('data-en-label', 'More');
      btn.setAttribute('aria-label', dashLang === 'sk' ? 'Viac' : 'More');
      var dots = document.createElement('span');
      dots.className = 'row-menu-dots';
      dots.setAttribute('aria-hidden', 'true');
      btn.appendChild(dots);
      var panel = document.createElement('div');
      panel.className = 'row-menu-panel';
      panel.hidden = true;
      items.forEach(function (item) { panel.appendChild(item); });
      wrap.appendChild(btn);
      wrap.appendChild(panel);
      return wrap;
    }

    function toggleRowMenu(btn) {
      var panel = btn.nextElementSibling;
      var open = panel.hidden;
      closeRowMenus();
      panel.hidden = !open;
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    /** Close every open row menu; true when there was one. */
    function closeRowMenus(focusBack) {
      var closed = false;
      document.querySelectorAll('.row-menu-panel').forEach(function (panel) {
        if (panel.hidden) return;
        panel.hidden = true;
        closed = true;
        var btn = panel.previousElementSibling;
        btn.setAttribute('aria-expanded', 'false');
        if (focusBack) btn.focus();
      });
      return closed;
    }
    document.addEventListener('click', function (e) {
      if (!e.target.closest || !e.target.closest('.row-menu')) closeRowMenus();
    });

    function disarmButton(btn, sk, en) {
      if (!btn) return;
      btn.classList.remove('armed');
      setI18n(btn, sk, en);
    }

    /** Grey lines while something loads; the words are for a screen reader. */
    function skeletonLines(n, sk, en) {
      var box = document.createElement('div');
      var text = document.createElement('span');
      text.className = 'sr-only';
      box.appendChild(setI18n(text, sk, en));
      for (var i = 0; i < n; i++) {
        var line = document.createElement('div');
        line.className = 'skeleton skeleton-line';
        box.appendChild(line);
      }
      return box;
    }

    /** Clear all children of an element. */
    function clearEl(el) {
      while (el.firstChild) el.removeChild(el.firstChild);
    }

    // ── Patient state ─────────────────────────────────────────────────
    var currentPatientId = localStorage.getItem('oncofiles_patient_id') || '';
    var patientsCache = [];
    var patientsListOk = false;  // #1159: /api/patients answered at least once

    /** #898: the same-origin /authorize URL to return to after sign-in, or ''.
        Declared before init() runs, so its initializer never resets it. */
    var authorizeNext = '';
    var AUTHORIZE_NEXT_MAX_LEN = 4096;

    // ── Init─────────────────────────────────────────────────────────────

    (function init() {
      // #500: bearer tokens MUST NOT be accepted from URL query params.
      // Even with replaceState() cleanup, the token has already been logged
      // by reverse proxies, browser history, and any analytics middleware.
      // If a ?token= is present, scrub it from the URL but do NOT use it.
      var params = new URLSearchParams(window.location.search);
      if (params.has('token')) {
        console.warn('Dashboard ignored ?token= URL param (#500). Use the Authorization header or sign in with Google.');
        params.delete('token');
        var cleanQs = params.toString();
        var cleanUrl = window.location.pathname + (cleanQs ? '?' + cleanQs : '');
        window.history.replaceState({}, '', cleanUrl);
      }
      // ?lang=sk|en picks the language (the demo's hreflang links use it)
      var wantLang = params.get('lang');
      if (wantLang === 'sk' || wantLang === 'en') {
        dashLang = wantLang; entryLang = wantLang;
        // remembered on this device, so a later visit without ?lang keeps it
        try { localStorage.setItem('oncofiles_lang', wantLang); } catch (e) { /* private mode */ }
        applyDashLang();
      }
      if (DEMO) {
        ensureDemoData().then(showDashboard).catch(function () {
          document.getElementById('dashboard').hidden = false;
          showError(dashLang === 'sk' ? 'Ukážku sa nepodarilo načítať.' : 'The demo could not be loaded.');
        });
        return;
      }
      // #529 migration: a token kept by an older dashboard is never used
      // again (the cookie set at that same sign-in carries the session).
      try { sessionStorage.removeItem('oncofiles_token'); } catch (e) { /* storage off */ }
      authMode = sessionStorage.getItem('oncofiles_auth_mode') === 'session' ? 'session' : '';

      // #898: /authorize without a session cookie sends the browser here with
      // ?next=<that /authorize URL>. Always sign in (the cookie is what was
      // missing), then go back.
      authorizeNext = safeAuthorizeNext(params.get('next'));
      if (authorizeNext) {
        var note = document.getElementById('auth-connect-note');
        if (note) note.hidden = false;
        initGoogleSignIn();
        return;
      }

      if (authMode) {
        showDashboard();
      } else {
        initGoogleSignIn();
        probeCookieSession();
      }
    })();

    /** #529: a new tab of a signed-in browser already has the cookie; a quiet
        same-origin request finds out and skips the sign-in gate. */
    function probeCookieSession() {
      fetch('/api/patients', { credentials: 'same-origin' })
        .then(function (r) {
          if (!r.ok || authMode) return;
          authMode = 'session';
          try { sessionStorage.setItem('oncofiles_auth_mode', 'session'); } catch (e) { /* storage off */ }
          showDashboard();
        })
        .catch(function () { /* stay on the sign-in gate */ });
    }

    /** Mirrors server._safe_authorize_next: only /authorize or /authorize?..., printable ASCII, no \ or #. */
    function safeAuthorizeNext(value) {
      if (typeof value !== 'string' || !value || value.length > AUTHORIZE_NEXT_MAX_LEN) return '';
      if (value !== '/authorize' && value.indexOf('/authorize?') !== 0) return '';
      for (var i = 0; i < value.length; i++) {
        var c = value.charCodeAt(i);
        if (c <= 0x20 || c >= 0x7f || value[i] === '\\' || value[i] === '#') return '';
      }
      return value;
    }

    function initGoogleSignIn() {
      document.getElementById('auth-gate').hidden = false;
      // Fetch client_id from server config
      fetch('/dashboard/config')
        .then(function(r) { return r.json(); })
        .then(function(cfg) {
          if (!cfg.client_id) {
            showAuthError('failed');
            return;
          }
          // Wait for GSI library to load (max 10 seconds)
          var gsiRetries = 0;
          function tryInit() {
            if (typeof google !== 'undefined' && google.accounts) {
              google.accounts.id.initialize({
                client_id: cfg.client_id,
                callback: handleGoogleCredential,
                ux_mode: 'popup',
                use_fedcm_for_prompt: true
              });
              renderGoogleButton();
            } else if (gsiRetries++ < 50) {
              setTimeout(tryInit, 200);
            } else {
              showAuthError('failed');
            }
          }
          tryInit();
        })
        .catch(function(e) {
          showAuthError('failed');
        });
    }

    function handleGoogleCredential(response) {
      // Send credential to server for verification
      fetch('/dashboard/verify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ credential: response.credential, entry_lang: entryLang || undefined })
      })
        .then(function(r) {
          // #1645 U-073: a code per answer, the text in the page language
          if (r.status === 403) throw new Error('no_access');
          if (r.status === 401) throw new Error('google_failed');
          if (!r.ok) throw new Error('failed');
          return r.json();
        })
        .then(function(data) {
          // #529: the server set the HttpOnly session cookie; the body has no token.
          authMode = 'session';
          sessionStorage.setItem('oncofiles_auth_mode', 'session');
          sessionStorage.setItem('oncofiles_email', data.email || '');
          sessionStorage.setItem('oncofiles_name', data.name || '');
          applyServerLang(data.ui_lang, data.ui_lang_source);
          // #898: the session cookie is set now; finish the connector's OAuth flow.
          var back = safeAuthorizeNext(authorizeNext);
          // The target is always this site's /authorize: a constant path plus the
          // validated query string (CodeQL js/client-side-unvalidated-url-redirection).
          if (back) { window.location.replace('/authorize' + back.slice('/authorize'.length)); return; }
          showDashboard();
        })
        .catch(function(e) {
          showAuthError(e && e.message);
        });
    }

    // #1645 U-073: sign-in errors are codes; the text is always in the page
    // language, never a server sentence or an exception message
    var AUTH_ERROR_TEXT = {
      google_failed: ['Prihlásenie cez Google sa nepodarilo. Skúste to znova.', 'Google sign-in did not go through. Try again.'],
      no_access: ['Tento účet Google zatiaľ nemá prístup. Skúste iný účet alebo ukážku.', 'This Google account has no access yet. Try another account or the demo.'],
      failed: ['Prihlásenie sa nepodarilo. Skúste to o minútu znova.', 'Sign-in failed. Try again in a minute.']
    };
    function showAuthError(code) {
      var el = document.getElementById('auth-error');
      var t = AUTH_ERROR_TEXT[code] || AUTH_ERROR_TEXT.failed;
      setI18n(el, t[0], t[1]);
      el.hidden = false;
    }

    // #1645 U-008: the Google button follows the page language (drawn again
    // on a language change); an explicit width keeps it from collapsing
    function renderGoogleButton() {
      var holder = document.getElementById('g_id_signin');
      if (!holder || typeof google === 'undefined' || !google.accounts || !google.accounts.id) return;
      clearEl(holder);
      google.accounts.id.renderButton(holder, {
        theme: 'filled_black', size: 'large', text: 'signin_with', shape: 'rectangular',
        locale: dashLang === 'sk' ? 'sk' : 'en', width: 280
      });
    }

    function showDashboard() {
      var gate = document.getElementById('auth-gate');
      if (gate) gate.hidden = true;
      document.getElementById('dashboard').hidden = false;
      // Show user info
      var email = sessionStorage.getItem('oncofiles_email') || '';
      var name = sessionStorage.getItem('oncofiles_name') || '';
      var userEl = document.getElementById('user-info');
      if (email && userEl) userEl.textContent = name || email;
      if (ADMIN_PAGE) {
        openAdminPage();
        if (autoRefreshTimer) clearInterval(autoRefreshTimer);
        autoRefreshTimer = setInterval(refresh, 60000);
        return;
      }
      showPageSkeleton();
      var patientsLoaded = loadPatients().then(function() { loadGermlineBanner(); refresh(); });
      if (DEMO) return;  // static invented data: nothing to poll
      var statusLoaded = loadOnboardingStatus();
      // First visit: no patient yet and onboarding open -> straight into the wizard.
      patientsLoaded.then(function() { return statusLoaded; }).then(maybeStartFirstVisit);
      if (autoRefreshTimer) clearInterval(autoRefreshTimer);
      autoRefreshTimer = setInterval(refresh, 60000);
    }

    function logout() {
      // #510/#529: the server revokes the cookie's session and clears the
      // cookie. Fire-and-forget — we always proceed with the local cleanup
      // even if the network call fails (offline logout is still better than
      // no logout).
      try {
        fetch('/api/logout', {
          method: 'POST',
          credentials: 'same-origin',
          keepalive: true,
        }).catch(function(){ /* offline / network failure — local cleanup still runs */ });
      } catch (e) { /* never block logout on a script error */ }
      sessionStorage.removeItem('oncofiles_token');
      sessionStorage.removeItem('oncofiles_auth_mode');
      sessionStorage.removeItem('oncofiles_email');
      sessionStorage.removeItem('oncofiles_name');
      _swrCacheClearAll();
      closeQuickLook();
      if (openDialogId) closeDialog(openDialogId);  // nothing stays over the sign-in page
      resetThumbs();  // previews belong to this sign-in
      authMode = '';
      if (autoRefreshTimer) clearInterval(autoRefreshTimer);
      document.getElementById('dashboard').hidden = true;
      // Revoke Google session
      if (typeof google !== 'undefined' && google.accounts) {
        google.accounts.id.disableAutoSelect();
      }
      initGoogleSignIn();
    }

    // ── Stale-while-revalidate cache (#469 Phase 5) ──────────────────────
    // Cache /status, /api/documents, /api/prompt-log responses in
    // sessionStorage (10 min TTL, per-patient keys). On refresh() start we
    // hydrate from cache so the UI stays populated during fetch — instead of
    // tearing down to skeletons every tick. On a 503 the cached
    // data keeps rendering while the countdown banner handles recovery.

    var _SWR_MAX_AGE_MS = 10 * 60 * 1000; // 10 minutes — "stale" ceiling
    var _SWR_PREFIX = 'dashCache:';

    function _swrKey(endpoint) {
      return _SWR_PREFIX + (currentPatientId || 'default') + ':' + endpoint;
    }

    function _swrGet(endpoint) {
      try {
        var raw = sessionStorage.getItem(_swrKey(endpoint));
        if (!raw) return null;
        var entry = JSON.parse(raw);
        if (!entry || !entry.cached_at) return null;
        var ageMs = Date.now() - entry.cached_at;
        if (ageMs > _SWR_MAX_AGE_MS) {
          sessionStorage.removeItem(_swrKey(endpoint));
          return null;
        }
        return { data: entry.data, ageMs: ageMs };
      } catch (e) { return null; }
    }

    function _swrSet(endpoint, data) {
      try {
        sessionStorage.setItem(_swrKey(endpoint), JSON.stringify({
          data: data,
          cached_at: Date.now()
        }));
      } catch (e) { /* quota / JSON errors — non-fatal */ }
    }

    function _swrCacheClearAll() {
      try {
        for (var i = sessionStorage.length - 1; i >= 0; i--) {
          var k = sessionStorage.key(i);
          if (k && k.indexOf(_SWR_PREFIX) === 0) sessionStorage.removeItem(k);
        }
      } catch (e) { /* ignore */ }
    }

    // Budget pill (#442) — fetches /api/patient-budget and reflects the
    // patient's rolling 30-day AI spend. Hidden for admin/paid_* tiers
    // (server returns show_pill=false). Piggybacks on refresh() cycle.
    async function updateBudgetPill() {
      var pill = document.getElementById('budget-pill');
      if (!pill) return;
      try {
        var query = currentPatientId ? ('?patient_id=' + encodeURIComponent(currentPatientId)) : '';
        var resp = await apiFetch('/api/patient-budget' + query);
        if (!resp || !resp.show_pill) {
          pill.hidden = true;
          return;
        }
        pill.hidden = false;
        pill.classList.remove('state-warn', 'state-over');
        var used = Number(resp.used_eur || 0);
        var cap = Number(resp.cap_eur || 0);
        var ratio = cap > 0 ? (used / cap) : 0;
        if (ratio >= 1) pill.classList.add('state-over');
        else if (ratio >= 0.8) pill.classList.add('state-warn');
        // #1645 U-005: one euro sign, the amount in the page's number format
        setI18n(document.getElementById('bp-text'),
          'Rozpočet AI tento mesiac: ' + used.toFixed(2).replace('.', ',') + ' € z ' + cap.toFixed(0) + ' €',
          'AI budget this month: €' + used.toFixed(2) + ' of €' + cap.toFixed(0));
        pill.removeAttribute('title');
      } catch (e) {
        // Silent — pill stays at last known state; the 503 banner handles UX
      }
    }

    function _hydrateFromSwrCache() {
      // Try to populate the critical sections from cache. Returns true if
      // at least one section was hydrated — caller skips skeletons in that case.
      if (DEMO) return false;
      var hydrated = false;
      var s = _swrGet('status');
      if (s) { try { renderStatus(s.data); hydrated = true; } catch (e) { console.warn('SWR status render failed:', e); } }
      var d = _swrGet('documents');
      if (d) { try { renderDocs(d.data); hydrated = true; } catch (e) { console.warn('SWR documents render failed:', e); } }
      var a = _swrGet('activity');
      if (a) { try { renderActivity(a.data); hydrated = true; } catch (e) { console.warn('SWR activity render failed:', e); } }
      return hydrated;
    }

    function showError(msg) {
      const banner = document.getElementById('error-banner');
      document.getElementById('error-text').textContent = msg;
      banner.hidden = false;
    }

    function hideError() {
      document.getElementById('error-banner').hidden = true;
      _clearBreakerCountdown();
    }

    // ── 503 + Retry-After countdown banner (#469) ───────────────────────
    // The "breaker" names are historical: the DB circuit breaker is gone
    // (#617, #751), but real 503s with Retry-After still happen (e.g. rate
    // limiting, #591), so the banner and trackBreaker() stay.

    var _breakerCountdownTimer = null;
    var _breakerSecondsRemaining = 0;

    function _clearBreakerCountdown() {
      if (_breakerCountdownTimer) {
        clearInterval(_breakerCountdownTimer);
        _breakerCountdownTimer = null;
      }
      _breakerSecondsRemaining = 0;
    }

    function _parseRetryAfter(headerValue) {
      if (!headerValue) return null;
      var n = parseInt(headerValue, 10);
      if (!isNaN(n) && n >= 0) return n * 1000;
      var d = Date.parse(headerValue);
      if (!isNaN(d)) return Math.max(0, d - Date.now());
      return null;
    }

    function _jitterMs(attempt, baseMs, maxMs) {
      var exp = Math.min(maxMs, baseMs * Math.pow(2, attempt - 1));
      var jitter = exp * 0.25 * (Math.random() * 2 - 1); // ±25%
      return Math.max(0, Math.floor(exp + jitter));
    }

    function showBreakerBanner(retryAfterMs) {
      _clearBreakerCountdown();
      _breakerSecondsRemaining = Math.max(1, Math.ceil(retryAfterMs / 1000));
      var banner = document.getElementById('error-banner');
      var text = document.getElementById('error-text');
      banner.hidden = false;

      function render() {
        var s = _breakerSecondsRemaining;
        text.textContent = dashLang === 'sk'
          ? 'Časť údajov sa nepodarilo načítať. Skúsime to znova o ' + s + ' s.'
          : 'Some data could not be loaded. We will try again in ' + s + ' s.';
      }
      render();

      _breakerCountdownTimer = setInterval(function() {
        _breakerSecondsRemaining -= 1;
        if (_breakerSecondsRemaining <= 0) {
          _clearBreakerCountdown();
          refresh();
        } else {
          render();
        }
      }, 1000);
    }

    // ── API ──────────────────────────────────────────────────────────────

    /**
     * Fetch with 503 + Retry-After awareness.
     *
     * - 401 → logout, throw 'Unauthorized'.
     * - 503 → throw immediately with {status: 503, retryAfterMs} so the caller
     *         can surface the friendly countdown banner; the banner IS the retry.
     * - 500/502/504 → retry with exponential jitter (base 500ms, cap 5s,
     *         ±25% jitter), max 3 attempts, then throw HTTP <status>.
     * - AbortError (per-request timeout 25s) → same retry path as 5xx.
     * - 4xx (except 401) and 2xx (not ok) → throw HTTP <status>.
     *
     * See #412 (server-side 503 contract) and #469 (client rollout).
     */
    async function apiFetch(url, opts) {
      opts = opts || {};
      if (DEMO) {
        await ensureDemoData();
        var demoAnswer = demoRoute(url);
        if (demoAnswer == null) throw new Error('demo: no data for ' + url);
        return JSON.parse(JSON.stringify(demoAnswer));
      }
      var retryBudget = opts.retryBudget !== undefined ? opts.retryBudget : 3;
      var perRequestTimeoutMs = opts.perRequestTimeoutMs || 25000;

      if (currentPatientId) {
        var sep = url.includes('?') ? '&' : '?';
        url = url + sep + 'patient_id=' + encodeURIComponent(currentPatientId);
      }

      var attempt = 0;
      while (true) {
        var ac = (typeof AbortController !== 'undefined') ? new AbortController() : null;
        var tid = ac ? setTimeout(function(){ ac.abort(); }, perRequestTimeoutMs) : null;
        try {
          var resp = await fetch(url, {
            credentials: 'same-origin',
            signal: ac ? ac.signal : undefined
          });
          if (tid) clearTimeout(tid);

          if (resp.status === 401) {
            logout();
            throw new Error('Unauthorized');
          }

          // 503 — surface to caller immediately. The caller renders a
          // countdown banner that auto-retries at Retry-After. No inner retry:
          // retrying inside the cooldown is guaranteed to fail.
          if (resp.status === 503) {
            var retryAfterMs = _parseRetryAfter(resp.headers.get('Retry-After'));
            var err503 = new Error('HTTP 503');
            err503.status = 503;
            err503.retryAfterMs = retryAfterMs != null ? retryAfterMs : 30000;
            throw err503;
          }

          // 500/502/504 — transient. Retry up to budget with jitter.
          if (resp.status === 500 || resp.status === 502 || resp.status === 504) {
            if (attempt < retryBudget) {
              attempt += 1;
              await new Promise(function(r){ setTimeout(r, _jitterMs(attempt, 500, 5000)); });
              continue;
            }
            var err5xx = new Error('HTTP ' + resp.status);
            err5xx.status = resp.status;
            throw err5xx;
          }

          if (!resp.ok) {
            var errNok = new Error('HTTP ' + resp.status);
            errNok.status = resp.status;
            throw errNok;
          }
          return resp.json();
        } catch (e) {
          if (tid) clearTimeout(tid);
          // Per-request timeout → treat as transient, retry within budget.
          if (e && e.name === 'AbortError') {
            if (attempt < retryBudget) {
              attempt += 1;
              await new Promise(function(r){ setTimeout(r, _jitterMs(attempt, 500, 5000)); });
              continue;
            }
            throw new Error('request timed out');
          }
          throw e;
        }
      }
    }

    // ── Chat over this patient's records (#1023) ────────────────────────
    // POST /api/chat streams NDJSON lines {type, data} from the chat core:
    // status (queued | routing | tool:<name> | writing), delta (text),
    // citation (document_id, page, label, date, unverified), done, error.
    // The local model only; caregiver only (hidden in an admin's read-only
    // view, the server refuses it too). History (#1022): the server keeps each
    // conversation encrypted; the page sends conversation_id + the new question
    // and the server reads the earlier turns itself. While the server keeps no
    // history (done says conversation_id: null) the page sends the last few
    // turns, as before. The conversation list (newest first), delete (armed
    // second click) and the trash (Restore, days until the purge) use
    // /api/chat/conversations, /api/chat/conversation, …/delete, …/restore.
    // In the demo nothing is sent (#1024): sendChat answers from the scripted
    // set of /api/demo-data (demoSendChat, streamed in the page), and
    // deleteChatConversation / restoreChatConversation are in
    // DEMO_BLOCKED_ACTIONS.

    var chatEnabled = false;
    var withingsPatientIds = new Set();  // #1306: own patients the server lists
    var chatFor = null;          // patient whose suggestions are shown
    var chatTurns = [];          // [{role, content}] of this page view
    var chatAbort = null;        // AbortController of the running answer
    var chatSuggestionsData = [];
    var chatConversationId = null;  // the open stored conversation, or null = new
    var chatConvs = [];          // live conversations (newest first)
    var chatTrash = [];          // trashed conversations
    var chatHistoryOn = false;   // the server keeps history (a key is configured)
    var chatDeleteArmed = null;  // conversation id armed for delete
    var chatDeleteTimer = null;
    var chatDeleteBtn = null;    // the armed button itself
    var CHAT_CONVS_SHOWN = 3;
    var CHAT_MAX_TURNS = 12;     // = chat.core.MAX_MESSAGES
    var CHAT_MAX_CHARS = 2000;   // the composer's maxlength (≤ 4000 bytes in UTF-8 for SK text)
    var CHAT_STATUS_TEXT = {
      queued: ['Čakám na model…', 'Waiting for the model…'],
      routing: ['Premýšľam, kde hľadať…', 'Working out where to look…'],
      writing: ['Píšem odpoveď…', 'Writing the answer…']
    };
    var CHAT_TOOL_TEXT = {
      patient_overview: ['prehľad pacienta', 'the patient overview'],
      fact_catalog: ['zoznam meraných hodnôt', 'the list of measured values'],
      fact_series: ['výsledky vyšetrení', 'the test results'],
      timeline: ['časovú os', 'the timeline'],
      search_documents: ['zoznam dokumentov', 'the document list'],
      document_detail: ['detail dokumentu', 'a document'],
      encounter_detail: ['detail návštevy', 'a visit'],
      people_and_places: ['lekárov a zariadenia', 'doctors and institutions']
    };
    var CHAT_ERROR_TEXT = {
      model_busy: ['Model je práve zaneprázdnený. Skúste to prosím o chvíľu.', 'The model is busy right now. Please try again in a moment.'],
      model_unavailable: ['Model je momentálne nedostupný. Skúste to prosím neskôr.', 'The model is unavailable right now. Please try again later.'],
      busy: ['Ešte odpovedám na vašu predchádzajúcu otázku.', 'I am still answering your previous question.'],
      rate_limited: ['Príliš veľa otázok za krátky čas. Skúste to prosím o chvíľu.', 'Too many questions in a short time. Please try again in a moment.'],
      daily_limit: ['Dnešný limit otázok pre tohto pacienta je vyčerpaný.', "Today's question limit for this patient has been reached."],
      refused: ['Chat pre tohto pacienta nie je dostupný.', 'The chat is not available for this patient.'],
      invalid_request: ['Otázku sa nepodarilo spracovať. Skráťte ju alebo začnite nový rozhovor.', 'The question could not be processed. Shorten it or start a new conversation.'],
      conversation_gone: ['Tento rozhovor už nie je dostupný (možno je v koši). Otázka pôjde do nového rozhovoru.', 'This conversation is no longer available (it may be in the trash). Your question goes to a new conversation.'],
      network: ['Spojenie sa prerušilo. Skúste to znova.', 'The connection was interrupted. Please try again.'],
      internal_error: ['Nastala chyba. Skúste to prosím znova.', 'Something went wrong. Please try again.']
    };

    function chatCurrentPatient() {
      return patientsCache.find(function (p) { return p.patient_id === currentPatientId; }) || null;
    }

    function updateChatVisibility() {
      var card = document.getElementById('chat-card');
      if (!card) return;
      // the demo (#1024) always shows the chat on its invented patient
      var show = (chatEnabled || DEMO) && !isAdminMode && !!currentPatientId;
      card.hidden = !show;
      if (!show) { resetChat(); return; }
      var p = chatCurrentPatient();
      var nameEl = document.getElementById('chat-patient-name');
      if (nameEl) {
        var nameSk = p ? String(p.display_name || '') : '';
        setI18n(nameEl, nameSk, p ? String(p.display_name_en || nameSk) : '');
      }
    }

    function clearChatLog() {
      var log = document.getElementById('chat-log');
      var empty = document.getElementById('chat-empty');
      if (log) {
        Array.prototype.slice.call(log.children).forEach(function (el) { if (el !== empty) log.removeChild(el); });
      }
      if (empty) empty.hidden = false;
    }

    function resetChat() {
      chatRetryQuestion = null;  // a patient switch never resends the old question
      if (chatAbort) { try { chatAbort.abort(); } catch (e) { /* already done */ } }
      chatAbort = null;
      stopChatProgress();
      chatTurns = [];
      chatFor = null;
      chatSuggestionsData = [];
      chatConversationId = null;
      chatConvs = [];
      chatTrash = [];
      chatHistoryOn = false;
      disarmChatDelete();
      clearChatLog();
      var sugg = document.getElementById('chat-suggestions');
      if (sugg) clearEl(sugg);
      renderChatConversations();
      setChatState(null);
      setChatRunning(false);
    }

    async function loadChat() {
      var card = document.getElementById('chat-card');
      if (!card || card.hidden || chatFor === currentPatientId) return;
      chatFor = currentPatientId;
      var data = null;
      try {
        data = await apiFetch('/api/chat/suggestions');
      } catch (e) {
        data = null;  // the chat works without suggestions
      }
      if (chatFor !== currentPatientId) return;  // the patient changed meanwhile
      chatSuggestionsData = (data && Array.isArray(data.suggestions)) ? data.suggestions : [];
      renderChatSuggestions();
      await loadChatConversations();
      if (DEMO) await openDemoConversation();
    }

    // ── saved conversations (#1022) ──

    async function loadChatConversations() {
      var forPatient = currentPatientId;
      var live = null;
      var trash = null;
      // one request at a time (the server holds one DB connection)
      try { live = await apiFetch('/api/chat/conversations?trash=0'); } catch (e) { live = null; }
      try { trash = await apiFetch('/api/chat/conversations?trash=1'); } catch (e) { trash = null; }
      if (forPatient !== currentPatientId) return;
      chatHistoryOn = !!(live && live.history_available);
      chatConvs = (live && Array.isArray(live.conversations)) ? live.conversations : [];
      chatTrash = (trash && Array.isArray(trash.conversations)) ? trash.conversations : [];
      renderChatConversations();
    }

    function skDays(n) {
      return n === 1 ? '1 deň' : (n >= 2 && n <= 4) ? n + ' dni' : n + ' dní';
    }

    function chatConvTitle(c) {
      if (c && c.unreadable) return ['Tento rozhovor sa už nedá otvoriť', 'This conversation can no longer be opened'];
      // the stored title is the start of the first question, in its own language
      // (the demo twin carries an English *_en twin, read through loc)
      var sk = String((c && c.title) || '').replace(/\s+/g, ' ').trim();
      var en = String((c && (c.title_en || c.title)) || '').replace(/\s+/g, ' ').trim();
      return sk ? [sk, en] : ['Rozhovor bez názvu', 'Untitled conversation'];
    }

    function chatConvItem(c, inTrash) {
      var id = String(c.conversation_id || '');
      var li = document.createElement('li');
      li.className = 'chat-conv' + (!inTrash && id === chatConversationId ? ' is-current' : '');
      var title = chatConvTitle(c);
      var when = c.last_at ? dayBoth(c.last_at) : ['', ''];
      var main;
      if (inTrash) {
        main = document.createElement('div');
        main.className = 'chat-conv-main';
      } else {
        main = document.createElement('button');
        main.type = 'button';
        main.className = 'chat-conv-main chat-conv-open';
        main.setAttribute('data-action', 'openChatConversation|' + id + '|@this');
        if (id === chatConversationId) main.setAttribute('aria-current', 'true');
      }
      var tEl = document.createElement('span');
      tEl.className = 'chat-conv-title';
      main.appendChild(setI18n(tEl, title[0], title[1]));
      var meta = document.createElement('span');
      meta.className = 'chat-conv-meta';
      // #1645 U-058: the date only (no message counter, no wrong plural)
      var sk = when[0];
      var en = when[1];
      if (inTrash && c.purge_in_days != null) {
        var left = Math.max(0, Number(c.purge_in_days) || 0);
        sk += (sk ? ', ' : '') + 'vymaže sa o ' + skDays(left);
        en += (en ? ', ' : '') + 'deleted in ' + left + (left === 1 ? ' day' : ' days');
      }
      main.appendChild(setI18n(meta, sk, en));
      li.appendChild(main);
      var act = document.createElement('button');
      act.type = 'button';
      act.className = 'btn';
      if (inTrash) {
        act.setAttribute('data-action', 'restoreChatConversation|' + id + '|@this');
        setI18n(act, 'Obnoviť', 'Restore');
        li.appendChild(act);
      } else {
        act.setAttribute('data-action', 'deleteChatConversation|' + id + '|@this');
        act.setAttribute('data-armable', '');
        setI18n(act, 'Zmazať', 'Delete');
        li.appendChild(rowMenu([act]));
      }
      return li;
    }

    function renderChatConversations() {
      var box = document.getElementById('chat-convs');
      var list = document.getElementById('chat-conv-list');
      var empty = document.getElementById('chat-conv-empty');
      var trashBox = document.getElementById('chat-trash');
      var trashList = document.getElementById('chat-trash-list');
      var trashSum = document.getElementById('chat-trash-summary');
      if (!box || !list) return;
      // nothing saved and nothing asked yet: no list and no "new conversation"
      box.hidden = !(chatConvs.length || chatTrash.length || (chatHistoryOn && chatTurns.length));
      disarmChatDelete();
      clearEl(list);
      // #1645 U-120: the newest few; the others behind "More (n)"
      var shown = chatConvs.filter(function (c) { return c && c.conversation_id; });
      shown.slice(0, CHAT_CONVS_SHOWN).forEach(function (c) { list.appendChild(chatConvItem(c, false)); });
      var older = shown.slice(CHAT_CONVS_SHOWN);
      var olderBox = document.getElementById('chat-older');
      var olderList = document.getElementById('chat-older-list');
      if (olderBox && olderList) {
        clearEl(olderList);
        older.forEach(function (c) { olderList.appendChild(chatConvItem(c, false)); });
        olderBox.hidden = older.length === 0;
        if (older.some(function (c) { return String(c.conversation_id) === chatConversationId; })) olderBox.open = true;
        setI18n(document.getElementById('chat-older-summary'), 'Viac (' + older.length + ')', 'More (' + older.length + ')');
      }
      if (empty) empty.hidden = chatConvs.length > 0;
      if (trashBox && trashList) {
        clearEl(trashList);
        chatTrash.forEach(function (c) { if (c && c.conversation_id) trashList.appendChild(chatConvItem(c, true)); });
        trashBox.hidden = chatTrash.length === 0;
        if (trashSum) setI18n(trashSum, 'Kôš (' + chatTrash.length + ')', 'Trash (' + chatTrash.length + ')');
      }
    }

    function disarmChatDelete() {
      chatDeleteArmed = null;
      if (chatDeleteBtn) { disarmButton(chatDeleteBtn, 'Zmazať', 'Delete'); chatDeleteBtn = null; }
      if (chatDeleteTimer) { clearTimeout(chatDeleteTimer); chatDeleteTimer = null; }
    }

    function newChatConversation() {
      if (chatAbort) return;  // finish or stop the running answer first
      chatConversationId = null;
      chatTurns = [];
      clearChatLog();
      setChatState(null);
      renderChatSuggestions();
      renderChatConversations();
      var input = document.getElementById('chat-input');
      if (input) input.focus();
    }

    async function openChatConversation(id, el) {
      if (chatAbort || !id) return;
      var forPatient = currentPatientId;
      var data = null;
      try {
        data = await apiFetch('/api/chat/conversation?conversation_id=' + encodeURIComponent(String(id)));
      } catch (e) {
        data = null;
      }
      if (forPatient !== currentPatientId) return;
      if (!data || !Array.isArray(data.turns)) {
        setChatState('error', 'Rozhovor sa nepodarilo otvoriť.', 'The conversation could not be opened.');
        await loadChatConversations();
        return;
      }
      chatConversationId = String(id);
      chatTurns = [];
      clearChatLog();
      setChatState(null);
      var sugg = document.getElementById('chat-suggestions');
      if (sugg) clearEl(sugg);
      data.turns.forEach(function (t) {
        if (!t || (t.role !== 'user' && t.role !== 'assistant')) return;
        var bubble = chatBubble(t.role);
        if (typeof t.text !== 'string') {
          bubble.msg.classList.add('is-unreadable');
          setI18n(bubble.body, 'Túto správu sa nepodarilo prečítať.', 'This message could not be read.');
          return;
        }
        var text = String(loc(t, 'text'));
        if (t.role === 'assistant') renderChatAnswer(bubble.body, text, chatKnownIds(t.citations));
        else bubble.body.textContent = text;
        chatTurns.push({ role: t.role, content: text.slice(0, 3500) });
        if (t.role === 'assistant') {
          var cites = (Array.isArray(t.citations) ? t.citations : []).map(function (c) {
            var doc = c ? findDoc(c.document_id) : null;
            // #1052: the server resolves stored ids through source_refs (label
            // without the patient's name, date, links); the loaded row is the
            // fallback. Never the filename (it often carries the patient's name).
            var cat = doc ? CATEGORY_TEXT[doc.category] : null;
            return {
              document_id: c && c.document_id, page: c && c.page, fact_id: c && c.fact_id,
              doc_label: (c && c.doc_label) || (cat ? cat[0] : ''),
              doc_label_en: (c && c.doc_label_en) || (cat ? cat[1] : ''),
              doc_date: (c && c.doc_date) || (doc ? doc.date : null),
              dashboard_url: c && c.dashboard_url, drive_url: c && c.drive_url
            };
          });
          chatAppendSources(bubble, cites);
          chatAppendTrace(bubble, t.trace_id);
        }
      });
      renderChatConversations();
      var log = document.getElementById('chat-log');
      if (log) log.scrollTop = log.scrollHeight;
      var input = document.getElementById('chat-input');
      if (input && el) input.focus();
    }

    async function chatConversationWrite(action, id) {
      var resp = await fetch('/api/chat/conversation/' + action, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ patient_id: currentPatientId, conversation_id: String(id) })
      });
      if (resp.status === 401) { logout(); return false; }
      return resp.ok;
    }

    async function deleteChatConversation(id, btn) {
      if (!currentPatientId || isAdminMode || !id) return;
      id = String(id);
      if (chatDeleteArmed !== id) {
        disarmChatDelete();
        chatDeleteArmed = id;
        chatDeleteBtn = btn || null;
        armButton(btn);
        chatDeleteTimer = setTimeout(disarmChatDelete, 6000);
        return;
      }
      disarmChatDelete();
      if (btn) btn.disabled = true;
      var ok = false;
      try { ok = await chatConversationWrite('delete', id); } catch (e) { ok = false; }
      if (ok) {
        if (chatConversationId === id) newChatConversation();
        setChatState('info', 'Rozhovor je v koši. Dá sa obnoviť ešte 30 dní.',
          'The conversation is in the trash. It can be restored for 30 days.');
      } else {
        setChatState('error', 'Rozhovor sa teraz nepodarilo zmazať. Skúste to neskôr.',
          'The conversation could not be deleted right now. Try again later.');
      }
      await loadChatConversations();
    }

    async function restoreChatConversation(id, btn) {
      if (!currentPatientId || isAdminMode || !id) return;
      if (btn) btn.disabled = true;
      var ok = false;
      try { ok = await chatConversationWrite('restore', String(id)); } catch (e) { ok = false; }
      if (ok) setChatState('info', 'Rozhovor je obnovený.', 'The conversation is restored.');
      else setChatState('error', 'Rozhovor sa teraz nepodarilo obnoviť. Skúste to neskôr.',
        'The conversation could not be restored right now. Try again later.');
      await loadChatConversations();
    }

    function renderChatSuggestions() {
      var host = document.getElementById('chat-suggestions');
      if (!host) return;
      clearEl(host);
      host.setAttribute('data-sk-label', 'Návrhy otázok');
      host.setAttribute('data-en-label', 'Suggested questions');
      host.setAttribute('aria-label', dashLang === 'sk' ? 'Návrhy otázok' : 'Suggested questions');
      if (chatTurns.length) return;  // only before the first question
      chatSuggestionsData.forEach(function (q, i) {
        if (!q || typeof q.sk !== 'string' || typeof q.en !== 'string') return;
        var b = document.createElement('button');
        b.type = 'button';
        b.className = 'chip chat-chip';
        b.setAttribute('data-action', 'askChatSuggestion|' + i + '|@this');
        setI18n(b, q.sk, q.en);
        host.appendChild(b);
      });
    }

    function askChatSuggestion(i, el) {
      var q = chatSuggestionsData[Number(i)];
      var input = document.getElementById('chat-input');
      if (!q || !input) return;
      input.value = dashLang === 'sk' ? q.sk : q.en;
      window._dispatch('sendChat', el);  // the demo answers from its scripted set
    }

    function setChatState(kind, sk, en) {
      var el = document.getElementById('chat-state');
      if (!el) return;
      if (!kind) { el.hidden = true; el.textContent = ''; el.className = 'chat-state'; return; }
      el.className = 'chat-state is-' + kind;
      clearEl(el);
      var mark = document.createElement('span');
      mark.className = 'state-mark ' + (kind === 'error' ? 'attention' : 'progress');
      mark.setAttribute('aria-hidden', 'true');
      el.appendChild(mark);
      el.appendChild(setI18n(document.createElement('span'), sk, en));
      el.hidden = false;
    }

    function chatStatusText(status) {
      if (CHAT_STATUS_TEXT[status]) return CHAT_STATUS_TEXT[status];
      if (String(status).indexOf('tool:') === 0) {
        var t = CHAT_TOOL_TEXT[String(status).slice(5)] || ['dokumenty', 'the records'];
        return ['Čítam ' + t[0] + '…', 'Reading ' + t[1] + '…'];
      }
      return CHAT_STATUS_TEXT.routing;
    }

    function setChatRunning(on) {
      var send = document.getElementById('chat-send-btn');
      var stop = document.getElementById('chat-stop-btn');
      var input = document.getElementById('chat-input');
      if (send) send.hidden = on;
      if (stop) stop.hidden = !on;
      if (input) input.setAttribute('aria-busy', on ? 'true' : 'false');
      if (!on && stop && document.activeElement === stop && input) input.focus();
    }

    // ── #1026: "still working" under the pending answer ──
    // The server sends a heartbeat every few silent seconds (elapsed seconds,
    // phase, queue position) and an ETA (eta_s = the median duration of recent
    // turns of the expected route) on the first status and again once the
    // route is known. Shown here: the phase in plain words, the elapsed
    // seconds and "about N s left", counting down; past the ETA "taking longer
    // than usual"; 15 s without any line "no response yet, still trying";
    // after 120 s of silence a Retry button. Stop always works.
    var CHAT_SILENT_MS = 15000;
    var CHAT_RETRY_MS = 120000;
    var chatProgress = null;       // the running turn's progress state
    var chatRetryQuestion = null;  // set by retryChat: resend after the abort

    function chatTickMs() {
      return demoReducedMotion() ? 5000 : 1000;  // fewer updates with reduced motion
    }

    function startChatProgress(answer, question) {
      stopChatProgress();
      var box = document.createElement('div');
      box.className = 'chat-progress';
      var mark = document.createElement('span');
      mark.className = 'state-mark progress chat-progress-mark';
      mark.setAttribute('aria-hidden', 'true');
      var phase = document.createElement('span');
      phase.className = 'chat-progress-phase';
      // the ticking numbers are visual only: the log would announce every tick
      var time = document.createElement('span');
      time.className = 'chat-progress-time';
      time.setAttribute('aria-hidden', 'true');
      var retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'btn';
      retry.hidden = true;
      retry.setAttribute('data-action', 'retryChat');
      setI18n(retry, 'Skúsiť znova', 'Retry');
      box.appendChild(mark);
      box.appendChild(phase);
      box.appendChild(time);
      box.appendChild(retry);
      answer.msg.appendChild(box);
      var now = Date.now();
      chatProgress = {
        box: box, phaseEl: phase, timeEl: time, retryEl: retry, question: question,
        start: now, last: now, phase: 'queued', position: 0, eta: null, timer: null,
        phaseKey: ''
      };
      renderChatProgress();
      chatProgress.timer = setInterval(renderChatProgress, chatTickMs());
    }

    function stopChatProgress() {
      if (!chatProgress) return;
      if (chatProgress.timer) clearInterval(chatProgress.timer);
      if (chatProgress.box && chatProgress.box.parentNode) chatProgress.box.parentNode.removeChild(chatProgress.box);
      chatProgress = null;
    }

    /** A line of the stream arrived: phase, position and ETA from its data. */
    function noteChatProgress(type, d) {
      if (!chatProgress) return;
      chatProgress.last = Date.now();
      if (type === 'status' && d.status) { chatProgress.phase = String(d.status); chatProgress.position = 0; }
      if (type === 'heartbeat') {
        if (d.phase) chatProgress.phase = String(d.phase);
        chatProgress.position = Number(d.position) > 0 ? Number(d.position) : 0;
      }
      if ((type === 'status' || type === 'heartbeat') && Number(d.eta_s) > 0) chatProgress.eta = Number(d.eta_s);
      renderChatProgress();
    }

    /** [sk, en] of the phase line. */
    function chatProgressPhaseText(p, silentMs) {
      if (silentMs >= CHAT_SILENT_MS) return ['Spojenie mlčí, skúšam ďalej…', 'No response yet, still trying…'];
      if (p.phase === 'queued' && p.position > 0) {
        return ['Čakám na model (v poradí ' + p.position + '.)…', 'Waiting for the model (number ' + p.position + ' in line)…'];
      }
      return chatStatusText(p.phase);
    }

    function renderChatProgress() {
      var p = chatProgress;
      if (!p) return;
      var now = Date.now();
      var elapsed = Math.max(0, Math.floor((now - p.start) / 1000));
      var silent = now - p.last;
      var ph = chatProgressPhaseText(p, silent);
      var over = p.eta !== null && elapsed >= p.eta;
      if (over && silent < CHAT_SILENT_MS) ph = ['Trvá to dlhšie ako zvyčajne…', 'Taking longer than usual…'];
      var key = ph[0];
      if (key !== p.phaseKey) { p.phaseKey = key; setI18n(p.phaseEl, ph[0], ph[1]); }
      var sk = elapsed + ' s';
      var en = elapsed + ' s';
      if (p.eta !== null && !over) {
        var left = p.eta - elapsed;
        sk += ', asi ešte ' + left + ' s';
        en += ', about ' + left + ' s left';
      }
      setI18n(p.timeEl, sk, en);
      p.retryEl.hidden = silent < CHAT_RETRY_MS;
    }

    /** Retry after a long silence: stop this request and ask the same question again. */
    function retryChat() {
      if (!chatProgress || !chatAbort) return;
      chatRetryQuestion = chatProgress.question;
      stopChat();
    }

    function chatBubble(role) {
      var log = document.getElementById('chat-log');
      var empty = document.getElementById('chat-empty');
      if (empty) empty.hidden = true;
      var msg = document.createElement('div');
      msg.className = 'chat-msg chat-' + role;
      var who = document.createElement('span');
      who.className = 'sr-only';
      setI18n(who, role === 'user' ? 'Vy:' : 'Odpoveď:', role === 'user' ? 'You:' : 'Answer:');
      msg.appendChild(who);
      var body = document.createElement('div');
      body.className = 'chat-body';
      msg.appendChild(body);
      log.appendChild(msg);
      log.scrollTop = log.scrollHeight;
      return { msg: msg, body: body };
    }

    function chatError(bubble, code) {
      var t = CHAT_ERROR_TEXT[code] || CHAT_ERROR_TEXT.internal_error;
      bubble.msg.classList.add('is-error');
      clearEl(bubble.body);
      var mark = document.createElement('span');
      mark.className = 'state-mark attention';
      mark.setAttribute('aria-hidden', 'true');
      bubble.body.appendChild(mark);
      bubble.body.appendChild(setI18n(document.createElement('span'), t[0], t[1]));
      setChatState(null);
    }

    function chatCitationChip(c) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'chip chat-cite' + (c.unverified ? ' is-unverified' : '');
      b.setAttribute('data-action', 'openChatCitation|' + Number(c.document_id) + '|@this|' + (Number(c.page) > 0 ? Number(c.page) : 0));
      // #1020: the core names the cited document by its category (or a short
      // title without the patient's name) in doc_label / doc_label_en; never
      // the raw filename. The demo's scripted citations (#1024) carry label /
      // label_en (an English twin of the label).
      var label = String(c.doc_label || c.label || '').slice(0, 60);
      var labelEn = String(c.doc_label_en || c.label_en || c.doc_label || c.label || '').slice(0, 60);
      var when = c.doc_date || c.date;
      if (!when) { var listed = findDoc(c.document_id); when = listed ? listed.date : null; }
      var date = when ? dayBoth(when) : null;
      var parts = [label || 'Dokument'];
      var partsEn = [labelEn || 'Document'];
      if (date) { parts.push(date[0]); partsEn.push(date[1]); }
      var sk = parts.join(', ') + (c.page ? ', s. ' + Number(c.page) : '');
      var en = partsEn.join(', ') + (c.page ? ', p. ' + Number(c.page) : '');
      if (c.unverified) {
        var mark = document.createElement('span');
        mark.className = 'state-mark progress';
        mark.setAttribute('aria-hidden', 'true');
        b.appendChild(mark);
        sk += ' (neoverené)';
        en += ' (unverified)';
      }
      b.appendChild(setI18n(document.createElement('span'), sk, en));
      return b;
    }

    /** #1020: simple markdown in an assistant answer. Pipe tables become a real
     *  table (scrollable at phone width) and bullet / numbered lines a list;
     *  everything else stays plain text with its line breaks. Built only with
     *  createElement + textContent only: the model's text is never parsed as markup. */
    var CHAT_TABLE_ROW = /^\s*\|.*\|\s*$/;
    var CHAT_TABLE_SEP = /^\s*\|?(\s*:?-{2,}:?\s*\|)+\s*(:?-{2,}:?\s*)?\|?\s*$/;
    var CHAT_LIST_ITEM = /^\s*(?:[-*•]|\d{1,3}[.)])\s+/;

    function chatPlain(s) {
      // emphasis markers would show as raw characters: drop them, keep the words
      return String(s).replace(/\*\*([^*]+)\*\*/g, '$1').replace(/`([^`]+)`/g, '$1');
    }

    function chatTableCells(line) {
      var s = String(line).trim();
      if (s.charAt(0) === '|') s = s.slice(1);
      if (s.charAt(s.length - 1) === '|') s = s.slice(0, -1);
      return s.split('|').map(function (c) { return chatPlain(c.trim()); });
    }

    function chatTable(head, rows, known) {
      var wrap = document.createElement('div');
      wrap.className = 'chat-table-wrap';
      wrap.setAttribute('tabindex', '0');  // keyboard scroll when wider than the phone
      wrap.setAttribute('role', 'region');
      wrap.setAttribute('aria-label', dashLang === 'sk' ? 'Tabuľka' : 'Table');
      var table = document.createElement('table');
      table.className = 'chat-table';
      var thead = document.createElement('thead');
      var tr = document.createElement('tr');
      head.forEach(function (cell) {
        var th = document.createElement('th');
        th.setAttribute('scope', 'col');
        th.textContent = cell;
        tr.appendChild(th);
      });
      thead.appendChild(tr);
      table.appendChild(thead);
      var tbody = document.createElement('tbody');
      rows.forEach(function (cells) {
        var row = document.createElement('tr');
        for (var k = 0; k < Math.max(head.length, cells.length); k++) {
          var td = document.createElement('td');
          chatTextWithRefs(td, cells[k] == null ? '' : cells[k], known);
          row.appendChild(td);
        }
        tbody.appendChild(row);
      });
      table.appendChild(tbody);
      wrap.appendChild(table);
      return wrap;
    }

    /** #1051: inline references "[doc 413 …]" / "[doc 9, 2027-…]" in an answer
     *  become buttons that open that document, but ONLY for ids this answer's
     *  citations or tool results named (``known``): an id the model invented
     *  stays plain text. Built with createElement + textContent only. */
    var CHAT_DOC_REF = /\[doc\s*#?\s*(\d{1,12})([^\]\n]{0,80})\]/gi;

    function chatTextWithRefs(parent, text, known) {
      var s = String(text);
      var hits = [];
      var m;
      CHAT_DOC_REF.lastIndex = 0;
      while (known && known.size && (m = CHAT_DOC_REF.exec(s)) !== null) {
        if (known.has(Number(m[1]))) hits.push({ index: m.index, text: m[0], id: Number(m[1]) });
      }
      if (!hits.length) { parent.textContent = s; return parent; }  // plain text, as before
      var last = 0;
      for (var h = 0; h < hits.length; h++) {
        m = hits[h];
        var id = m.id;
        if (m.index > last) parent.appendChild(document.createTextNode(s.slice(last, m.index)));
        var b = document.createElement('button');
        b.type = 'button';
        b.className = 'text-link chat-doc-ref';
        b.textContent = m.text;
        b.setAttribute('aria-label', (dashLang === 'sk' ? 'Otvoriť dokument ' : 'Open document ') + id);
        b.setAttribute('data-action', 'openChatCitation|' + id + '|@this|0');
        parent.appendChild(b);
        last = m.index + m.text.length;
      }
      if (last < s.length) parent.appendChild(document.createTextNode(s.slice(last)));
      return parent;
    }

    /** The document ids an answer may link inline: its citations plus the
     *  tool-result ids the core sent in ``done.doc_ids``. */
    function chatKnownIds(citations, extra) {
      var known = new Set();
      (citations || []).forEach(function (c) { if (c && Number(c.document_id) > 0) known.add(Number(c.document_id)); });
      (extra || []).forEach(function (id) { if (Number(id) > 0) known.add(Number(id)); });
      return known;
    }

    function renderChatAnswer(el, text, known) {
      clearEl(el);
      var lines = String(text || '').split('\n');
      var plain = [];
      var flush = function () {
        while (plain.length && !plain[0].trim()) plain.shift();
        while (plain.length && !plain[plain.length - 1].trim()) plain.pop();
        if (plain.length) {
          var p = document.createElement('div');
          p.className = 'chat-text';
          chatTextWithRefs(p, chatPlain(plain.join('\n')), known);
          el.appendChild(p);
        }
        plain = [];
      };
      var i = 0;
      while (i < lines.length) {
        var line = lines[i];
        if (CHAT_TABLE_ROW.test(line) && i + 1 < lines.length && CHAT_TABLE_SEP.test(lines[i + 1])) {
          flush();
          var head = chatTableCells(line);
          var rows = [];
          i += 2;
          while (i < lines.length && CHAT_TABLE_ROW.test(lines[i])) {
            rows.push(chatTableCells(lines[i]));
            i++;
          }
          el.appendChild(chatTable(head, rows, known));
          continue;
        }
        if (CHAT_LIST_ITEM.test(line)) {
          flush();
          var ordered = /^\s*\d/.test(line);
          var list = document.createElement(ordered ? 'ol' : 'ul');
          list.className = 'chat-list';
          while (i < lines.length && CHAT_LIST_ITEM.test(lines[i]) && /^\s*\d/.test(lines[i]) === ordered) {
            var li = document.createElement('li');
            chatTextWithRefs(li, chatPlain(lines[i].replace(CHAT_LIST_ITEM, '')), known);
            list.appendChild(li);
            i++;
          }
          el.appendChild(list);
          continue;
        }
        plain.push(line);
        i++;
      }
      flush();
      return el;
    }

    function openChatCitation(id, el, page) {
      // #1051: the quick look of a listed row; a row not loaded (inbox, not yet
      // indexed) goes the deep-link way (ACL'd detail, neutral 404)
      var docId = Number(id);
      var pg = Number(page) > 0 ? Number(page) : null;
      if (findDoc(docId)) { quickLook.page = pg; openQuickLook(docId, el); return; }
      openDocById(docId, pg, el);
    }

    function chatMessages() {
      // the last turns, oldest first, ending with the question just asked
      return chatTurns.slice(-CHAT_MAX_TURNS).map(function (t) { return { role: t.role, content: t.content }; });
    }

    // ── the scripted demo chat (#1024) ──
    // /demo answers from chat_script in the /api/demo-data payload: a suggested
    // question gets its pre-written answer and citations, any other text the
    // one fixed free-text answer. The answer is streamed here in small chunks
    // (20–40 ms apart) so it looks like the real thing; with
    // prefers-reduced-motion it appears at once. No request is ever made.
    var DEMO_CHUNK_MIN_MS = 20;
    var DEMO_CHUNK_MAX_MS = 40;

    function demoChatScript() {
      return (demoData && demoData.dashboard && demoData.dashboard.chat_script) || {};
    }

    function demoChatNorm(s) {
      return String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    }

    /** The scripted answer for a question: a suggestion's, else the free-text one. */
    function demoChatAnswer(text) {
      var script = demoChatScript();
      var answers = Array.isArray(script.answers) ? script.answers : [];
      var q = demoChatNorm(text);
      for (var i = 0; i < chatSuggestionsData.length; i++) {
        var s = chatSuggestionsData[i] || {};
        if (answers[i] && (demoChatNorm(s.sk) === q || demoChatNorm(s.en) === q)) return answers[i];
      }
      var free = script.free_text || {};
      return { status: [], text: String(free.text || ''), text_en: String(free.text_en || ''), citations: [], free: true };
    }

    // #1026: the free-text reply follows the language of the QUESTION, not the
    // UI (as the real chat does): Slovak or English; any other language → EN.
    var DEMO_SK_WORDS = ['je', 'sú', 'aký', 'aká', 'aké', 'akú', 'ako', 'kedy', 'čo', 'kde', 'prečo', 'mám', 'moja',
      'moje', 'môj', 'bol', 'bola', 'bolo', 'som', 'sa', 'na', 'v', 'vo', 'z', 'zo', 'pre', 'ktoré', 'ktorý', 'mi',
      'posledná', 'posledný', 'hodnota', 'správa', 'výsledky', 'lekár', 'prosím', 'ďakujem', 'nie', 'áno'];
    var DEMO_EN_WORDS = ['the', 'what', 'is', 'was', 'are', 'my', 'when', 'how', 'which', 'of', 'and', 'did', 'do',
      'does', 'last', 'latest', 'value', 'report', 'next', 'please', 'show', 'me', 'in', 'from', 'have', 'i', 'it'];

    /** 'sk' or 'en' for a question: Slovak letters and words vs English words. */
    function demoQuestionLang(text) {
      var t = String(text || '').toLowerCase();
      // letters of other languages (Czech ě ř ů, German ö ü ß, Polish, Hungarian, Cyrillic …): not Slovak
      if (/[ěřůöüßąęłśźżćńőűñçàèùâêîûëïõЀ-ӿ]/.test(t)) return 'en';
      var sk = 0;
      var en = 0;
      if (/[ľĺŕôäťďň]/.test(t)) sk += 3;          // Slovak-only letters
      if (/[áčéíóšúýž]/.test(t)) sk += 1;          // shared with Czech
      var words = t.match(/[a-záäčďéíĺľňóôŕšťúýž]+/g) || [];
      words.forEach(function (w) {
        if (DEMO_SK_WORDS.indexOf(w) !== -1) sk += 2;
        if (DEMO_EN_WORDS.indexOf(w) !== -1) en += 2;
      });
      return sk > en && sk >= 2 ? 'sk' : 'en';
    }

    function demoReducedMotion() {
      try { return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches); }
      catch (e) { return false; }
    }

    function demoSleep(ms, signal) {
      return new Promise(function (resolve) {
        if (signal.aborted) { resolve(); return; }
        var t = setTimeout(resolve, ms);
        signal.addEventListener('abort', function () { clearTimeout(t); resolve(); }, { once: true });
      });
    }

    /** Small chunks of a few words each, keeping the spaces. */
    function demoChunks(text) {
      var words = String(text).match(/\S+\s*/g) || [];
      var out = [];
      for (var i = 0; i < words.length;) {
        var n = 1 + Math.floor(Math.random() * 3);
        out.push(words.slice(i, i + n).join(''));
        i += n;
      }
      return out;
    }

    async function demoSendChat() {
      var input = document.getElementById('chat-input');
      if (!input || chatAbort) return;
      var text = String(input.value || '').trim().slice(0, CHAT_MAX_CHARS);
      if (!text) { input.focus(); return; }
      input.value = '';
      var forPatient = currentPatientId;
      var reply = demoChatAnswer(text);
      chatTurns.push({ role: 'user', content: text });
      var sugg = document.getElementById('chat-suggestions');
      if (sugg) clearEl(sugg);
      chatBubble('user').body.textContent = text;
      var answer = chatBubble('assistant');
      answer.msg.classList.add('is-streaming');
      var ac = new AbortController();
      chatAbort = ac;
      setChatRunning(true);
      var sk = String(reply.text || '');
      var en = String(reply.text_en || sk);
      if (reply.free) {
        // the fixed free-text reply in the question's language, kept on a UI switch
        var asked = demoQuestionLang(text) === 'sk' ? sk : en;
        sk = asked;
        en = asked;
      }
      var shown = dashLang === 'sk' ? sk : en;
      var log = document.getElementById('chat-log');
      try {
        if (demoReducedMotion()) {
          answer.body.textContent = shown;  // no animation: the whole text at once
        } else {
          var steps = ['queued', 'routing'].concat((reply.status || []).map(function (t) { return 'tool:' + t; }), ['writing']);
          for (var s = 0; s < steps.length && !ac.signal.aborted; s++) {
            var st = chatStatusText(steps[s]);
            setChatState('progress', st[0], st[1]);
            await demoSleep(260, ac.signal);
          }
          var raw = '';
          var chunks = demoChunks(shown);
          for (var c = 0; c < chunks.length && !ac.signal.aborted; c++) {
            raw += chunks[c];
            answer.body.textContent = raw;
            if (log) log.scrollTop = log.scrollHeight;
            await demoSleep(DEMO_CHUNK_MIN_MS + Math.floor(Math.random() * (DEMO_CHUNK_MAX_MS - DEMO_CHUNK_MIN_MS + 1)), ac.signal);
          }
        }
      } finally {
        if (chatAbort === ac) chatAbort = null;
        setChatRunning(false);
      }
      if (forPatient !== currentPatientId) return;
      answer.msg.classList.remove('is-streaming');
      if (ac.signal.aborted) {
        answer.msg.classList.add('is-stopped');
        var note = document.createElement('p');
        note.className = 'chat-stopped';
        answer.msg.appendChild(setI18n(note, 'Zastavené.', 'Stopped.'));
        chatTurns.pop();
        setChatState(null);
        return;
      }
      setI18n(answer.body, sk, en);  // both languages, so the language switch follows
      chatTurns.push({ role: 'assistant', content: shown.slice(0, 3500) });
      chatAppendSources(answer, Array.isArray(reply.citations) ? reply.citations : []);
      chatAppendTrace(answer, DEMO_TRACE_ID);  // #1049: an invented trace (demoRoute)
      setChatState(null);
      if (log) log.scrollTop = log.scrollHeight;
    }

    async function sendChat() {
      if (DEMO) { await demoSendChat(); return; }  // #1024: scripted, never a request
      var input = document.getElementById('chat-input');
      if (!input || chatAbort) return;
      var text = String(input.value || '').trim().slice(0, CHAT_MAX_CHARS);
      if (!text) { input.focus(); return; }
      input.value = '';
      var forPatient = currentPatientId;
      chatTurns.push({ role: 'user', content: text });
      var sugg = document.getElementById('chat-suggestions');
      if (sugg) clearEl(sugg);
      chatBubble('user').body.textContent = text;
      var answer = chatBubble('assistant');
      answer.msg.classList.add('is-streaming');
      setChatState(null);
      startChatProgress(answer, text);  // #1026: phase, elapsed, ETA under the answer
      var ac = new AbortController();
      chatAbort = ac;
      setChatRunning(true);
      var raw = '';
      var citations = [];
      var answerDocIds = [];  // #1051: tool-result ids the answer may link inline
      var disclaimer = '';
      var errorCode = null;
      var traceId = null;  // #1049: the owner-only trace of this answer (done / error)
      var done = false;
      var sentConversation = chatConversationId;
      var newConversation = null;
      // a stored conversation: the server reads the earlier turns itself
      var payload = { patient_id: forPatient, lang: dashLang, messages: chatMessages() };
      if (sentConversation) {
        payload.conversation_id = sentConversation;
        payload.messages = [{ role: 'user', content: text }];
      }
      try {
        var resp = await fetch('/api/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: ac.signal
        });
        if (resp.status === 401) { logout(); return; }
        if (!resp.ok || !resp.body) {
          errorCode = (resp.status === 404 && sentConversation) ? 'conversation_gone'
            : resp.status === 409 ? 'busy'
            : resp.status === 429 ? 'rate_limited'
            : (resp.status === 404 || resp.status === 403) ? 'refused'
            : (resp.status === 400 || resp.status === 413) ? 'invalid_request'
            : 'internal_error';
        } else {
          var reader = resp.body.getReader();
          var decoder = new TextDecoder();
          var buf = '';
          var handle = function (line) {
            if (!line.trim()) return;
            var ev;
            try { ev = JSON.parse(line); } catch (e) { return; }
            var d = (ev && ev.data) || {};
            noteChatProgress(ev.type, d);  // every line proves the turn is alive
            if (ev.type === 'status' || ev.type === 'heartbeat') {
              // shown under the pending answer (renderChatProgress)
            } else if (ev.type === 'delta') {
              raw += String(d.text || '');
              answer.body.textContent = raw;
              var log = document.getElementById('chat-log');
              if (log) log.scrollTop = log.scrollHeight;
            } else if (ev.type === 'citation') {
              citations.push(d);
            } else if (ev.type === 'done') {
              done = true;
              disclaimer = String(d.disclaimer || '');
              if (Array.isArray(d.doc_ids)) answerDocIds = d.doc_ids;
              if (typeof d.conversation_id === 'string' && d.conversation_id) newConversation = d.conversation_id;
              if (typeof d.trace_id === 'string') traceId = d.trace_id;
            } else if (ev.type === 'error') {
              errorCode = String(d.code || 'internal_error');
              if (typeof d.trace_id === 'string') traceId = d.trace_id;
            }
          };
          while (true) {
            var chunk = await reader.read();
            if (chunk.done) break;
            buf += decoder.decode(chunk.value, { stream: true });
            var lines = buf.split('\n');
            buf = lines.pop();
            lines.forEach(handle);
          }
          handle(buf);
          if (!done && !errorCode) errorCode = 'network';
        }
      } catch (e) {
        if (ac.signal.aborted) {
          stopChatProgress();
          if (chatAbort === ac) chatAbort = null;
          setChatRunning(false);
          answer.msg.classList.remove('is-streaming');
          answer.msg.classList.add('is-stopped');
          var note = document.createElement('p');
          note.className = 'chat-stopped';
          answer.msg.appendChild(setI18n(note, 'Zastavené.', 'Stopped.'));
          chatTurns.pop();  // the stopped question is not sent again as history
          setChatState(null);
          var again = chatRetryQuestion;
          chatRetryQuestion = null;
          if (again && forPatient === currentPatientId) {
            // #1026 Retry: the same question once more, after the server let go of the turn
            setTimeout(function () {
              var box = document.getElementById('chat-input');
              if (!box || chatAbort) return;
              box.value = again;
              window._dispatch('sendChat', box);
            }, 800);
          }
          return;
        }
        errorCode = 'network';
      } finally {
        stopChatProgress();
        if (chatAbort === ac) chatAbort = null;
        setChatRunning(false);
      }
      if (forPatient !== currentPatientId) return;  // switched patient: the log was reset
      answer.msg.classList.remove('is-streaming');
      if (errorCode) {
        chatTurns.pop();
        chatError(answer, errorCode);
        chatAppendTrace(answer, traceId);
        if (errorCode === 'conversation_gone') {
          // the next question starts a new conversation; the list shows where it went
          chatConversationId = null;
          chatTurns = [];
          await loadChatConversations();
        }
        return;
      }
      // The disclaimer the core appends goes on its own line under the answer.
      var body = raw;
      if (disclaimer && body.slice(-disclaimer.length) === disclaimer) {
        body = body.slice(0, -disclaimer.length).replace(/\s+$/, '');
      }
      // #1020: tables and lists as real HTML; #1051: known "[doc N]" refs as links
      renderChatAnswer(answer.body, body, chatKnownIds(citations, answerDocIds));
      chatTurns.push({ role: 'assistant', content: body.slice(0, 3500) });
      chatAppendSources(answer, citations);
      chatAppendTrace(answer, traceId);
      setChatState(null);
      // #1022: the server stored the turn; the next question continues it
      if (newConversation) {
        chatConversationId = newConversation;
        await loadChatConversations();
      } else if (sentConversation) {
        await loadChatConversations();
      } else {
        renderChatConversations();  // not stored: "New conversation" still clears the page
      }
    }

    /** Citation chips and the disclaimer under an answer (live or reopened). */
    function chatAppendSources(answer, citations) {
      if (citations && citations.length) {
        var cites = document.createElement('div');
        cites.className = 'chat-cites';
        cites.setAttribute('role', 'group');
        cites.setAttribute('data-sk-label', 'Zdroje');
        cites.setAttribute('data-en-label', 'Sources');
        cites.setAttribute('aria-label', dashLang === 'sk' ? 'Zdroje' : 'Sources');
        citations.forEach(function (c) {
          if (c && Number(c.document_id) > 0) cites.appendChild(chatCitationChip(c));
        });
        answer.msg.appendChild(cites);
      }
      var disc = document.createElement('p');
      disc.className = 'chat-disclaimer';
      answer.msg.appendChild(setI18n(disc,
        'Toto nie je lekárska rada. Pri rozhodnutiach o liečbe sa poraďte so svojím lekárom.',
        'This is not medical advice. Ask your doctor before any decision about treatment.'));
    }

    // ── #1049: the owner-only trace of an answer ("Show trace") ──
    // The server keeps an encrypted record of the steps of each answer for 7
    // days (CHAT_TRACE_MODE=owner); only this patient's caregiver can read it
    // through GET /api/chat/trace. Shown as plain text (textContent), never HTML.
    var DEMO_TRACE_ID = '00000000-0000-4000-8000-00000000d1ce';
    var TRACE_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

    function chatAppendTrace(answer, traceId) {
      if (typeof traceId !== 'string' || !TRACE_ID_RE.test(traceId)) return;
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'text-link chat-trace-toggle';
      btn.setAttribute('aria-expanded', 'false');
      btn.setAttribute('data-action', 'toggleChatTrace|' + traceId + '|@this');
      answer.msg.appendChild(setI18n(btn, 'Ako vznikla odpoveď', 'How this answer was found'));
    }

    async function toggleChatTrace(traceId, btn) {
      if (!btn || !TRACE_ID_RE.test(String(traceId))) return;
      var box = btn.nextElementSibling;
      if (box && box.classList.contains('chat-trace')) {
        box.hidden = !box.hidden;
        btn.setAttribute('aria-expanded', box.hidden ? 'false' : 'true');
        return;
      }
      box = document.createElement('pre');
      box.className = 'chat-trace';
      btn.parentNode.insertBefore(box, btn.nextSibling);
      btn.setAttribute('aria-expanded', 'true');
      setI18n(box, 'Načítavam…', 'Loading…');
      var data = null;
      try {
        data = await apiFetch('/api/chat/trace?trace_id=' + encodeURIComponent(String(traceId)));
      } catch (e) {
        data = null;
      }
      if (!data || !data.trace) {
        setI18n(box, 'Priebeh nie je k dispozícii (uchováva sa 7 dní).',
          'The trace is not available (it is kept for 7 days).');
        return;
      }
      box.removeAttribute('data-sk');
      box.removeAttribute('data-en');
      box.textContent = JSON.stringify(data.trace, null, 2);
    }

    function stopChat() {
      if (chatAbort) chatAbort.abort();
    }

    (function initChatComposer() {
      var input = document.getElementById('chat-input');
      if (!input) return;
      input.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          window._dispatch('sendChat', input);
        }
      });
    })();

    // ── Demo data (public /demo) ────────────────────────────────────────
    var demoData = null;

    async function ensureDemoData() {
      if (demoData) return demoData;
      var resp = await fetch('/api/demo-data');
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      demoData = await resp.json();
      return demoData;
    }

    /** The demo twin of an API path: the same JSON shape the real route returns. */
    function demoRoute(url) {
      var path = new URL(url, location.origin).pathname;
      var d = (demoData && demoData.dashboard) || {};
      if (path === '/status') return d.status;
      if (path === '/api/documents') return withDemoUploads(d.documents);
      if (path === '/api/activity') return d.activity;
      if (path === '/api/inbound-address') return d.inbound_address;
      if (path === '/api/trial-status') return d.trial_status;
      if (path === '/api/onboarding') return d.onboarding;  // #1172: invented progress
      if (path === '/api/inbound-quarantine') return d.inbound_quarantine;
      if (path === '/api/patient-details') return d.patient_details;  // the invented patient
      if (path === '/api/members') return d.members;  // #1173: invented people with access
      if (path === '/api/invitations') return { invitations: [] };  // #1173: none in the demo
      if (path === '/api/public-links') return d.public_links;  // #1173 slice B: invented links
      if (path === '/api/builder-keys') return d.builder_keys;  // #1386: invented keys, never a secret
      if (path === '/api/connected-assistants') return d.connected_assistants;  // #1562: invented grants
      if (path === '/api/health-facts/pending') return d.health_facts_pending;  // #1562: invented saved facts
      if (path === '/api/apple-health') return d.apple_health;  // #1305: invented import state
      if (path === '/api/exercise-program') return d.exercise_program;  // #1353: invented program
      if (path === '/api/agent-rules') return d.agent_rules;  // nothing proposed in the demo
      if (path === '/api/visit-brief') return d.visit_brief;  // #1258: invented brief
      if (path === '/api/genetics') return d.genetics;  // #1459: invented DNA test results
      if (path === '/api/artifacts') return d.artifacts;  // #1408: invented registered artifacts
      if (path === '/api/gmail/labels') return d.gmail_labels;  // #1318: invented labels
      if (path === '/api/calendar/calendars') return d.calendar_calendars;  // #1318: invented calendars
      if (path === '/api/inbound-quarantine/preview') {
        // #976: an invented drawing per item and file (never a network call)
        var qp = new URL(url, location.origin).searchParams;
        return (d.inbound_quarantine_previews || {})[qp.get('item_id') + ':' + qp.get('n')] || { src: null };
      }
      if (path === '/api/patients') return d.patients;
      if (path === '/api/chat/suggestions') return d.chat_suggestions;  // #1023: invented questions
      if (path === '/api/chat/conversations') {
        // #1022: an invented saved conversation; the demo trash is empty
        var ct = new URL(url, location.origin).searchParams.get('trash') === '1';
        return ct ? d.chat_conversations_trash : d.chat_conversations;
      }
      if (path === '/api/chat/conversation') {
        var cid = new URL(url, location.origin).searchParams.get('conversation_id');
        return (d.chat_conversation_turns || {})[cid] || { turns: [] };
      }
      if (path === '/api/chat/trace') return d.chat_trace;  // #1049: an invented trace
      if (path === '/api/admin/adoption') return d.adoption;  // #709: invented counts
      if (path === '/api/admin/llm-usage') {
        // #1423: invented counts, one view per period and grouping
        var lq = new URL(url, location.origin).searchParams;
        var lu = d.llm_usage || {};
        return lu[(lq.get('days') || '30') + ':' + (lq.get('group') || 'caller')] || lu['30:caller'];
      }
      if (path === '/api/admin/chat') return d.chat_monitor;  // #1026: invented counts
      if (path === '/api/patient-budget') return { show_pill: false };
      if (path.indexOf('/api/doc-detail/') === 0) {
        var detailId = path.split('/').pop();
        return (d.details || {})[detailId] || { error: 'not found' };
      }
      if (path === '/api/doc-thumbnails') {
        // the ids asked for, each with its drawing or null, like the real route (#948)
        var all = d.thumbnails || {};
        var out = {};
        String(new URL(url, location.origin).searchParams.get('ids') || '').split(',').forEach(function (id) {
          id = id.trim();
          if (id) out[id] = all[id] || null;
        });
        return { thumbnails: out };
      }
      return null;
    }

    var demoOpened = false;
    /** The first saved conversation of the demo is open from the start. */
    async function openDemoConversation() {
      if (demoOpened || !chatConvs.length) return;
      demoOpened = true;
      await openChatConversation(chatConvs[0].conversation_id, null);
      var log = document.getElementById('chat-log');
      if (log) log.scrollTop = 0;
    }

    var demoNoticeTimer = null;
    function demoNotice() {
      var el = document.getElementById('demo-toast');
      if (!el) {
        el = document.createElement('div');
        el.id = 'demo-toast';
        el.className = 'demo-toast';
        el.setAttribute('role', 'status');
        document.body.appendChild(el);
      }
      setI18n(el, 'V ukážke je táto akcia vypnutá. Po prihlásení funguje nad vašimi dokumentmi.',
        'This action is switched off in the demo. After sign-in it works on your own documents.');
      el.hidden = false;
      if (demoNoticeTimer) clearTimeout(demoNoticeTimer);
      demoNoticeTimer = setTimeout(function () { el.hidden = true; }, 4500);
    }

    // ── Add documents (#921) ────────────────────────────────────────────
    // Files go one at a time (one request each: the server holds one DB
    // connection and one Drive writer) to POST /api/upload, which puts them
    // unchanged into the patient's inbox on Drive. In the demo nothing is
    // sent: the files become invented inbox rows ("Waiting to be processed"),
    // the same shape GET /api/documents gives a file waiting in the inbox.

    var UPLOAD_MAX_BYTES = 25 * 1024 * 1024;
    var UPLOAD_MAX_FILES = 20;
    var UPLOAD_EXTS = ['pdf', 'jpg', 'jpeg', 'png', 'heic', 'heif', 'tif', 'tiff', 'webp', 'md', 'txt'];
    var UPLOAD_GENOTYPE_EXTS = ['vcf', 'gz', 'csv', 'tsv'];
    var UPLOAD_CODE_TEXT = {
      type_not_allowed: ['Tento typ súboru sa nenahráva.', 'This file type is not accepted.'],
      raw_genotype_excluded: ['Surové genetické dáta sa nenahrávajú.', 'Raw genetic data is not accepted.'],
      file_too_large: ['Súbor má viac ako 25 MB.', 'The file is larger than 25 MB.'],
      empty_file: ['Súbor je prázdny.', 'The file is empty.'],
      content_mismatch: ['Obsah súboru nezodpovedá jeho prípone.', 'The file content does not match its extension.'],
      not_attempted: ['Neodoslané, predchádzajúci súbor zlyhal.', 'Not sent, the previous file failed.'],
      failed: ['Nahrávanie zlyhalo. Skúste to znova neskôr.', 'The upload failed. Try again later.']
    };
    var UPLOAD_SLOW_TEXT = ['Spojenie bolo na tento súbor príliš pomalé alebo sa prerušilo. Skúste Wi-Fi alebo menší súbor.',
      'The connection was too slow for this file or was interrupted. Try Wi-Fi or a smaller file.'];
    var uploadQueue = Promise.resolve();
    var demoUploads = [];
    var demoUploadSeq = 0;

    function toggleUploadPanel() {
      var panel = document.getElementById('upload-panel');
      var btn = document.getElementById('upload-btn');
      if (!panel || !btn) return;
      panel.hidden = !panel.hidden;
      btn.setAttribute('aria-expanded', panel.hidden ? 'false' : 'true');
    }

    function closeUploadPanel() {
      var panel = document.getElementById('upload-panel');
      var btn = document.getElementById('upload-btn');
      if (panel) panel.hidden = true;
      if (btn) btn.setAttribute('aria-expanded', 'false');
    }

    function openUploadPanel() {
      showPage('docs');
      var panel = document.getElementById('upload-panel');
      if (panel && panel.hidden) toggleUploadPanel();
    }

    function uploadFromInput(input) {
      var files = Array.prototype.slice.call(input.files || []);
      input.value = '';  // the same file can be chosen again
      uploadFiles(files);
    }

    function fmtSize(bytes) {
      if (bytes < 1024 * 1024) return Math.max(1, Math.round(bytes / 1024)) + ' kB';
      return (bytes / (1024 * 1024)).toFixed(1).replace('.', dashLang === 'sk' ? ',' : '.') + ' MB';
    }

    function uploadExt(name) {
      var i = name.lastIndexOf('.');
      return i > 0 ? name.slice(i + 1).toLowerCase() : '';
    }

    /** The browser's own check (the server checks again): a refusal code or ''. */
    function uploadPrecheck(file) {
      var ext = uploadExt(file.name || '');
      if (UPLOAD_GENOTYPE_EXTS.indexOf(ext) !== -1) return 'raw_genotype_excluded';
      if (UPLOAD_EXTS.indexOf(ext) === -1) return 'type_not_allowed';
      if (!file.size) return 'empty_file';
      if (file.size > UPLOAD_MAX_BYTES) return 'file_too_large';
      return '';
    }

    function uploadNote(sk, en) {
      var note = document.getElementById('upload-note');
      if (!note) return;
      if (!sk) { note.hidden = true; note.textContent = ''; return; }
      setI18n(note, sk, en);
      note.hidden = false;
    }

    /** One row of the upload list; returns setters for its progress and state. */
    function uploadItem(file) {
      var list = document.getElementById('upload-list');
      var li = document.createElement('li');
      li.className = 'upload-item';
      var mark = stateMark('progress');
      li.appendChild(mark);
      var main = document.createElement('div');
      main.className = 'upload-main';
      var name = document.createElement('span');
      name.className = 'upload-name';
      name.textContent = file.name;
      main.appendChild(name);
      var meta = document.createElement('span');
      meta.className = 'upload-meta';
      meta.textContent = fmtSize(file.size || 0);
      main.appendChild(meta);
      var bar = document.createElement('progress');
      bar.className = 'upload-bar';
      bar.max = 100;
      bar.value = 0;
      bar.setAttribute('aria-label', file.name);
      main.appendChild(bar);
      var state = document.createElement('span');
      state.className = 'upload-state';
      setI18n(state, 'Čaká na odoslanie', 'Waiting to be sent');
      main.appendChild(state);
      li.appendChild(main);
      if (list) list.insertBefore(li, list.firstChild);
      return {
        progress: function (pct) { bar.value = pct; setI18n(state, 'Odosiela sa… ' + pct + ' %', 'Sending… ' + pct + ' %'); },
        done: function (kind, sk, en) {
          li.replaceChild(stateMark(kind), li.firstChild);
          li.classList.add('is-' + kind);
          bar.value = 100;
          bar.hidden = true;
          setI18n(state, sk, en);
        }
      };
    }

    function uploadFiles(files) {
      files = (files || []).filter(function (f) { return f && f.name && f.name.charAt(0) !== '.'; });
      if (!files.length) return;
      openUploadPanel();
      if (files.length > UPLOAD_MAX_FILES) {
        uploadNote('Naraz najviac ' + UPLOAD_MAX_FILES + ' súborov; vybrali ste ' + files.length + '. Rozdeľte ich, prosím, na menšie dávky.',
          'At most ' + UPLOAD_MAX_FILES + ' files at a time; you chose ' + files.length + '. Please split them into smaller batches.');
        return;
      }
      if (DEMO) { simulateDemoUpload(files); return; }  // nothing leaves the browser
      if (isAdminMode || !currentPatientId) return;
      uploadNote('', '');
      var items = files.map(function (f) { return { file: f, row: uploadItem(f) }; });
      items.forEach(function (it) {
        uploadQueue = uploadQueue.then(function () { return uploadOne(it.file, it.row); });
      });
      uploadQueue = uploadQueue.then(function () { refresh(); });
    }

    /** Send one file; always resolves (a failure is shown on its row). */
    function uploadOne(file, row) {
      var code = uploadPrecheck(file);
      if (code) {
        var t = UPLOAD_CODE_TEXT[code];
        row.done('attention', t[0], t[1]);
        return Promise.resolve();
      }
      return new Promise(function (resolve) {
        var xhr = new XMLHttpRequest();
        xhr.open('POST', '/api/upload?patient_id=' + encodeURIComponent(currentPatientId));
        xhr.upload.onprogress = function (e) {
          if (e.lengthComputable) row.progress(Math.min(99, Math.round(e.loaded * 100 / e.total)));
        };
        // A request longer than the proxy's read timeout (60 s) is cut: on a weak
        // uplink a large file ends as a reset, a timeout or a 502/504. Say so
        // plainly; never retry by itself (the person decides).
        var tooSlow = function () {
          row.done('attention', UPLOAD_SLOW_TEXT[0], UPLOAD_SLOW_TEXT[1]);
          resolve();
        };
        xhr.onerror = tooSlow;
        xhr.ontimeout = tooSlow;
        xhr.onload = function () {
          var data = {};
          try { data = JSON.parse(xhr.responseText || '{}'); } catch (e) { data = {}; }
          if (xhr.status === 401) { logout(); resolve(); return; }
          if (xhr.status === 502 || xhr.status === 504 || xhr.status === 0) { tooSlow(); return; }
          if (xhr.status === 413) {
            row.done('attention', UPLOAD_CODE_TEXT.file_too_large[0], UPLOAD_CODE_TEXT.file_too_large[1]);
          } else if (xhr.status !== 200) {
            row.done('attention', data.message_sk || 'Nahrávanie bolo odmietnuté.', data.message_en || 'The upload was refused.');
          } else {
            var f = (data.files || [])[0] || {};
            if (f.status === 'uploaded') {
              if (data.path === 'curated_inbox') {
                row.done('ready', 'V priečinku pre nové súbory; spracovanie začne o niekoľko minút.', 'In the inbox; processing starts in a few minutes.');
              } else {
                row.done('ready', 'Uložené na Google Drive; čaká na prečítanie.', 'Saved to Google Drive; waiting to be read.');
              }
            } else {
              var text = UPLOAD_CODE_TEXT[f.code] || UPLOAD_CODE_TEXT.failed;
              row.done('attention', text[0], text[1]);
            }
          }
          resolve();
        };
        var form = new FormData();
        form.append('files', file, file.name);
        xhr.send(form);
      });
    }

    /** Demo: invented rows only, nothing is read or sent. */
    function simulateDemoUpload(files) {
      var now = new Date().toISOString().slice(0, 19);
      files.forEach(function (f) {
        var row = uploadItem(f);
        var code = uploadPrecheck(f);
        if (code) { row.done('attention', UPLOAD_CODE_TEXT[code][0], UPLOAD_CODE_TEXT[code][1]); return; }
        demoUploadSeq += 1;
        // the same shape as an inbox row of GET /api/documents (dashboard_inbox.row)
        demoUploads.push({
          id: 'inbox:demo-upload-' + demoUploadSeq, inbox: true, filename: f.name, category: null,
          date: null, institution: null, gdrive_id: null, size: f.size || 0, mime: f.type || '',
          uploaded_at: now, has_ocr: false, has_ai: false,
          has_metadata: false, has_date: false, has_institution: false, is_synced: false,
          is_standard_name: false, fully_complete: false, curated: true, attention_reason: null,
          ready: false, stage: 'in_inbox', steps: { extracted: false, named: false, filed: false }
        });
        row.done('ready', 'Ukážka: nič sa neodoslalo, riadok je len v tomto prehliadači.', 'Demo: nothing was uploaded, the row exists only in this browser.');
      });
      uploadNote('Ukážka: súbory sa neodoslali. V aplikácii by išli do priečinka pacienta na Google Drive a hneď by sa tu zobrazili ako „Čaká na spracovanie“.',
        'Demo: nothing was uploaded. In the app the files would go into the patient folder on Google Drive and show up here right away as “Waiting to be processed”.');
      refresh();
    }

    function withDemoUploads(docs) {
      if (!docs || !demoUploads.length) return docs;
      var copy = JSON.parse(JSON.stringify(docs));
      copy.documents = (copy.documents || []).concat(JSON.parse(JSON.stringify(demoUploads)));
      if (copy.summary) {
        copy.summary.total = (copy.summary.total || 0) + demoUploads.length;
        copy.summary.in_progress = (copy.summary.in_progress || 0) + demoUploads.length;
        copy.summary.inbox = (copy.summary.inbox || 0) + demoUploads.length;
      }
      return copy;
    }

    /** Drop files or folders anywhere on the document section. */
    function droppedFiles(dt) {
      var items = dt && dt.items ? Array.prototype.slice.call(dt.items) : [];
      var entries = items.map(function (it) { return it.webkitGetAsEntry ? it.webkitGetAsEntry() : null; })
        .filter(function (e) { return e; });
      if (!entries.length) return Promise.resolve(Array.prototype.slice.call((dt && dt.files) || []));
      function walk(entry) {
        if (entry.isFile) return new Promise(function (res) { entry.file(function (f) { res([f]); }, function () { res([]); }); });
        if (!entry.isDirectory) return Promise.resolve([]);
        var reader = entry.createReader();
        return new Promise(function (res) {
          var all = [];
          (function more() {
            reader.readEntries(function (batch) {
              if (!batch.length) {
                Promise.all(all.map(walk)).then(function (lists) { res([].concat.apply([], lists)); });
                return;
              }
              all = all.concat(batch);
              more();
            }, function () { res([]); });
          })();
        });
      }
      return Promise.all(entries.map(walk)).then(function (lists) { return [].concat.apply([], lists); });
    }

    function initUploadDrop() {
      var zone = document.querySelector('.docs-section');
      if (!zone) return;
      function canUpload(e) {
        var types = e.dataTransfer ? Array.prototype.slice.call(e.dataTransfer.types || []) : [];
        var btn = document.getElementById('upload-btn');
        return types.indexOf('Files') !== -1 && btn && !btn.hidden;
      }
      zone.addEventListener('dragover', function (e) {
        if (!canUpload(e)) return;
        e.preventDefault();
        zone.classList.add('is-dropping');
      });
      zone.addEventListener('dragleave', function (e) {
        if (!zone.contains(e.relatedTarget)) zone.classList.remove('is-dropping');
      });
      zone.addEventListener('drop', function (e) {
        zone.classList.remove('is-dropping');
        if (!canUpload(e)) return;
        e.preventDefault();
        droppedFiles(e.dataTransfer).then(uploadFiles);
      });
    }
    initUploadDrop();

    // ── Document e-mail address (#950) ──────────────────────────────────
    // The caregiver's private address for documents: copy, vCard, rotate (an
    // armed second click, no browser dialog). Hidden for an admin's read-only
    // view (the server refuses too) and while the server has it switched off.
    // In /demo the address is invented and rotating only explains itself.

    var inboundData = null;
    var inboundFor = null;
    var inboundArmed = null;

    function inboundStatus(sk, en) {
      var el = document.getElementById('inbound-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function hideInboundCard() {
      var card = document.getElementById('inbound-card');
      if (card) card.hidden = true;
      inboundData = null;
    }

    function showInboundAddress(data) {
      var card = document.getElementById('inbound-card');
      var addr = document.getElementById('inbound-address');
      if (!card || !addr) return;
      inboundData = data;
      addr.textContent = data.address;
      card.hidden = false;
    }

    async function loadInboundAddress(force) {
      if (!document.getElementById('inbound-card')) return;
      if (isAdminMode || (!DEMO && !currentPatientId)) { hideInboundCard(); inboundFor = null; return; }
      if (!force && inboundFor === currentPatientId) return;
      inboundFor = currentPatientId;
      inboundStatus('', '');
      try {
        var data = await apiFetch('/api/inbound-address');
        if (!data || !data.enabled || !data.address) { hideInboundCard(); return; }
        showInboundAddress(data);
      } catch (e) {
        hideInboundCard();
      }
    }

    function copyInboundAddress() {
      if (!inboundData) return;
      var text = inboundData.address;
      var done = function () { inboundStatus('Adresa je skopírovaná.', 'The address is copied.'); };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, function () {
          inboundStatus('Kopírovanie sa nepodarilo; označte adresu a skopírujte ju ručne.',
            'Copying failed; select the address and copy it by hand.');
        });
        return;
      }
      var el = document.getElementById('inbound-address');
      if (el && window.getSelection) {
        var range = document.createRange();
        range.selectNodeContents(el);
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      }
    }

    function downloadInboundVcard() {
      if (!inboundData) return;
      var name = dashLang === 'sk' ? 'Zdravomat dokumenty' : 'Oncofiles documents';
      var card = ['BEGIN:VCARD', 'VERSION:3.0', 'FN:' + name, 'N:;' + name + ';;;',
        'EMAIL;TYPE=INTERNET:' + inboundData.address, 'END:VCARD', ''].join('\r\n');
      var url = URL.createObjectURL(new Blob([card], { type: 'text/vcard' }));
      var a = document.createElement('a');
      a.href = url;
      a.download = 'oncofiles-documents.vcf';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    }

    async function rotateInboundAddress() {
      if (!inboundData || isAdminMode || !currentPatientId) return;
      var btn = document.getElementById('inbound-rotate-btn');
      if (inboundArmed !== currentPatientId) {
        inboundArmed = currentPatientId;
        armButton(btn);
        inboundStatus('Stará adresa prestane fungovať.', 'The old address stops working.');
        setTimeout(function () {
          if (inboundArmed === null) return;
          inboundArmed = null;
          disarmButton(btn, 'Vytvoriť novú adresu', 'Create a new address');
          inboundStatus('', '');
        }, 6000);
        return;
      }
      inboundArmed = null;
      disarmButton(btn, 'Vytvoriť novú adresu', 'Create a new address');
      try {
        var resp = await fetch('/api/inbound-address/rotate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patient_id: currentPatientId })
        });
        if (resp.status === 401) { logout(); return; }
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        var data = await resp.json();
        if (!data || !data.address) throw new Error('no address');
        showInboundAddress(data);
        inboundStatus('Nová adresa je aktívna; stará už dokumenty neprijíma.',
          'The new address is active; the old one no longer takes documents.');
      } catch (e) {
        inboundStatus('Novú adresu sa nepodarilo vytvoriť. Skúste to znova neskôr.',
          'A new address could not be created. Try again later.');
      }
    }

    // ── #1305: Apple Health (the caregiver's settings) ──────────────────────
    // GET /api/apple-health gives the switch, the metric selection, the live
    // token's times and the last import (counts only). Token / settings /
    // disconnect POST with the patient in the body; the export upload sends
    // the file as the raw body. Owner only: hidden in every read-only view
    // and while the server has the feature off. Disconnect arms first.
    var appleHealthData = null;
    var appleHealthToken = '';
    var appleHealthArmed = null;
    var appleHealthPoll = null;
    var AH_GROUP_TEXT = {
      weight: ['Hmotnosť', 'Weight'],
      blood_pressure: ['Krvný tlak', 'Blood pressure'],
      temperature: ['Telesná teplota', 'Body temperature'],
      resting_heart_rate: ['Pokojový pulz', 'Resting heart rate'],
      hrv: ['Variabilita pulzu (HRV)', 'Heart rate variability (HRV)'],
      oxygen_saturation: ['Saturácia kyslíkom', 'Oxygen saturation'],
      steps: ['Kroky', 'Steps'],
      active_energy: ['Aktívna energia', 'Active energy'],
      sleep: ['Spánok', 'Sleep']
    };
    var AH_ERROR_TEXT = {
      daily_limit: ['Dnes ste vytvorili priveľa tokenov. Skúste to zajtra.', 'You created too many tokens today. Try again tomorrow.'],
      source_disabled: ['Najprv zapnite prijímanie údajov z Apple Health.', 'Switch on accepting data from Apple Health first.'],
      busy: ['Práve sa spracúva iný export. Skúste to o minútu.', 'Another export is being processed. Try again in a minute.'],
      body_too_large: ['Súbor je príliš veľký.', 'The file is too large.'],
      not_zip_or_xml: ['Nahrajte súbor export.zip alebo export.xml z aplikácie Zdravie.', 'Upload the export.zip or export.xml file from the Health app.'],
      export_xml_not_found: ['V súbore ZIP chýba export.xml.', 'The ZIP file has no export.xml.'],
      not_an_apple_health_export: ['Toto nie je export z aplikácie Zdravie.', 'This is not an export from the Health app.'],
      xml_malformed: ['Súbor je poškodený.', 'The file is damaged.'],
      apple_health_unavailable: ['Apple Health je teraz vypnuté.', 'Apple Health is switched off right now.'],
      import_running: ['Export sa ešte spracúva. Počkajte, kým sa dokončí.', 'An export is still being processed. Wait until it finishes.'],
      zip_unreadable: ['Súbor ZIP sa nedá prečítať.', 'The ZIP file cannot be read.'],
      zip_ratio: ['Súbor ZIP vyzerá podozrivo a odmietli sme ho.', 'The ZIP file looks suspicious and was refused.'],
      xml_too_large: ['export.xml je príliš veľký.', 'export.xml is too large.'],
      'request timeout': ['Nahrávanie trvalo príliš dlho. Skúste to cez Wi-Fi.', 'The upload took too long. Try over Wi-Fi.']
    };

    function appleHealthStatus(sk, en) {
      var el = document.getElementById('ah-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function hideAppleHealthCard() {
      var card = document.getElementById('apple-health-card');
      if (card) card.hidden = true;
      appleHealthData = null;
      if (appleHealthPoll) { clearTimeout(appleHealthPoll); appleHealthPoll = null; }
    }

    function renderAppleHealth(data) {
      var card = document.getElementById('apple-health-card');
      if (!card) return;
      if (!data || !data.available) { hideAppleHealthCard(); return; }
      appleHealthData = data;
      if (data.token) setRowState('apple-health-card', 'pripojené', 'connected');
      else setRowState('apple-health-card', '', '');
      var enabled = document.getElementById('ah-enabled');
      if (enabled) enabled.checked = !!data.enabled;
      var on = document.getElementById('ah-on');
      if (on) on.hidden = !data.enabled;
      var off = document.getElementById('ah-disconnect-btn');
      if (off) off.hidden = !data.token;  // it only cancels the phone's token
      var ask = document.getElementById('ah-ask');
      if (ask) ask.hidden = !(data.last_import_at && (chatEnabled || DEMO));
      var list = document.getElementById('ah-metrics');
      if (list) {
        while (list.firstChild) list.removeChild(list.firstChild);
        (data.groups || []).forEach(function (g) {
          var row = document.createElement('label');
          row.className = 'check';
          var box = document.createElement('input');
          box.type = 'checkbox';
          box.id = 'ah-metric-' + g;
          box.value = g;
          box.checked = (data.metrics || []).indexOf(g) >= 0;
          box.setAttribute('data-change', 'saveAppleHealthSettings');
          var label = document.createElement('span');
          var t = AH_GROUP_TEXT[g] || [g, g];
          setI18n(label, t[0], t[1]);
          row.appendChild(box);
          row.appendChild(label);
          list.appendChild(row);
        });
      }
      var url = document.getElementById('ah-url');
      if (url) url.textContent = location.origin + '/ingest/apple-health';
      var state = document.getElementById('ah-state');
      if (state) {
        var sk = [], en = [];
        if (data.token) {
          sk.push('Token vytvorený ' + fmtDateTime(data.token.created_at, 'sk'));
          en.push('Token created ' + fmtDateTime(data.token.created_at, 'en'));
          if (data.token.last_used_at) {
            sk.push('naposledy použitý ' + fmtDateTime(data.token.last_used_at, 'sk'));
            en.push('last used ' + fmtDateTime(data.token.last_used_at, 'en'));
          }
        } else {
          if (data.enabled) {
            sk.push('Žiadny token');
            en.push('No token');
          }
        }
        if (data.last_import_at && data.last_import) {
          var li = data.last_import;
          var n = (li.inserted || 0) + (li.versioned || 0);
          // #1645 U-058: counts after a colon (no Slovak plural to get wrong)
          sk.push('posledný import ' + fmtDateTime(data.last_import_at, 'sk') + ': nové alebo zmenené hodnoty: ' + n + ', bez zmeny: ' + (li.unchanged || 0));
          en.push('last import ' + fmtDateTime(data.last_import_at, 'en') + ': new or changed values: ' + n + ', unchanged: ' + (li.unchanged || 0));
        }
        var imp = data.import;
        if (imp && imp.state === 'running') {
          sk.push('export sa práve spracúva…');
          en.push('the export is being processed…');
        } else if (imp && imp.state === 'failed') {
          var t = AH_ERROR_TEXT[imp.code] || ['Spracovanie exportu sa nepodarilo.', 'Processing the export failed.'];
          sk.push(t[0]);
          en.push(t[1]);
        } else if (imp && imp.state === 'interrupted') {
          sk.push('spracovanie exportu prerušil reštart servera, nahrajte ho prosím znova');
          en.push('a server restart cut the export processing, please upload it again');
        }
        setI18n(state, sk.join(', '), en.join(', '));
        state.hidden = !sk.length;
      }
      card.hidden = false;
      // #1305: poll while an export import runs in the background
      if (appleHealthPoll) { clearTimeout(appleHealthPoll); appleHealthPoll = null; }
      if (!DEMO && data.import && data.import.state === 'running') {
        appleHealthPoll = setTimeout(function () { appleHealthPoll = null; loadAppleHealth(); }, 5000);
      }
    }

    async function loadAppleHealth() {
      if (!document.getElementById('apple-health-card')) return;
      if (isAdminMode || (!DEMO && !currentPatientId)) { hideAppleHealthCard(); return; }
      try {
        renderAppleHealth(await apiFetch('/api/apple-health'));
      } catch (e) {
        hideAppleHealthCard();
      }
    }

    function appleHealthError(data) {
      var t = AH_ERROR_TEXT[(data && data.error) || ''];
      if (t) appleHealthStatus(t[0], t[1]);
      else appleHealthStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
    }

    async function postAppleHealth(path, payload) {
      payload.patient_id = currentPatientId;
      var resp = await fetch(path, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (resp.status === 401) { logout(); return null; }
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      if (!resp.ok) { appleHealthError(data); return null; }
      return data;
    }

    async function saveAppleHealthSettings() {
      if (!appleHealthData || isAdminMode || !currentPatientId) return;
      var enabled = document.getElementById('ah-enabled');
      var metrics = [];
      (appleHealthData.groups || []).forEach(function (g) {
        var box = document.getElementById('ah-metric-' + g);
        if (box && box.checked) metrics.push(g);
      });
      try {
        var data = await postAppleHealth('/api/apple-health/settings', {
          enabled: !!(enabled && enabled.checked), metrics: metrics
        });
        if (!data) return;
        appleHealthStatus('Nastavenie je uložené.', 'The setting is saved.');
        await loadAppleHealth();
      } catch (e) {
        appleHealthError(null);
      }
    }

    async function createAppleHealthToken() {
      if (!appleHealthData || isAdminMode || !currentPatientId) return;
      try {
        var data = await postAppleHealth('/api/apple-health/token', {});
        if (!data || !data.token) return;
        appleHealthToken = data.token;
        var box = document.getElementById('ah-token-new');
        var val = document.getElementById('ah-token-value');
        var note = document.getElementById('ah-token-note');
        if (val) val.textContent = data.token;
        if (box) box.hidden = false;
        if (note) note.hidden = false;
        appleHealthStatus('Token je vytvorený. Skopírujte ho do Health Auto Export.', 'The token is created. Copy it into Health Auto Export.');
        var keep = appleHealthToken;
        await loadAppleHealth();
        appleHealthToken = keep;
      } catch (e) {
        appleHealthError(null);
      }
    }

    function copyAppleHealthToken() {
      if (!appleHealthToken) return;
      var done = function () { appleHealthStatus('Token je skopírovaný.', 'The token is copied.'); };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(appleHealthToken).then(done, function () {
          appleHealthStatus('Kopírovanie sa nepodarilo; označte token a skopírujte ho ručne.',
            'Copying failed; select the token and copy it by hand.');
        });
      }
    }

    async function disconnectAppleHealth() {
      if (!appleHealthData || isAdminMode || !currentPatientId) return;
      var btn = document.getElementById('ah-disconnect-btn');
      if (appleHealthArmed !== currentPatientId) {
        appleHealthArmed = currentPatientId;
        armButton(btn);
        appleHealthStatus('Telefón prestane posielať údaje.', 'The phone stops sending data.');
        setTimeout(function () {
          if (appleHealthArmed === null) return;
          appleHealthArmed = null;
          disarmButton(btn, 'Odpojiť', 'Disconnect');
          appleHealthStatus('', '');
        }, 6000);
        return;
      }
      appleHealthArmed = null;
      disarmButton(btn, 'Odpojiť', 'Disconnect');
      try {
        var data = await postAppleHealth('/api/apple-health/disconnect', {});
        if (!data) return;
        appleHealthToken = '';
        var box = document.getElementById('ah-token-new');
        var note = document.getElementById('ah-token-note');
        if (box) box.hidden = true;
        if (note) note.hidden = true;
        appleHealthStatus('Apple Health je odpojené. Uložené merania zostali.', 'Apple Health is disconnected. Stored measurements are kept.');
        await loadAppleHealth();
      } catch (e) {
        appleHealthError(null);
      }
    }

    // ── #1306: Withings (personal use only) ─────────────────────────────────
    // Shown only for an own patient that /api/patients lists in
    // withings_patients (never in the demo or a read-only view). Connect asks
    // the server for the Withings sign-in URL and goes there; Withings sends
    // the browser back to /dashboard?withings=connected|denied|failed.
    // Disconnect arms first.
    var withingsData = null;
    var withingsArmed = null;
    var WITHINGS_RESULT_TEXT = {
      ok: ['v poriadku', 'OK'],
      rate_limited: ['Withings žiada počkať, skúsime neskôr', 'Withings asked us to wait, we will try later'],
      needs_reauth: ['treba znova pripojiť', 'needs reconnecting'],
      network: ['sieť bola nedostupná, skúsime neskôr', 'the network was unavailable, we will try later'],
      api_error: ['Withings vrátil chybu, skúsime neskôr', 'Withings returned an error, we will try later'],
      malformed: ['neočakávaná odpoveď, skúsime neskôr', 'unexpected answer, we will try later'],
      token_unreadable: ['treba znova pripojiť', 'needs reconnecting'],
      patient_inactive: ['pacient nie je aktívny', 'the patient is not active'],
      internal: ['chyba servera, skúsime neskôr', 'server error, we will try later']
    };

    function withingsStatus(sk, en) {
      var el = document.getElementById('withings-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function hideWithingsCard() {
      var card = document.getElementById('withings-card');
      if (card) card.hidden = true;
      withingsData = null;
    }

    function renderWithings(data) {
      var card = document.getElementById('withings-card');
      if (!card) return;
      if (!data || !data.available) { hideWithingsCard(); return; }
      withingsData = data;
      var connected = data.status === 'connected';
      setRowState('withings-card', connected ? 'pripojené' : 'nepripojené', connected ? 'connected' : 'not connected');
      var connectBtn = document.getElementById('withings-connect-btn');
      var disconnectBtn = document.getElementById('withings-disconnect-btn');
      if (connectBtn) {
        connectBtn.hidden = connected;
        if (data.status === 'needs_reauth') setI18n(connectBtn, 'Pripojiť znova', 'Connect again');
        else setI18n(connectBtn, 'Pripojiť Withings', 'Connect Withings');
      }
      if (disconnectBtn) disconnectBtn.hidden = !(connected || data.status === 'needs_reauth');
      var state = document.getElementById('withings-state');
      if (state) {
        var sk = [], en = [];
        if (connected) {
          sk.push('Pripojené ' + fmtDateTime(data.connected_at, 'sk'));
          en.push('Connected ' + fmtDateTime(data.connected_at, 'en'));
        } else if (data.status === 'needs_reauth') {
          sk.push('Withings prístup už neplatí, pripojte účet znova');
          en.push('The Withings access is no longer valid, connect the account again');
        } else {
          sk.push('Nepripojené');
          en.push('Not connected');
        }
        if (data.last_pull_at) {
          var t = WITHINGS_RESULT_TEXT[data.last_pull_result] || WITHINGS_RESULT_TEXT.internal;
          var lp = data.last_pull || {};
          var n = (lp.inserted || 0) + (lp.versioned || 0);
          if (data.last_pull_result === 'ok') {
            sk.push('posledné stiahnutie ' + fmtDateTime(data.last_pull_at, 'sk') + ': nové alebo zmenené hodnoty: ' + n);
            en.push('last fetch ' + fmtDateTime(data.last_pull_at, 'en') + ': new or changed values: ' + n);
          } else {
            sk.push('posledné stiahnutie ' + fmtDateTime(data.last_pull_at, 'sk') + ': ' + t[0]);
            en.push('last fetch ' + fmtDateTime(data.last_pull_at, 'en') + ': ' + t[1]);
          }
        } else if (connected) {
          sk.push('prvé stiahnutie prebehne do niekoľkých minút');
          en.push('the first fetch runs within a few minutes');
        }
        setI18n(state, sk.join(', '), en.join(', '));
      }
      card.hidden = false;
    }

    async function loadWithings() {
      if (!document.getElementById('withings-card')) return;
      if (DEMO || isAdminMode || !currentPatientId || !withingsPatientIds.has(currentPatientId)) {
        hideWithingsCard();
        return;
      }
      try {
        renderWithings(await apiFetch('/api/withings'));
        noteWithingsReturn();
      } catch (e) {
        hideWithingsCard();
      }
    }

    function noteWithingsReturn() {
      // #1306: the callback's ?withings= result, shown once, then dropped from the URL
      var params = new URLSearchParams(location.search);
      var result = params.get('withings');
      if (!result) return;
      if (result === 'connected') withingsStatus('Withings je pripojené.', 'Withings is connected.');
      else if (result === 'denied') withingsStatus('Pripojenie ste nepovolili.', 'You did not allow the connection.');
      else withingsStatus('Pripojenie sa nepodarilo. Skúste to znova.', 'The connection failed. Try again.');
      params.delete('withings');
      var rest = params.toString();
      history.replaceState(null, '', location.pathname + (rest ? '?' + rest : '') + location.hash);
    }

    async function postWithings(path) {
      var resp = await fetch(path, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ patient_id: currentPatientId })
      });
      if (resp.status === 401) { logout(); return null; }
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      if (!resp.ok) {
        withingsStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
        return null;
      }
      return data;
    }

    async function connectWithings() {
      if (!withingsData || isAdminMode || !currentPatientId) return;
      try {
        var data = await postWithings('/api/withings/connect');
        if (!data || typeof data.authorize_url !== 'string') return;
        if (data.authorize_url.indexOf('https://account.withings.com/') !== 0) return;
        location.assign(data.authorize_url);
      } catch (e) {
        withingsStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    async function disconnectWithings() {
      if (!withingsData || isAdminMode || !currentPatientId) return;
      var btn = document.getElementById('withings-disconnect-btn');
      if (withingsArmed !== currentPatientId) {
        withingsArmed = currentPatientId;
        armButton(btn);
        withingsStatus('Merania sa prestanú sťahovať.', 'Measurements stop being fetched.');
        setTimeout(function () {
          if (withingsArmed === null) return;
          withingsArmed = null;
          disarmButton(btn, 'Odpojiť', 'Disconnect');
          withingsStatus('', '');
        }, 6000);
        return;
      }
      withingsArmed = null;
      disarmButton(btn, 'Odpojiť', 'Disconnect');
      try {
        var data = await postWithings('/api/withings/disconnect');
        if (!data) return;
        withingsStatus('Withings je odpojené. Uložené merania zostali.', 'Withings is disconnected. Stored measurements are kept.');
        await loadWithings();
      } catch (e) {
        withingsStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    function uploadAppleHealthExport() {
      if (!appleHealthData || isAdminMode || !currentPatientId) return;
      var input = document.getElementById('ah-file');
      if (input) { input.value = ''; input.click(); }
    }

    async function sendAppleHealthExport(input) {
      if (!input || !input.files || !input.files[0] || !currentPatientId) return;
      var file = input.files[0];
      appleHealthStatus('Nahrávam a spracúvam export, môže to trvať niekoľko minút…', 'Uploading and processing the export, this can take a few minutes…');
      try {
        var resp = await fetch('/api/apple-health/import?patient_id=' + encodeURIComponent(currentPatientId), {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/octet-stream' },
          body: file
        });
        if (resp.status === 401) { logout(); return; }
        var data = null;
        try { data = await resp.json(); } catch (e) { data = null; }
        if (!resp.ok || !data) { appleHealthError(data); return; }
        // 202: the file is on our server; it is read in the background and
        // the card polls GET /api/apple-health until the import ends
        appleHealthStatus('Súbor je nahraný a spracúva sa na pozadí. Výsledok sa tu zobrazí sám.',
          'The file is uploaded and is being processed in the background. The result appears here by itself.');
        await loadAppleHealth();
      } catch (e) {
        appleHealthError(null);
      } finally {
        input.value = '';
      }
    }

    // ── #1173: people with read-only access (the caregiver's settings) ──────
    // GET /api/members lists invitations; invite / resend / revoke POST with the
    // patient in the body. Owner only: hidden in every read-only view (an
    // admin's, a viewer's) and while the server says sharing is off. A revoke
    // arms the button first (second click within a few seconds does it).
    var membersArmed = null;

    var MEMBER_STATUS_TEXT = {
      sent: ['Pozvánka odoslaná', 'Invitation sent'],
      accepted: ['Prijatá', 'Accepted'],
      access_expired: ['Prístup vypršal', 'Access ended'],
      declined: ['Odmietnutá', 'Declined'],
      revoked: ['Zrušená', 'Revoked'],
      expired: ['Vypršala', 'Expired']
    };
    var MEMBER_ERROR_TEXT = {
      invalid_email: ['Zadajte platnú e-mailovú adresu.', 'Enter a valid e-mail address.'],
      already_caregiver: ['Táto adresa už je opatrovateľom pacienta.', 'This address is already the patient’s caregiver.'],
      already_invited: ['Táto adresa už pozvánku alebo prístup má.', 'This address already has an invitation or access.'],
      too_many_members: ['Pacient má priveľa pozvánok; najprv niektorú zrušte.', 'The patient has too many invitations; revoke one first.'],
      daily_limit: ['Dnes ste poslali priveľa pozvánok. Skúste to zajtra.', 'You sent too many invitations today. Try again tomorrow.'],
      resend_too_soon: ['Pozvánku ste práve poslali. Skúste to o chvíľu.', 'The invitation was just sent. Try again in a few minutes.'],
      not_pending: ['Túto pozvánku už nemožno poslať znova.', 'This invitation can no longer be sent again.'],
      not_accepted: ['Predĺžiť sa dá len prijatý prístup.', 'Only an accepted access can be renewed.'],
      sharing_unavailable: ['Zdieľanie je teraz vypnuté.', 'Sharing is switched off right now.']
    };

    function membersStatus(sk, en) {
      var el = document.getElementById('members-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function hideMembersCard() {
      var card = document.getElementById('members-card');
      if (card) card.hidden = true;
    }


    /** The e-mail language starts as the page's, until the person picks one. */
    function syncMemberLang() {
      var sel = document.getElementById('member-lang');
      if (sel && !sel.dataset.picked) sel.value = dashLang === 'en' ? 'en' : 'sk';
    }
    function pickMemberLang(sel) { sel.dataset.picked = '1'; }

    function renderMembers(data) {
      var card = document.getElementById('members-card');
      var list = document.getElementById('members-list');
      if (!card || !list) return;
      if (!data || !data.enabled || isAdminMode) { hideMembersCard(); return; }
      clearEl(list);
      syncMemberLang();
      var members = data.members || [];
      setRowCount('members-card', members.length);
      if (!members.length) {
        var empty = document.createElement('p');
        empty.className = 'members-empty';
        setI18n(empty, 'Zatiaľ nikto ďalší nemá prístup.', 'Nobody else has access yet.');
        list.appendChild(empty);
      }
      members.forEach(function (m) {
        var row = document.createElement('div');
        row.className = 'members-row';
        var who = document.createElement('span');
        who.className = 'members-email-cell';
        who.textContent = m.email || '–';
        row.appendChild(who);
        var st = document.createElement('span');
        st.className = 'members-state members-state-' + String(m.status || '');
        var label = MEMBER_STATUS_TEXT[m.status] || [String(m.status || ''), String(m.status || '')];
        setI18n(st, label[0] + ', len na čítanie', label[1] + ', read-only');
        row.appendChild(st);
        var times = document.createElement('span');
        times.className = 'members-times';
        setI18n(times,
          'Prijatá: ' + fmtDate(m.accepted_at, 'sk') + ', Platí do: ' + fmtDate(m.access_expires_at, 'sk') +
            ', Naposledy: ' + fmtDate(m.last_used_at, 'sk'),
          'Accepted: ' + fmtDate(m.accepted_at, 'en') + ', Valid until: ' + fmtDate(m.access_expires_at, 'en') +
            ', Last used: ' + fmtDate(m.last_used_at, 'en'));
        row.appendChild(times);
        var actions = document.createElement('span');
        actions.className = 'members-actions';
        if (m.status === 'sent' || m.status === 'accepted' || m.status === 'access_expired') {
          // #1217: the owner switches the viewer's own AI connector on or off
          // (the same checkbox as in the invitation, explained by the same note)
          var aiLabel = document.createElement('label');
          aiLabel.className = 'check';
          var aiBox = document.createElement('input');
          aiBox.type = 'checkbox';
          aiBox.checked = !!m.allow_ai_connector;
          aiBox.setAttribute('aria-describedby', 'member-ai-note');
          aiBox.setAttribute('data-change',
            'toggleMemberAi|' + String(m.id) + '|' + (m.allow_ai_connector ? '0' : '1') + '|@this');
          aiLabel.appendChild(aiBox);
          aiLabel.appendChild(setI18n(document.createElement('span'), 'AI asistent povolený', 'AI assistant allowed'));
          actions.appendChild(aiLabel);
        }
        if (m.status === 'accepted' || m.status === 'access_expired') {
          // #1219: an accepted access lasts 12 months; the owner renews it
          var renewBtn = document.createElement('button');
          renewBtn.type = 'button';
          renewBtn.className = 'btn';
          renewBtn.setAttribute('data-action', 'renewMember|' + String(m.id) + '|@this');
          setI18n(renewBtn, 'Predĺžiť o 12 mesiacov', 'Renew for 12 months');
          actions.appendChild(renewBtn);
        }
        if (m.status === 'sent' || m.status === 'expired') {
          var resendBtn = document.createElement('button');
          resendBtn.type = 'button';
          resendBtn.className = 'btn';
          resendBtn.setAttribute('data-action', 'resendMember|' + String(m.id) + '|@this');
          setI18n(resendBtn, 'Poslať znova', 'Resend');
          actions.appendChild(resendBtn);
        }
        if (m.status !== 'revoked') {
          var revokeBtn = document.createElement('button');
          revokeBtn.type = 'button';
          revokeBtn.className = 'btn';
          revokeBtn.setAttribute('data-armable', '');
          revokeBtn.setAttribute('data-action', 'revokeMember|' + String(m.id) + '|@this');
          setI18n(revokeBtn, 'Zrušiť prístup', 'Remove access');
          actions.appendChild(revokeBtn);
        }
        row.appendChild(actions);
        list.appendChild(row);
      });
      card.hidden = false;
    }

    async function loadMembers() {
      if (!document.getElementById('members-card')) return;
      if (isAdminMode || (!DEMO && !currentPatientId)) { hideMembersCard(); return; }
      try {
        renderMembers(await apiFetch('/api/members'));
      } catch (e) {
        hideMembersCard();
      }
      await loadPublicLinks();  // #1173 slice B: inside the same card
    }

    function memberError(data) {
      var t = MEMBER_ERROR_TEXT[(data && data.error) || ''];
      if (t) membersStatus(t[0], t[1]);
      else membersStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
    }

    async function postMembers(path, payload) {
      payload.patient_id = currentPatientId;
      var resp = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (resp.status === 401) { logout(); return null; }
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      return { ok: resp.ok, data: data };
    }

    async function inviteMember() {
      if (isAdminMode || !currentPatientId) return;
      var input = document.getElementById('member-email');
      var langSel = document.getElementById('member-lang');
      var aiBox = document.getElementById('member-ai-connector');
      var email = input ? String(input.value || '').trim() : '';
      if (!email) { membersStatus('Zadajte e-mailovú adresu.', 'Enter an e-mail address.'); return; }
      membersStatus('', '');
      try {
        var res = await postMembers('/api/members/invite', {
          email: email, role: 'viewer', lang: langSel ? langSel.value : dashLang,
          allow_ai_connector: !!(aiBox && aiBox.checked)  // #1217: off unless ticked
        });
        if (!res) return;
        if (!res.ok) { memberError(res.data); return; }
        if (input) input.value = '';
        if (aiBox) aiBox.checked = false;
        // #1173: every invitation answers "queued" (the server sends the
        // e-mail now or as soon as it can); the panel never tells them apart
        membersStatus('Pozvánka odišla. Povedzte mu, že mu od nás príde e-mail.',
          'Invitation sent. Tell them an e-mail from us is on its way.');
        await loadMembers();
      } catch (e) {
        memberError(null);
      }
    }

    async function resendMember(id, btn) {
      if (isAdminMode || !currentPatientId) return;
      if (btn) btn.disabled = true;
      membersStatus('', '');
      try {
        var langSel = document.getElementById('member-lang');
        var res = await postMembers('/api/members/resend', {
          member_id: parseInt(id, 10), lang: langSel ? langSel.value : dashLang
        });
        if (!res) return;
        if (!res.ok) { memberError(res.data); return; }
        membersStatus('Pozvánka je odoslaná znova.', 'The invitation is sent again.');
        await loadMembers();
      } catch (e) {
        memberError(null);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function toggleMemberAi(id, on, btn) {
      // #1217: allow / forbid the viewer's own AI connector (owner only)
      if (isAdminMode || !currentPatientId) return;
      if (btn) btn.disabled = true;
      membersStatus('', '');
      try {
        var allowed = String(on) === '1';
        var res = await postMembers('/api/members/ai-connector', {
          member_id: parseInt(id, 10), allowed: allowed
        });
        if (!res) return;
        if (!res.ok) { if (btn) btn.checked = !allowed; memberError(res.data); return; }
        if (allowed) membersStatus('AI asistent tejto osoby je povolený.', 'This person’s AI assistant is allowed.');
        else membersStatus('AI asistent tejto osoby je vypnutý.', 'This person’s AI assistant is turned off.');
        await loadMembers();
      } catch (e) {
        if (btn) btn.checked = String(on) !== '1';
        memberError(null);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function renewMember(id, btn) {
      // #1219: another 12 months of an accepted access (owner only)
      if (isAdminMode || !currentPatientId) return;
      if (btn) btn.disabled = true;
      membersStatus('', '');
      try {
        var res = await postMembers('/api/members/renew', { member_id: parseInt(id, 10) });
        if (!res) return;
        if (!res.ok) { memberError(res.data); return; }
        membersStatus('Prístup je predĺžený o 12 mesiacov.', 'The access is renewed for 12 months.');
        await loadMembers();
      } catch (e) {
        memberError(null);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function revokeMember(id, btn) {
      if (isAdminMode || !currentPatientId) return;
      var key = currentPatientId + ':' + id;
      if (membersArmed !== key) {
        membersArmed = key;
        armButton(btn);
        membersStatus('Prístup skončí hneď.', 'Access ends at once.');
        setTimeout(function () {
          if (membersArmed !== key) return;
          membersArmed = null;
          disarmButton(btn, 'Zrušiť prístup', 'Remove access');
          membersStatus('', '');
        }, 6000);
        return;
      }
      membersArmed = null;
      if (btn) { btn.classList.remove('armed'); btn.disabled = true; }
      membersStatus('', '');
      try {
        var res = await postMembers('/api/members/revoke', { member_id: parseInt(id, 10) });
        if (!res) return;
        if (!res.ok) { memberError(res.data); return; }
        membersStatus('Prístup je zrušený.', 'The access is revoked.');
        await loadMembers();
      } catch (e) {
        memberError(null);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // ── #1173: sharing offers for the signed-in account (explicit decision) ──
    // A sign-in never accepts by itself: the invited account accepts or
    // declines here (armed second click). The patient's name is shown so the
    // person knows what they accept; the inviter only as "a caregiver".
    var offersArmed = null;

    function offersStatus(sk, en) {
      var el = document.getElementById('offers-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function renderOffers(data) {
      var card = document.getElementById('offers-card');
      var list = document.getElementById('offers-list');
      if (!card || !list) return;
      var items = (data && data.invitations) || [];
      clearEl(list);
      if (!items.length) { card.hidden = true; return; }
      items.forEach(function (inv) {
        var row = document.createElement('div');
        row.className = 'members-row';
        var who = document.createElement('span');
        who.className = 'members-email-cell';
        who.textContent = inv.patient_name || '–';
        row.appendChild(who);
        var st = document.createElement('span');
        st.className = 'members-state';
        setI18n(st, 'Opatrovateľ ponúka prístup len na čítanie, do ' + fmtDate(inv.expires_at, 'sk'),
          'A caregiver offers read-only access, until ' + fmtDate(inv.expires_at, 'en'));
        row.appendChild(st);
        var actions = document.createElement('span');
        actions.className = 'members-actions';
        [['accept', 'Prijať', 'Accept'], ['decline', 'Odmietnuť', 'Decline']].forEach(function (a) {
          var btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'btn';
          btn.setAttribute('data-action', 'decideOffer|' + String(inv.id) + '|' + a[0] + '|@this');
          btn.setAttribute('data-armable', '');
          setI18n(btn, a[1], a[2]);
          actions.appendChild(btn);
        });
        row.appendChild(actions);
        list.appendChild(row);
      });
      card.hidden = false;
    }

    async function loadOffers() {
      if (!document.getElementById('offers-card')) return;
      try {
        renderOffers(await apiFetch('/api/invitations'));
      } catch (e) {
        renderOffers(null);
      }
    }

    async function decideOffer(id, action, btn) {
      var key = id + ':' + action;
      if (offersArmed !== key) {
        offersArmed = key;
        armButton(btn);
        setTimeout(function () {
          if (offersArmed !== key) return;
          offersArmed = null;
          disarmButton(btn, action === 'accept' ? 'Prijať' : 'Odmietnuť', action === 'accept' ? 'Accept' : 'Decline');
        }, 6000);
        return;
      }
      offersArmed = null;
      if (btn) btn.disabled = true;
      offersStatus('', '');
      try {
        var resp = await fetch('/api/invitations/' + (action === 'accept' ? 'accept' : 'decline'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ member_id: parseInt(id, 10) })
        });
        if (resp.status === 401) { logout(); return; }
        if (resp.status === 409) {
          // #1219: the acceptance binds the access to this Google account; a
          // session from before that binding must sign in again first
          var err409 = null;
          try { err409 = await resp.json(); } catch (e) { err409 = null; }
          if (err409 && err409.error === 'sign_in_again') {
            offersStatus('Odhláste sa a prihláste sa znova cez Google, potom pozvánku prijmite.',
              'Sign out and sign in with Google again, then accept the invitation.');
            return;
          }
        }
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        if (action === 'accept') {
          offersStatus('Prístup je prijatý. Pacienta nájdete v zozname pacientov.',
            'Access accepted. You will find the patient in the patient list.');
          var before = sharedPatientIds;
          await loadPatients();
          // open what was just accepted (the page may still say "no patient")
          var added = Array.from(sharedPatientIds).filter(function (pid) { return !before.has(pid); })[0];
          if (added) {
            document.getElementById('patient-select').value = added;
            switchPatient(added);
            return;
          }
        } else {
          offersStatus('Odmietnuté.', 'Declined.');
        }
        await loadOffers();
      } catch (e) {
        offersStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // ── #1173 slice B: public read-only links (owner only, inside the card) ──
    var linksArmed = null;
    var newLinkUrl = '';
    var LINK_STATUS_TEXT = {
      active: ['Platný', 'Active'],
      expired: ['Vypršal', 'Expired'],
      revoked: ['Zrušený', 'Revoked']
    };
    var LINK_ERROR_TEXT = {
      invalid_expiry: ['Vyberte platnosť 7, 30 alebo 90 dní.', 'Choose 7, 30 or 90 days.'],
      not_renewable: ['Zrušený alebo vypršaný odkaz sa nedá predĺžiť; vytvorte nový.', 'A revoked or expired link cannot be renewed; create a new one.'],
      invalid_label: ['Označenie môže mať najviac 40 znakov.', 'The label can have at most 40 characters.'],
      too_many_links: ['Priveľa platných odkazov; najprv niektorý zrušte.', 'Too many active links; revoke one first.'],
      daily_limit: ['Dnes ste vytvorili priveľa odkazov. Skúste to zajtra.', 'You created too many links today. Try again tomorrow.']
    };

    function hideLinksBlock() {
      var block = document.getElementById('links-block');
      if (block) block.hidden = true;
    }

    function renderPublicLinks(data) {
      var block = document.getElementById('links-block');
      var list = document.getElementById('links-list');
      if (!block || !list) return;
      if (!data || !data.enabled || isAdminMode) { hideLinksBlock(); return; }
      clearEl(list);
      (data.links || []).forEach(function (l) {
        var row = document.createElement('div');
        row.className = 'members-row';
        var name = document.createElement('span');
        name.className = 'members-email-cell';
        setI18n(name, l.label || '–', demoEn(l.label || '–'));
        row.appendChild(name);
        var st = document.createElement('span');
        st.className = 'members-state';
        var label = LINK_STATUS_TEXT[l.status] || [String(l.status || ''), String(l.status || '')];
        var until = dayBoth(l.expires_at);
        setI18n(st, label[0] + ', do ' + until[0], label[1] + ', until ' + until[1]);
        row.appendChild(st);
        var times = document.createElement('span');
        times.className = 'members-times';
        setI18n(times,
          'Otvorený: ' + String(l.view_count || 0) + '×, Naposledy: ' + fmtDate(l.last_used_at, 'sk'),
          'Opened: ' + String(l.view_count || 0) + '×, Last: ' + fmtDate(l.last_used_at, 'en'));
        row.appendChild(times);
        var actions = document.createElement('span');
        actions.className = 'members-actions';
        if (l.status === 'active') {
          var renew = document.createElement('button');
          renew.type = 'button';
          renew.className = 'btn';
          renew.setAttribute('data-action', 'renewPublicLink|' + String(l.id) + '|@this');
          setI18n(renew, 'Predĺžiť na 90 dní', 'Renew for 90 days');
          actions.appendChild(renew);
          var btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'btn';
          btn.setAttribute('data-action', 'revokePublicLink|' + String(l.id) + '|@this');
          btn.setAttribute('data-armable', '');
          setI18n(btn, 'Zrušiť odkaz', 'Revoke link');
          actions.appendChild(btn);
        }
        row.appendChild(actions);
        list.appendChild(row);
      });
      block.hidden = false;
    }

    async function loadPublicLinks() {
      if (!document.getElementById('links-block')) return;
      if (isAdminMode || (!DEMO && !currentPatientId)) { hideLinksBlock(); return; }
      try {
        renderPublicLinks(await apiFetch('/api/public-links'));
      } catch (e) {
        hideLinksBlock();
      }
    }

    async function createPublicLink() {
      if (isAdminMode || !currentPatientId) return;
      var sel = document.getElementById('link-expiry');
      var labelEl = document.getElementById('link-label');
      membersStatus('', '');
      try {
        var res = await postMembers('/api/public-links/create', {
          expiry_days: parseInt(sel ? sel.value : '7', 10),
          label: labelEl ? String(labelEl.value || '').trim() : ''
        });
        if (!res) return;
        if (!res.ok) {
          var e = LINK_ERROR_TEXT[(res.data && res.data.error) || ''];
          if (e) membersStatus(e[0], e[1]);
          else membersStatus('Odkaz sa nepodarilo vytvoriť.', 'The link could not be created.');
          return;
        }
        newLinkUrl = (res.data && res.data.url) || '';
        var box = document.getElementById('link-new');
        var urlEl = document.getElementById('link-new-url');
        var note = document.getElementById('link-new-note');
        if (urlEl) urlEl.textContent = newLinkUrl;
        if (box) box.hidden = !newLinkUrl;
        if (note) note.hidden = !newLinkUrl;
        if (labelEl) labelEl.value = '';
        await loadPublicLinks();
      } catch (e) {
        membersStatus('Odkaz sa nepodarilo vytvoriť.', 'The link could not be created.');
      }
    }

    function copyPublicLink() {
      if (!newLinkUrl || !navigator.clipboard) return;
      navigator.clipboard.writeText(newLinkUrl).then(function () {
        membersStatus('Odkaz je skopírovaný.', 'The link is copied.');
      }, function () {});
    }

    // #1220: a live link is renewed to 90 days from now (never longer)
    async function renewPublicLink(id, btn) {
      if (isAdminMode || !currentPatientId) return;
      if (btn) btn.disabled = true;
      try {
        var res = await postMembers('/api/public-links/renew', { link_id: parseInt(id, 10), expiry_days: 90 });
        if (!res) return;
        if (!res.ok) {
          var e = LINK_ERROR_TEXT[(res.data && res.data.error) || ''];
          if (e) membersStatus(e[0], e[1]);
          else membersStatus('Odkaz sa nepodarilo predĺžiť.', 'The link could not be renewed.');
          return;
        }
        membersStatus('Odkaz je predĺžený.', 'The link is renewed.');
        await loadPublicLinks();
      } catch (e) {
        membersStatus('Odkaz sa nepodarilo predĺžiť.', 'The link could not be renewed.');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function revokePublicLink(id, btn) {
      if (isAdminMode || !currentPatientId) return;
      var key = currentPatientId + ':' + id;
      if (linksArmed !== key) {
        linksArmed = key;
        armButton(btn);
        membersStatus('Odkaz prestane platiť hneď.', 'The link stops at once.');
        setTimeout(function () {
          if (linksArmed !== key) return;
          linksArmed = null;
          disarmButton(btn, 'Zrušiť odkaz', 'Revoke link');
          membersStatus('', '');
        }, 6000);
        return;
      }
      linksArmed = null;
      if (btn) { btn.classList.remove('armed'); btn.disabled = true; }
      try {
        var res = await postMembers('/api/public-links/revoke', { link_id: parseInt(id, 10) });
        if (!res) return;
        if (!res.ok) { membersStatus('Odkaz sa nepodarilo zrušiť.', 'The link could not be revoked.'); return; }
        membersStatus('Odkaz je zrušený.', 'The link is revoked.');
        await loadPublicLinks();
      } catch (e) {
        membersStatus('Odkaz sa nepodarilo zrušiť.', 'The link could not be revoked.');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    // ── #1386: apps and keys (builder keys + legacy onco_ tokens, owner only) ──
    var keysArmed = null;
    var newBuilderKey = '';
    var KEY_STATUS_TEXT = {
      active: ['Platný', 'Active'],
      expired: ['Vypršal', 'Expired'],
      revoked: ['Zrušený', 'Revoked']
    };
    var KEY_ERROR_TEXT = {
      invalid_expiry: ['Vyberte platnosť 7, 30 alebo 90 dní.', 'Choose 7, 30 or 90 days.'],
      invalid_scope: ['Kľúč môže byť len na čítanie.', 'A key can only be read-only.'],
      invalid_label: ['Označenie môže mať najviac 40 znakov.', 'The label can have at most 40 characters.'],
      too_many_keys: ['Priveľa platných kľúčov; najprv niektorý zrušte.', 'Too many active keys; revoke one first.'],
      daily_limit: ['Dnes ste vytvorili priveľa kľúčov. Skúste to zajtra.', 'You created too many keys today. Try again tomorrow.'],
      builder_keys_unavailable: ['Kľúče sú teraz vypnuté.', 'Keys are switched off right now.']
    };

    function keysStatus(sk, en) {
      var el = document.getElementById('keys-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function hideKeysCard() {
      var card = document.getElementById('keys-card');
      if (card) card.hidden = true;
    }

    function keyRevokeButton(action, id) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn';
      btn.setAttribute('data-action', action + '|' + String(id) + '|@this');
      btn.setAttribute('data-armable', '');
      setI18n(btn, 'Zrušiť prístup', 'Remove access');
      return btn;
    }

    function renderBuilderKeys(data) {
      var card = document.getElementById('keys-card');
      var list = document.getElementById('keys-list');
      var legacyBlock = document.getElementById('legacy-tokens-block');
      var legacyList = document.getElementById('legacy-tokens-list');
      if (!card || !list) return;
      if (!data || !data.enabled || isAdminMode || isSharedMode) { hideKeysCard(); return; }
      clearEl(list);
      var keys = data.keys || [];
      setRowCount('keys-card', keys.filter(function (k) { return k.status === 'active'; }).length);
      if (!keys.length) {
        var empty = document.createElement('p');
        empty.className = 'members-empty';
        setI18n(empty, 'Zatiaľ žiadny kľúč.', 'No key yet.');
        list.appendChild(empty);
      }
      keys.forEach(function (k) {
        var row = document.createElement('div');
        row.className = 'members-row';
        var name = document.createElement('span');
        name.className = 'members-email-cell';
        setI18n(name, (k.label || '–') + ', ' + String(k.key_id || ''), demoEn(k.label || '–') + ', ' + String(k.key_id || ''));
        row.appendChild(name);
        var st = document.createElement('span');
        st.className = 'members-state';
        var label = KEY_STATUS_TEXT[k.status] || [String(k.status || ''), String(k.status || '')];
        var until = dayBoth(k.expires_at);
        setI18n(st, label[0] + ', len na čítanie, do ' + until[0], label[1] + ', read-only, until ' + until[1]);
        row.appendChild(st);
        var times = document.createElement('span');
        times.className = 'members-times';
        setI18n(times,
          'Vytvorený: ' + fmtDate(k.created_at, 'sk') + ', Naposledy: ' + fmtDate(k.last_used_at, 'sk'),
          'Created: ' + fmtDate(k.created_at, 'en') + ', Last used: ' + fmtDate(k.last_used_at, 'en'));
        row.appendChild(times);
        var actions = document.createElement('span');
        actions.className = 'members-actions';
        if (k.status === 'active') actions.appendChild(keyRevokeButton('revokeBuilderKey', k.key_id));
        row.appendChild(actions);
        list.appendChild(row);
      });
      var legacy = data.legacy_tokens || [];
      if (legacyBlock && legacyList) {
        clearEl(legacyList);
        legacy.forEach(function (t) {
          var row = document.createElement('div');
          row.className = 'members-row';
          var name = document.createElement('span');
          name.className = 'members-email-cell';
          setI18n(name, t.label || 'Token bez označenia', t.label || 'Token without a label');
          row.appendChild(name);
          var st = document.createElement('span');
          st.className = 'members-state';
          var lab = KEY_STATUS_TEXT[t.status] || [String(t.status || ''), String(t.status || '')];
          setI18n(st, lab[0] + ', bez platnosti, vytvorený ' + fmtDate(t.created_at, 'sk'),
            lab[1] + ', no expiry, created ' + fmtDate(t.created_at, 'en'));
          row.appendChild(st);
          var actions = document.createElement('span');
          actions.className = 'members-actions';
          if (t.status === 'active') actions.appendChild(keyRevokeButton('revokeLegacyToken', t.id));
          row.appendChild(actions);
          legacyList.appendChild(row);
        });
        legacyBlock.hidden = !legacy.length;
      }
      card.hidden = false;
    }

    async function loadBuilderKeys() {
      if (!document.getElementById('keys-card')) return;
      if (isAdminMode || isSharedMode || (!DEMO && !currentPatientId)) { hideKeysCard(); return; }
      try {
        renderBuilderKeys(await apiFetch('/api/builder-keys'));
      } catch (e) {
        hideKeysCard();
      }
    }

    async function postKeys(path, payload) {
      payload.patient_id = currentPatientId;
      var resp = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (resp.status === 401) { logout(); return null; }
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      return { ok: resp.ok, data: data };
    }

    async function createBuilderKey() {
      if (isAdminMode || !currentPatientId) return;
      var sel = document.getElementById('key-expiry');
      var labelEl = document.getElementById('key-label');
      keysStatus('', '');
      try {
        var res = await postKeys('/api/builder-keys/create', {
          scope: 'read',
          expiry_days: parseInt(sel ? sel.value : '30', 10),
          label: labelEl ? String(labelEl.value || '').trim() : ''
        });
        if (!res) return;
        if (!res.ok) {
          var e = KEY_ERROR_TEXT[(res.data && res.data.error) || ''];
          if (e) keysStatus(e[0], e[1]);
          else keysStatus('Kľúč sa nepodarilo vytvoriť.', 'The key could not be created.');
          return;
        }
        newBuilderKey = (res.data && res.data.key) || '';
        var box = document.getElementById('key-new');
        var valEl = document.getElementById('key-new-value');
        var note = document.getElementById('key-new-note');
        if (valEl) valEl.textContent = newBuilderKey;
        if (box) box.hidden = !newBuilderKey;
        if (note) note.hidden = !newBuilderKey;
        if (labelEl) labelEl.value = '';
        await loadBuilderKeys();
      } catch (e) {
        keysStatus('Kľúč sa nepodarilo vytvoriť.', 'The key could not be created.');
      }
    }

    function copyBuilderKey() {
      if (!newBuilderKey || !navigator.clipboard) return;
      navigator.clipboard.writeText(newBuilderKey).then(function () {
        keysStatus('Kľúč je skopírovaný.', 'The key is copied.');
      }, function () {});
    }

    async function revokeKeyLike(kind, id, btn) {
      if (isAdminMode || !currentPatientId) return;
      var armKey = currentPatientId + ':' + kind + ':' + id;
      if (keysArmed !== armKey) {
        keysArmed = armKey;
        armButton(btn);
        keysStatus('Prestane platiť hneď.', 'Stops at once.');
        setTimeout(function () {
          if (keysArmed !== armKey) return;
          keysArmed = null;
          disarmButton(btn, 'Zrušiť prístup', 'Remove access');
          keysStatus('', '');
        }, 6000);
        return;
      }
      keysArmed = null;
      if (btn) { btn.classList.remove('armed'); btn.disabled = true; }
      try {
        var res = kind === 'legacy'
          ? await postKeys('/api/builder-keys/revoke-legacy', { token_id: parseInt(id, 10) })
          : await postKeys('/api/builder-keys/revoke', { key_id: String(id) });
        if (!res) return;
        if (!res.ok) { keysStatus('Nepodarilo sa to zrušiť.', 'That could not be revoked.'); return; }
        keysStatus('Zrušené.', 'Revoked.');
        await loadBuilderKeys();
      } catch (e) {
        keysStatus('Nepodarilo sa to zrušiť.', 'That could not be revoked.');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function revokeBuilderKey(id, btn) { await revokeKeyLike('key', id, btn); }

    async function revokeLegacyToken(id, btn) { await revokeKeyLike('legacy', id, btn); }

    // ── Connected assistants (#1562, backend #1557) ──
    // The MCP OAuth grants of the signed-in ACCOUNT (not of a patient): loaded
    // once per page (and again after a revoke), hidden in an admin's read-only
    // view and for a viewer. Revoke and "sign out all" use the armed second
    // click; the server answers the same 404 for an unknown or foreign grant.
    var assistantsData = null;
    var assistantsLoaded = false;
    var assistantsArmed = null;
    var ASSISTANT_KIND_TEXT = {
      claude: ['Claude (claude.ai)', 'Claude (claude.ai)'],
      chatgpt: ['ChatGPT', 'ChatGPT'],
      loopback: ['Aplikácia na vašom počítači', 'An app on your computer'],
      other: ['Iná aplikácia', 'Another app']
    };
    var ASSISTANT_ERROR_TEXT = {
      not_found: ['Tento asistent už nie je pripojený.', 'This assistant is no longer connected.'],
      session_required: ['Prihláste sa znova.', 'Please sign in again.'],
      'bad origin': ['Požiadavka neprišla z tejto stránky. Obnovte stránku.', 'The request did not come from this page. Reload the page.'],
      invalid_json: ['Nepodarilo sa to odoslať. Skúste to znova.', 'That could not be sent. Try again.'],
      body_too_large: ['Nepodarilo sa to odoslať. Skúste to znova.', 'That could not be sent. Try again.']
    };

    function assistantsStatus(sk, en) {
      var el = document.getElementById('assistants-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function assistantsError(code) {
      var e = ASSISTANT_ERROR_TEXT[code || ''];
      if (e) assistantsStatus(e[0], e[1]);
      else assistantsStatus('Nepodarilo sa to odpojiť.', 'That could not be disconnected.');
    }

    function hideAssistantsCard() {
      var card = document.getElementById('assistants-card');
      if (card) card.hidden = true;
    }

    // The revoke button keeps one width in both states (data-armable), so a
    // second click aimed where the first one landed still hits it; a re-render
    // while armed (the page refresh) keeps the armed state on the new button.
    var ASSISTANT_REVOKE_REST = ['Zrušiť prístup', 'Remove access'];
    var ASSISTANT_ARM_MS = 6000;  // the same window as every other armed button

    function assistantRevokeButton(grantId) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn';
      var key = 'one:' + String(grantId);
      btn.setAttribute('data-arm-key', key);
      btn.setAttribute('data-armable', '');
      btn.setAttribute('data-action', 'revokeAssistant|' + String(grantId) + '|@this');
      setI18n(btn, ASSISTANT_REVOKE_REST[0], ASSISTANT_REVOKE_REST[1]);
      if (assistantsArmed === key) armButton(btn);
      return btn;
    }

    /** "Last used" in words: a time, "not yet", or "unknown" for a grant
     *  connected before last use was tracked (the server says so). */
    function assistantLastUsed(g) {
      if (g.last_used_at) return timeBoth(g.last_used_at);
      if (g.last_used_known === false) {
        return ['neznáme (pripojený pred začiatkom sledovania)', 'unknown (connected before tracking started)'];
      }
      return ['zatiaľ nie', 'not yet'];
    }

    function renderConnectedAssistants(data) {
      var card = document.getElementById('assistants-card');
      var list = document.getElementById('assistants-list');
      var allRow = document.getElementById('assistants-all-row');
      if (!card || !list) return;
      if (!data || isAdminMode || isSharedMode) { hideAssistantsCard(); return; }
      clearEl(list);
      var grants = data.grants || [];
      setRowCount('assistants-card', grants.length);
      var orphanNote = document.getElementById('assistants-orphan-note');
      if (orphanNote) orphanNote.hidden = !grants.length;
      var nameNote = document.getElementById('assistants-name-note');
      if (nameNote) nameNote.hidden = !grants.some(function (g) { return g.client_name; });
      if (!grants.length) {
        var empty = document.createElement('p');
        empty.className = 'members-empty';
        setI18n(empty, 'Žiadny asistent nie je pripojený. Pripojíte ho tlačidlom „Pripojiť AI asistenta“.',
          'No assistant is connected. Connect one with the "Connect AI assistant" button.');
        list.appendChild(empty);
      }
      grants.forEach(function (g) {
        var row = document.createElement('div');
        row.className = 'members-row assistant-row';
        var mark = document.createElement('span');
        mark.className = 'state-mark ready';
        mark.setAttribute('aria-hidden', 'true');
        row.appendChild(mark);
        var kind = document.createElement('span');
        kind.className = 'members-email-cell assistant-kind';
        var k = ASSISTANT_KIND_TEXT[g.client_kind] || ASSISTANT_KIND_TEXT.other;
        setI18n(kind, k[0], k[1]);
        row.appendChild(kind);
        if (g.client_name) {
          var name = document.createElement('span');
          name.className = 'members-state assistant-name';
          setI18n(name, '„' + String(g.client_name) + '“ (názov zadala aplikácia)', '“' + demoEn(g.client_name) + '” (supplied by the app)');
          row.appendChild(name);
        }
        // The state is said in words ("Connected: <day>"), the dot only repeats it.
        var times = document.createElement('span');
        times.className = 'members-times';
        var when = timeBoth(g.connected_at);
        var used = assistantLastUsed(g);
        setI18n(times,
          'Pripojený: ' + when[0] + ', Naposledy použitý: ' + used[0],
          'Connected: ' + when[1] + ', Last used: ' + used[1]);
        row.appendChild(times);
        var actions = document.createElement('span');
        actions.className = 'members-actions';
        if (g.grant_id) actions.appendChild(assistantRevokeButton(g.grant_id));
        row.appendChild(actions);
        list.appendChild(row);
      });
      if (allRow) allRow.hidden = grants.length < 2;
      card.hidden = false;
    }

    async function loadConnectedAssistants(force) {
      if (!document.getElementById('assistants-card')) return;
      if (isAdminMode || isSharedMode) { hideAssistantsCard(); return; }
      if (assistantsLoaded && !force) { renderConnectedAssistants(assistantsData); return; }
      try {
        assistantsData = await apiFetch('/api/connected-assistants');
        assistantsLoaded = true;
        renderConnectedAssistants(assistantsData);
      } catch (e) {
        hideAssistantsCard();
      }
    }

    async function postAssistants(path, payload) {
      var resp = await fetch(path, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload || {})
      });
      if (resp.status === 401) { logout(); return null; }
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      return { ok: resp.ok, data: data };
    }

    /** Arm on the first click, act on the second (within ASSISTANT_ARM_MS).
     *  The disarm finds the button again by its arm key, so a list re-rendered
     *  meanwhile is disarmed too. */
    var assistantsArmTimer = null;
    function armAssistants(armKey, btn, restSk, restEn) {
      if (assistantsArmed === armKey) {
        assistantsArmed = null;
        if (assistantsArmTimer) { clearTimeout(assistantsArmTimer); assistantsArmTimer = null; }
        return true;
      }
      if (assistantsArmed) disarmAssistant(assistantsArmed);
      assistantsArmed = armKey;
      if (btn) { btn.setAttribute('data-arm-key', armKey); armButton(btn); }
      if (armKey === 'all') {
        assistantsStatus('Odpojí všetkých asistentov naraz.', 'This disconnects every assistant at once.');
      } else {
        assistantsStatus('Po druhom kliknutí asistent prestane fungovať hneď.', 'A second click stops this assistant at once.');
      }
      if (assistantsArmTimer) clearTimeout(assistantsArmTimer);
      assistantsArmTimer = setTimeout(function () {
        assistantsArmTimer = null;
        if (assistantsArmed !== armKey) return;
        disarmAssistant(armKey, restSk, restEn);
      }, ASSISTANT_ARM_MS);
      return false;
    }

    function disarmAssistant(armKey, restSk, restEn) {
      if (assistantsArmed === armKey) assistantsArmed = null;
      assistantsStatus('', '');
      var card = document.getElementById('assistants-card');
      if (!card) return;
      var btns = card.querySelectorAll('[data-arm-key]');
      for (var i = 0; i < btns.length; i++) {
        if (btns[i].getAttribute('data-arm-key') !== armKey) continue;
        btns[i].classList.remove('armed');
        if (armKey === 'all') setI18n(btns[i], 'Zrušiť prístup všetkým', 'Remove access for all');
        else setI18n(btns[i], restSk || ASSISTANT_REVOKE_REST[0], restEn || ASSISTANT_REVOKE_REST[1]);
      }
    }

    async function revokeAssistant(grantId, btn) {
      if (isAdminMode || isSharedMode || !grantId) return;
      if (!armAssistants('one:' + grantId, btn,
        ASSISTANT_REVOKE_REST[0], ASSISTANT_REVOKE_REST[1])) return;
      if (btn) { btn.classList.remove('armed'); btn.disabled = true; }
      assistantsStatus('', '');
      try {
        var res = await postAssistants('/api/connected-assistants/revoke', { grant_id: String(grantId) });
        if (!res) return;
        if (!res.ok) { assistantsError(res.data && res.data.error); }
        else assistantsStatus('Asistent je odpojený.', 'The assistant is disconnected.');
        await loadConnectedAssistants(true);
      } catch (e) {
        assistantsError('');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function revokeAllAssistants(btn) {
      if (isAdminMode || isSharedMode) return;
      if (!armAssistants('all', btn,
        'Zrušiť prístup všetkým', 'Remove access for all')) return;
      if (btn) { btn.classList.remove('armed'); btn.disabled = true; }
      assistantsStatus('', '');
      try {
        var res = await postAssistants('/api/connected-assistants/revoke-all', {});
        if (!res) return;
        if (!res.ok) { assistantsError(res.data && res.data.error); }
        else assistantsStatus('Všetci asistenti sú odpojení.', 'All assistants are disconnected.');
        await loadConnectedAssistants(true);
      } catch (e) {
        assistantsError('');
      } finally {
        if (btn) { btn.disabled = false; setI18n(btn, 'Zrušiť prístup všetkým', 'Remove access for all'); }
      }
    }


    // ── Waiting for your confirmation (#1562) ───────────────────────────
    // GET /api/health-facts/pending: health facts an AI assistant saved from a
    // conversation that wait for the owner's decision (404 while the health
    // facts switch is off or the account is not listed: the card stays
    // hidden). Confirm, correct (value / unit / date) or dismiss ONE item per
    // request (POST /api/health-facts/confirm); each decision first asks for a
    // fresh Google sign-in (the same Google Identity Services library and
    // client id as the sign-in): its credential is sent once as id_token.
    // The session's own address goes to Google as login_hint; a refusal is an
    // alert next to the item (role="alert"), kept until the next action.
    var hfData = null;
    var hfOff = false;          // the route answered 404: the feature is off for this account
    var hfStepUpRequest = null; // the one decision waiting for its Google credential
    var hfClientId = null;
    var hfEditing = null;       // statement_id whose correction form is open
    var hfAlert = null;         // {statement_id, sk, en}: the refusal shown until the next action
    var hfDoneNote = false;     // a decision was just saved: the card stays to say so, even when empty
    var hfShownFor = null;      // the patient the alert / saved note belong to

    var HF_KIND_TEXT = {
      lab_result: ['Laboratórny výsledok', 'Lab result'],
      vital_sign: ['Meranie', 'Measurement'],
      biomarker: ['Biomarker', 'Biomarker'],
      diagnosis: ['Diagnóza', 'Diagnosis'],
      medication: ['Liek', 'Medication'],
      allergy: ['Alergia', 'Allergy'],
      symptom: ['Príznak', 'Symptom'],
      procedure: ['Výkon', 'Procedure'],
      vaccination: ['Očkovanie', 'Vaccination'],
      visit: ['Návšteva', 'Visit'],
      sick_leave: ['Práceneschopnosť (PN)', 'Sick leave'],
      benefit_decision: ['Rozhodnutie o dávke', 'Benefit decision'],
      disability_assessment: ['Posudok o invalidite', 'Disability assessment'],
      insurance: ['Poistenie', 'Insurance'],
      admin_other: ['Iná úradná vec', 'Other administrative matter']
    };
    var HF_ADMIN_ACTION_TEXT = {  // #1674
      started: ['začiatok', 'started'], extended: ['predĺženie', 'extended'],
      ended: ['koniec', 'ended'], decided: ['rozhodnutie', 'decided']
    };
    var HF_CLIENT_TEXT = {
      claude: ['Claude', 'Claude'],
      chatgpt: ['ChatGPT', 'ChatGPT'],
      loopback: ['aplikácia na počítači', 'app on this computer'],
      bearer: ['token', 'token'],
      stdio: ['lokálne', 'local'],
      other: ['iný asistent', 'another assistant']
    };
    var HF_FLAG_TEXT = {
      unit_inferred: ['jednotku doplnil model, nepovedali ste ju', 'unit added by the model, not said'],
      differs_from_document: ['líši sa od hodnoty v dokumente', 'differs from the value in a document'],
      date_resolved_by_assistant: ['dátum určil asistent', 'date worked out by the assistant'],
      no_date: ['bez dátumu', 'no date']
    };
    var HF_ERROR_TEXT = {
      step_up_other_account: ['Prihlásili ste sa iným účtom Google. Skúste to znova a vyberte účet, ktorým ste prihlásení v Zdravomate.', 'You signed in with another Google account. Try again and choose the account you are signed in to Oncofiles with.'],
      step_up_required: ['Overenie cez Google neprešlo. Nič sa neuložilo. Skúste to znova.', 'The Google check did not pass. Nothing was saved. Try again.'],
      step_up_unavailable: ['Google teraz nevieme overiť. Skúste to o chvíľu.', 'Google cannot be checked right now. Try again in a moment.'],
      conflict: ['Položka sa medzitým zmenila. Zoznam je obnovený.', 'The item changed meanwhile. The list is refreshed.'],
      already_decided: ['O tejto položke už je rozhodnuté.', 'This item is already decided.'],
      not_found: ['Táto položka už nečaká na potvrdenie.', 'This item is no longer waiting.'],
      read_only: ['Túto zmenu môže urobiť len opatrovateľ pacienta.', 'Only the patient\'s caregiver can make this change.'],
      unit_missing: ['Zadajte jednotku, ktorú pozná slovník (napr. g/L).', 'Enter a unit the vocabulary knows (e.g. g/L).'],
      implausible_value: ['Táto hodnota nie je pre tento údaj možná.', 'This value is not possible for this item.'],
      several_values: ['Zadajte jedno číslo.', 'Enter one number.'],
      value_not_in_quote: ['Zadajte hodnotu ako číslo.', 'Enter the value as a number.'],
      date_ambiguous: ['Dátum zadajte ako RRRR-MM-DD alebo RRRR-MM (nie v budúcnosti).', 'Enter the date as YYYY-MM-DD or YYYY-MM (not in the future).'],
      invalid_period: ['Dátumy zadajte ako RRRR-MM-DD. Začiatok nesmie byť po konci.', 'Enter the dates as YYYY-MM-DD. The start cannot be after the end.'],
      invalid_item: ['Takto to uložiť nejde. Skontrolujte hodnotu, jednotku a dátum.', 'That cannot be saved. Check the value, unit and date.']
    };
    var HF_CONFIRMED_LABEL = ['povedané v rozhovore, potvrdené vami', 'said in a conversation, confirmed by you'];
    var HF_CONFIRMED_DOC_LABEL = ['prečítané z dokumentu, potvrdené vami', 'read from a document, confirmed by you'];

    function hfStatus(sk, en) {
      var el = document.getElementById('hf-confirm-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    /** A refusal the person must see: an alert in the item's own row (the
     *  card-level alert when the item is no longer listed), kept until the
     *  next action. textContent only. */
    function hfShowAlert(statementId, sk, en) {
      hfAlert = sk ? { statement_id: statementId || '', sk: sk, en: en } : null;
      hfRenderAlert();
    }

    function hfRenderAlert() {
      var list = document.getElementById('hf-confirm-list');
      var fallback = document.getElementById('hf-confirm-alert');
      var row = null;
      var rows = (list && list.children) || [];
      for (var i = 0; i < rows.length; i++) {
        var kids = rows[i].children || [];
        for (var j = kids.length - 1; j >= 0; j--) {
          if (kids[j].className === 'hf-alert') rows[i].removeChild(kids[j]);
        }
        if (hfAlert && hfAlert.statement_id && rows[i].getAttribute('data-statement') === hfAlert.statement_id) row = rows[i];
      }
      if (fallback) { fallback.hidden = true; fallback.textContent = ''; }
      if (!hfAlert) return;
      if (row) {
        var p = document.createElement('p');
        p.className = 'hf-alert';
        p.setAttribute('role', 'alert');
        row.appendChild(setI18n(p, hfAlert.sk, hfAlert.en));
      } else if (fallback) {
        setI18n(fallback, hfAlert.sk, hfAlert.en);
        fallback.hidden = false;
      }
    }

    function hfError(code, statementId) {
      var e = HF_ERROR_TEXT[code || ''] || ['Nepodarilo sa to uložiť.', 'That could not be saved.'];
      hfShowAlert(statementId, e[0], e[1]);
    }

    /** The one refusal with its own words: Google returned another account.
     *  The address is the session's own (from the step-up answer). */
    function hfOtherAccountText(account) {
      var a = String(account || '');
      if (!a) {
        return ['Prihlásili ste sa iným účtom Google. Potvrdenie platí len z účtu, ktorým ste prihlásení v Zdravomate. Skúste to znova a vyberte tento účet.',
                'You signed in with another Google account. The confirmation only counts from the account you are signed in to Oncofiles with. Try again and choose that account.'];
      }
      return ['Prihlásili ste sa iným účtom Google. Potvrdenie platí len z účtu ' + a + '. Skúste to znova a vyberte tento účet.',
              'You signed in with another Google account. The confirmation only counts from the account ' + a + '. Try again and choose that account.'];
    }

    function hideHealthFactsCard() {
      var card = document.getElementById('hf-confirm-card');
      if (card) card.hidden = true;
      cancelHfStepUp();
    }

    function hfValueText(v, unit, cmp, text) {
      if (text) return String(text);
      if (v === null || v === undefined) return '–';
      return (cmp || '') + String(v) + (unit ? ' ' + unit : '');
    }

    /** What an administrative event says (#1674): what happened, since when,
     *  until when. A date nobody said is named as unknown. [sk, en] */
    function hfAdminText(a) {
      var act = HF_ADMIN_ACTION_TEXT[a.action] || [a.action || '', a.action || ''];
      return [0, 1].map(function (i) {
        var from = a.valid_from ? dayBoth(a.valid_from)[i] : '';
        var until = a.valid_until ? dayBoth(a.valid_until)[i] : '';
        // the day it happened, unless it is one of the two dates below
        var on = a.event_date && a.event_date !== a.valid_from && a.event_date !== a.valid_until
          ? ' ' + dayBoth(a.event_date)[i] : '';
        var parts = [act[i] + on];
        if (from) parts.push((i ? 'from ' : 'od ') + from);
        else if (a.action === 'started') parts.push(i ? 'start date unknown' : 'začiatok nepoznáme');
        if (until) parts.push((i ? 'until ' : 'do ') + until);
        if (a.issued_by) parts.push((i ? 'issued by ' : 'vystavil/a ') + a.issued_by);
        return parts.join(', ');
      });
    }

    /** The periods of a kind in plain words, e.g. "od 5. 4. 2031 do 19. 4. 2031". [sk, en] */
    function hfPeriodsText(periods) {
      return [0, 1].map(function (i) {
        return (periods || []).map(function (p) {
          var from = p.valid_from ? (i ? 'from ' : 'od ') + dayBoth(p.valid_from)[i] : (i ? 'start unknown' : 'začiatok nepoznáme');
          var until = p.valid_until ? (i ? 'until ' : 'do ') + dayBoth(p.valid_until)[i] : (i ? 'end unknown' : 'koniec nepoznáme');
          return from + (p.valid_from && p.valid_until ? ' ' : ', ') + until;
        }).join('; ');
      });
    }

    /** An event read from a document (#1674): the printed words, what would
     *  change in the record when it contradicts it, and every document. */
    function hfDocumentLines(row, doc) {
      function line(cls, sk, en) {
        var el = document.createElement('span');
        el.className = cls;
        row.appendChild(setI18n(el, sk, en));
        return el;
      }
      if (doc.evidence) line('members-times hf-conflict', 'V dokumente: „' + doc.evidence + '“', 'In the document: “' + doc.evidence + '”');
      if (doc.changes_record) {
        var before = hfPeriodsText(doc.changes_record.before);
        var after = hfPeriodsText(doc.changes_record.after);
        line('hf-flag', 'nesedí so záznamom', 'does not match the record');
        line('members-times hf-conflict',
          'V zázname je teraz: ' + before[0] + '. Po potvrdení bude: ' + after[0] + '.',
          'The record now says: ' + before[1] + '. After you confirm: ' + after[1] + '.');
      }
      var links = document.createElement('span');  // no i18n of its own: it only holds buttons
      links.className = 'members-actions';
      row.appendChild(links);
      (doc.sources || []).forEach(function (s) {
        links.appendChild(hfButton(
          ['Otvoriť dokument' + (s.page ? ' (s. ' + s.page + ')' : ''),
           'Open the document' + (s.page ? ' (p. ' + s.page + ')' : '')],
          'openDocById|' + String(s.document_id)));
      });
    }

    function hfButton(label, action) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn';
      btn.setAttribute('data-action', action);
      setI18n(btn, label[0], label[1]);
      return btn;
    }

    function hfCorrectionForm(it) {
      var form = document.createElement('div');
      form.className = 'hf-correct-form';
      function field(id, sk, en, value, placeholder) {
        var lab = document.createElement('label');
        lab.className = 'hf-field';
        var span = document.createElement('span');
        setI18n(span, sk, en);
        var input = document.createElement('input');
        input.type = 'text';
        input.id = id;
        input.value = value || '';
        if (placeholder) input.placeholder = placeholder;
        input.autocomplete = 'off';
        lab.appendChild(span);
        lab.appendChild(input);
        form.appendChild(lab);
      }
      if (it.admin) {
        field('hf-c-valid_from', 'Platí od', 'Valid from', it.admin.valid_from, 'RRRR-MM-DD');
        field('hf-c-valid_until', 'Platí do', 'Valid until', it.admin.valid_until, 'RRRR-MM-DD');
        form.appendChild(hfFormActions(it));
        return form;
      }
      var numeric = it.value_num !== null && it.value_num !== undefined;
      field('hf-c-value', 'Hodnota', 'Value', numeric ? String(it.value_num) : (it.value_text || ''), '');
      if (it.code) field('hf-c-unit', 'Jednotka', 'Unit', it.unit || '', '');
      field('hf-c-date', 'Dátum', 'Date', it.date ? String(it.date).slice(0, 10) : '', 'RRRR-MM-DD');
      form.appendChild(hfFormActions(it));
      return form;
    }

    function hfFormActions(it) {
      var row = document.createElement('div');
      row.className = 'members-actions';
      row.appendChild(hfButton(['Uložiť opravu', 'Save correction'], 'saveHealthFactCorrection|' + it.statement_id));
      row.appendChild(hfButton(['Zrušiť', 'Cancel'], 'closeHealthFactCorrection'));
      return row;
    }

    function renderHealthFactsCard(data) {
      var card = document.getElementById('hf-confirm-card');
      var list = document.getElementById('hf-confirm-list');
      var more = document.getElementById('hf-confirm-more');
      if (!card || !list) return;
      var items = (data && data.items) || [];
      var total = items.length + (Number(data && data.omitted) || 0);
      var countEl = document.getElementById('hf-confirm-count');
      if (countEl) countEl.textContent = total ? '(' + total + ')' : '';
      // Empty right after a saved decision: the card stays to say so (hfDoneNote).
      if (!data || isAdminMode || isSharedMode || (!items.length && !hfDoneNote && !hfAlert)) { hideHealthFactsCard(); return; }
      clearEl(list);
      items.forEach(function (it) {
        var row = document.createElement('div');
        row.className = 'members-row hf-row';
        row.setAttribute('data-statement', String(it.statement_id));
        var mark = document.createElement('span');
        mark.className = 'state-mark progress';  // a hollow ring: not verified yet (the words say it)
        mark.setAttribute('aria-hidden', 'true');
        row.appendChild(mark);
        var name = document.createElement('span');
        name.className = 'members-email-cell hf-name';
        var kind = HF_KIND_TEXT[it.kind] || [it.kind || '', it.kind || ''];
        if (it.label) setI18n(name, it.label.sk || it.code, it.label.en || it.code);
        else if (it.name_as_said) setI18n(name, String(it.name_as_said), String(it.name_as_said));
        else setI18n(name, kind[0], kind[1]);
        row.appendChild(name);
        var value = document.createElement('span');
        value.className = 'members-state hf-value';
        var v = hfValueText(it.value_num, it.unit, it.value_comparator, it.value_text);
        var when = dayBoth(it.date);
        if (it.admin) {
          var said = hfAdminText(it.admin);
          setI18n(value, said[0], said[1]);
        } else setI18n(value, v + ', ' + when[0], v + ', ' + when[1]);
        row.appendChild(value);
        var src = document.createElement('span');
        src.className = 'members-times';
        var client = HF_CLIENT_TEXT[it.client_kind] || HF_CLIENT_TEXT.other;
        var day = dayBoth(it.saved_day);
        if (it.document) setI18n(src, 'Prečítané z dokumentu, neoverené, ' + day[0], 'Read from a document, not verified, ' + day[1]);
        else setI18n(src,
          (it.admin ? 'Povedané' : kind[0] + ', povedané') + ' v rozhovore, neoverené, uložil ' + client[0] + ' ' + day[0],
          (it.admin ? 'Said' : kind[1] + ', said') + ' in a conversation, not verified, saved by ' + client[1] + ' ' + day[1]);
        row.appendChild(src);
        (it.flags || []).forEach(function (f) {
          var t = HF_FLAG_TEXT[f];
          if (!t) return;
          var flag = document.createElement('span');
          flag.className = 'hf-flag';
          setI18n(flag, t[0], t[1]);
          row.appendChild(flag);
        });
        if (it.conflict) {
          var c = it.conflict;
          var pv = hfValueText(c.value_num, c.unit, c.value_comparator, c.value_text);
          var conflict = document.createElement('span');
          conflict.className = 'members-times hf-conflict';
          var lead = document.createElement('span');
          setI18n(lead, 'V dokumente: ' + pv + ' ', 'In a document: ' + pv + ' ');
          conflict.appendChild(lead);
          if (c.document_id) {
            var open = document.createElement('button');
            open.type = 'button';
            open.className = 'btn';
            open.setAttribute('data-action', 'openDocById|' + String(c.document_id));
            setI18n(open, 'Otvoriť dokument' + (c.page ? ' (s. ' + c.page + ')' : ''),
              'Open the document' + (c.page ? ' (p. ' + c.page + ')' : ''));
            conflict.appendChild(open);
          }
          row.appendChild(conflict);
        }
        if (it.document) hfDocumentLines(row, it.document);
        var actions = document.createElement('span');
        actions.className = 'members-actions';
        actions.appendChild(hfButton(['Potvrdiť', 'Confirm'], 'confirmHealthFact|' + it.statement_id));
        actions.appendChild(hfButton(['Opraviť', 'Correct'], 'openHealthFactCorrection|' + it.statement_id));
        actions.appendChild(hfButton(['Zamietnuť', 'Dismiss'], 'dismissHealthFact|' + it.statement_id));
        row.appendChild(actions);
        if (hfEditing === it.statement_id) row.appendChild(hfCorrectionForm(it));
        list.appendChild(row);
      });
      if (more) {
        if (data.omitted) {
          setI18n(more, 'Ďalšie položky: ' + data.omitted + '. Zobrazia sa, keď rozhodnete o týchto.',
            'More items: ' + data.omitted + '. They show once you decide on these.');
          more.hidden = false;
        } else more.hidden = true;
      }
      hfRenderAlert();
      card.hidden = false;
    }

    async function loadHealthFactsCard() {
      if (!document.getElementById('hf-confirm-card')) return;
      if (hfOff || isAdminMode || isSharedMode || (!DEMO && !currentPatientId)) { hideHealthFactsCard(); return; }
      if (hfShownFor !== currentPatientId) {  // another patient: nothing of the last one stays
        hfShownFor = currentPatientId; hfAlert = null; hfDoneNote = false; hfStatus('', '');
      }
      try {
        hfData = await apiFetch('/api/health-facts/pending');
        renderHealthFactsCard(hfData);
      } catch (e) {
        if (e && e.status === 404) hfOff = true;
        hfData = null;
        hideHealthFactsCard();
      }
    }

    // ── Assistant rules to confirm ────────────────────────────────────────
    // GET /api/agent-rules: {rules, proposed}. A rule an assistant wrote
    // through MCP is only proposed; the caregiver confirms or dismisses it
    // here (POST /api/agent-rules/decide with expected_version, second click).
    var rulesData = null;
    var rulesArmed = null;
    var RULE_LABELS = { confirm: ['Potvrdiť pravidlo', 'Confirm rule'], dismiss: ['Zamietnuť pravidlo', 'Dismiss rule'] };

    function rulesStatus(sk, en) {
      var el = document.getElementById('rules-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function hideRulesCard() {
      var card = document.getElementById('rules-card');
      if (card) card.hidden = true;
    }

    function renderRulesCard(data) {
      var card = document.getElementById('rules-card');
      var list = document.getElementById('rules-list');
      if (!card || !list) return;
      var items = (data && data.proposed) || [];
      var countEl = document.getElementById('rules-count');
      if (countEl) countEl.textContent = items.length ? '(' + items.length + ')' : '';
      var status = document.getElementById('rules-status');
      var said = status && !status.hidden;  // right after a decision the card stays to say so
      if (!data || isAdminMode || isSharedMode || (!items.length && !said)) { hideRulesCard(); return; }
      clearEl(list);
      items.forEach(function (it) {
        var row = document.createElement('div');
        row.className = 'members-row';
        var mark = document.createElement('span');
        mark.className = 'state-mark progress';  // a hollow ring: not in force yet (the words say it)
        mark.setAttribute('aria-hidden', 'true');
        row.appendChild(mark);
        var name = document.createElement('span');
        name.className = 'members-email-cell';
        name.textContent = [it.section, it.title].filter(Boolean).join(' · ') || '–';
        row.appendChild(name);
        var when = dayBoth(String(it.updated_at || '').slice(0, 10));
        var src = document.createElement('span');
        src.className = 'members-times';
        setI18n(src, 'Zapísal asistent ' + when[0] + ', neplatí', 'Written by an assistant ' + when[1] + ', not in force');
        row.appendChild(src);
        var text = document.createElement('p');
        text.className = 'rule-text';
        text.textContent = String(it.text || '');
        row.appendChild(text);
        var actions = document.createElement('span');
        actions.className = 'members-actions';
        actions.appendChild(hfButton(RULE_LABELS.confirm, 'confirmAgentRule|' + String(it.id) + '|@this'));
        actions.appendChild(hfButton(RULE_LABELS.dismiss, 'dismissAgentRule|' + String(it.id) + '|@this'));
        row.appendChild(actions);
        list.appendChild(row);
      });
      card.hidden = false;
    }

    async function loadRulesCard() {
      if (!document.getElementById('rules-card')) return;
      if (isAdminMode || isSharedMode || (!DEMO && !currentPatientId)) { rulesData = null; hideRulesCard(); return; }
      try {
        rulesData = await apiFetch('/api/agent-rules');
        renderRulesCard(rulesData);
      } catch (e) {
        rulesData = null;
        hideRulesCard();
      }
    }

    async function decideAgentRule(action, id, btn) {
      if (isAdminMode || isSharedMode || !currentPatientId) return;
      var rule = ((rulesData && rulesData.proposed) || []).filter(function (r) { return String(r.id) === String(id); })[0];
      if (!rule) return;
      var key = currentPatientId + ':' + action + ':' + String(rule.id);
      var label = RULE_LABELS[action];
      if (rulesArmed !== key) {
        rulesArmed = key;
        armButton(btn);
        if (action === 'confirm') rulesStatus('Po potvrdení bude pravidlo platiť pre každého asistenta pripojeného k tomuto záznamu.', 'Once confirmed, the rule is in force for every assistant connected to this record.');
        else rulesStatus('Zamietnuté pravidlo sa odloží do archívu a nebude platiť.', 'A dismissed rule goes to the archive and is not in force.');
        setTimeout(function () {
          if (rulesArmed !== key) return;
          rulesArmed = null;
          disarmButton(btn, label[0], label[1]);
          rulesStatus('', '');
        }, 6000);
        return;
      }
      rulesArmed = null;
      if (btn) { btn.classList.remove('armed'); btn.disabled = true; }
      try {
        var resp = await fetch('/api/agent-rules/decide', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patient_id: currentPatientId, rule_id: rule.id, expected_version: rule.version, action: action })
        });
        if (resp.status === 401) { logout(); return; }
        if (resp.status === 409) rulesStatus('Pravidlo sa medzitým zmenilo; zobrazuje sa aktuálne znenie.', 'The rule changed in the meantime; the current wording is shown.');
        else if (!resp.ok) rulesStatus('Nepodarilo sa to uložiť. Skúste to znova.', 'That could not be saved. Try again.');
        else if (action === 'confirm') rulesStatus('Pravidlo je potvrdené a platí.', 'The rule is confirmed and in force.');
        else rulesStatus('Pravidlo je zamietnuté.', 'The rule is dismissed.');
      } catch (e) {
        rulesStatus('Nepodarilo sa to uložiť. Skúste to znova.', 'That could not be saved. Try again.');
      } finally {
        if (btn) btn.disabled = false;
      }
      await loadRulesCard();
      // the result line goes after a while, and an empty card with it
      setTimeout(function () {
        if (rulesArmed) return;
        rulesStatus('', '');
        renderRulesCard(rulesData);
      }, 8000);
    }

    function confirmAgentRule(id, btn) { return decideAgentRule('confirm', id, btn); }
    function dismissAgentRule(id, btn) { return decideAgentRule('dismiss', id, btn); }

    function hfItem(statementId) {
      var items = (hfData && hfData.items) || [];
      for (var i = 0; i < items.length; i++) if (items[i].statement_id === statementId) return items[i];
      return null;
    }

    function openHealthFactCorrection(statementId) {
      if (isAdminMode || isSharedMode) return;
      hfEditing = statementId;
      renderHealthFactsCard(hfData);
    }

    function closeHealthFactCorrection() {
      hfEditing = null;
      renderHealthFactsCard(hfData);
    }

    function confirmHealthFact(statementId) { hfAsk(statementId, 'confirm', null); }
    function dismissHealthFact(statementId) { hfAsk(statementId, 'dismiss', null); }

    function saveHealthFactCorrection(statementId) {
      var corrections = {};
      var item = hfItem(statementId);
      var admin = !!(item && item.admin);
      (admin ? ['valid_from', 'valid_until'] : ['value', 'unit', 'date']).forEach(function (k) {
        var el = document.getElementById('hf-c-' + k);
        if (el && el.value.trim()) corrections[k] = el.value.trim();
      });
      if (admin && !corrections.valid_from && !corrections.valid_until) {
        hfShowAlert(statementId, 'Zadajte aspoň jeden dátum.', 'Enter at least one date.');
        return;
      }
      if (!admin && !corrections.value && !corrections.date) {
        hfShowAlert(statementId, 'Zadajte opravenú hodnotu alebo dátum.', 'Enter the corrected value or date.');
        return;
      }
      hfAsk(statementId, 'correct', corrections);
    }

    var hfStepUpTimer = null;
    var HF_ACTION_TEXT = {
      confirm: ['Potvrdiť', 'Confirm'],
      correct: ['Opraviť na', 'Correct to'],
      dismiss: ['Zamietnuť', 'Dismiss']
    };

    /** What the person is about to authorise, in plain words (textContent only). */
    function hfDecisionText(it, action, corrections) {
      var name = it.label ? [it.label.sk || it.code, it.label.en || it.code]
        : (it.name_as_said ? [String(it.name_as_said), String(it.name_as_said)]
          : (HF_KIND_TEXT[it.kind] || [it.kind || '', it.kind || '']));
      var a = HF_ACTION_TEXT[action] || [action, action];
      if (it.admin) {
        var now = hfAdminText(it.admin);
        if (action !== 'correct' || !corrections) {
          return [a[0] + ': ' + name[0] + ', ' + now[0], a[1] + ': ' + name[1] + ', ' + now[1]];
        }
        var fixed = hfAdminText({
          action: it.admin.action, event_date: it.admin.event_date,
          valid_from: corrections.valid_from || it.admin.valid_from,
          valid_until: corrections.valid_until || it.admin.valid_until
        });
        return [name[0] + ' (' + now[0] + '): ' + a[0] + ' ' + fixed[0],
                name[1] + ' (' + now[1] + '): ' + a[1] + ' ' + fixed[1]];
      }
      var value = hfValueText(it.value_num, it.unit, it.value_comparator, it.value_text);
      var said = dayBoth(it.date).map(function (d) { return value + ', ' + d; });
      if (action === 'correct' && corrections) {
        var v = corrections.value ? corrections.value + (corrections.unit ? ' ' + corrections.unit : '') : '';
        var d = corrections.date ? dayBoth(corrections.date) : ['', ''];
        var what = d.map(function (day) { return [v, day].filter(function (x) { return x; }).join(', '); });
        return [name[0] + ' (' + said[0] + '): ' + a[0] + ' ' + what[0],
                name[1] + ' (' + said[1] + '): ' + a[1] + ' ' + what[1]];
      }
      return [a[0] + ': ' + name[0] + ' ' + said[0], a[1] + ': ' + name[1] + ' ' + said[1]];
    }

    /** Check the one decision on the server (a bad correction is refused here,
     *  before any Google window), get its nonce, then ask Google for a fresh
     *  credential bound to it. One decision at a time. */
    async function hfAsk(statementId, action, corrections) {
      if (isAdminMode || isSharedMode || !currentPatientId) return;
      if (hfStepUpRequest) {
        hfShowAlert(statementId, 'Najprv dokončite alebo zrušte rozpracované potvrdenie.',
          'Finish or cancel the decision you started first.');
        return;
      }
      var it = hfItem(statementId);
      if (!it) return;
      hfStatus('', '');
      hfDoneNote = false;
      hfShowAlert('', '', '');
      var req = {
        statement_id: statementId, action: action, expected_version: it.version,
        patient_id: currentPatientId
      };
      if (corrections) req.corrections = corrections;
      hfStepUpRequest = req;
      try {
        var resp = await fetch('/api/health-facts/step-up', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(req)
        });
        var data = null;
        try { data = await resp.json(); } catch (e) { data = null; }
        if (resp.status === 401 && data && data.error === 'unauthorized') { hfStepUpRequest = null; logout(); return; }
        if (!resp.ok || !data || !data.nonce) {
          hfStepUpRequest = null;
          hfError(data && data.error, statementId);
          if (resp.status === 409) await loadHealthFactsCard();
          return;
        }
        if (hfStepUpRequest !== req) return;  // cancelled meanwhile
        req.nonce = String(data.nonce);
        req.account = typeof data.account === 'string' ? data.account : '';  // the caller's own address
        await hfShowStepUp(req, hfDecisionText(it, action, corrections), Number(data.expires_in) || 300);
      } catch (e) {
        hfStepUpRequest = null;
        hfError('', statementId);
      }
    }

    function hfStepUpAlert(sk, en) {
      var el = document.getElementById('hf-stepup-alert');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; el.removeAttribute('data-sk'); el.removeAttribute('data-en'); return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    async function hfShowStepUp(req, what, expiresIn) {
      var box = document.getElementById('hf-stepup');
      var host = document.getElementById('hf-stepup-button');
      var whatEl = document.getElementById('hf-stepup-what');
      if (!box || !host) { hfStepUpRequest = null; return; }
      clearEl(host);
      if (whatEl) setI18n(whatEl, what[0], what[1]);
      box.hidden = false;
      try {
        if (!hfClientId) {
          var r = await fetch('/dashboard/config', { credentials: 'same-origin' });
          var cfg = await r.json();
          hfClientId = cfg.client_id || null;
        }
      } catch (e) { hfClientId = null; }
      if (!hfClientId || typeof google === 'undefined' || !google.accounts) {
        cancelHfStepUp();
        hfShowAlert(req.statement_id, 'Prihlásenie cez Google sa nenačítalo. Obnovte stránku.', 'Google sign-in did not load. Reload the page.');
        return;
      }
      // A new credential minted when the person clicks this button, carrying the
      // server's nonce for exactly this decision (never the sign-in's one).
      // login_hint = the session's own address, so Google offers that account
      // and not another one signed in to this browser.
      var gisConfig = {
        client_id: hfClientId,
        callback: hfStepUpCredential,
        nonce: req.nonce,
        ux_mode: 'popup',
        auto_select: false
      };
      if (req.account) gisConfig.login_hint = req.account;
      google.accounts.id.initialize(gisConfig);
      // The button speaks the page's language (not the browser's or the Google account's).
      google.accounts.id.renderButton(host, {
        theme: 'outline', size: 'medium', text: 'continue_with', shape: 'rectangular',
        locale: dashLang === 'sk' ? 'sk' : 'en'
      });
      if (hfStepUpTimer) clearTimeout(hfStepUpTimer);
      hfStepUpTimer = setTimeout(function () {
        if (hfStepUpRequest !== req) return;
        cancelHfStepUp();
        hfShowAlert(req.statement_id, 'Čas na potvrdenie vypršal. Skúste to znova.', 'The time to confirm ran out. Try again.');
      }, Math.max(10, expiresIn - 15) * 1000);
    }

    function hfHideStepUp() {
      var box = document.getElementById('hf-stepup');
      if (box) box.hidden = true;
      hfStepUpAlert('', '');
      var host = document.getElementById('hf-stepup-button');
      if (host) clearEl(host);
      var whatEl = document.getElementById('hf-stepup-what');
      if (whatEl) { whatEl.textContent = ''; whatEl.removeAttribute('data-sk'); whatEl.removeAttribute('data-en'); }
      if (hfStepUpTimer) { clearTimeout(hfStepUpTimer); hfStepUpTimer = null; }
    }

    function cancelHfStepUp() {
      hfStepUpRequest = null;
      hfHideStepUp();
    }

    /** Google's answer. The box stays open (button disabled by req.sending)
     *  until the server answered: another account keeps it open for a retry. */
    function hfStepUpCredential(response) {
      var req = hfStepUpRequest;
      if (!req || !req.nonce || req.sending || !response || !response.credential) return;
      if (req.patient_id !== currentPatientId) { cancelHfStepUp(); return; }  // the patient changed meanwhile
      req.sending = true;
      hfStepUpAlert('', '');
      hfSend(req, response.credential);
    }

    async function hfSend(req, credential) {
      // The very decision the nonce was issued for (never the nonce itself).
      var payload = {
        patient_id: req.patient_id, statement_id: req.statement_id, action: req.action,
        expected_version: req.expected_version, id_token: credential
      };
      if (req.corrections) payload.corrections = req.corrections;
      try {
        var resp = await fetch('/api/health-facts/confirm', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        var data = null;
        try { data = await resp.json(); } catch (e) { data = null; }
        var code = data && data.error;
        if (resp.status === 401 && code === 'unauthorized') { cancelHfStepUp(); logout(); return; }
        if (resp.status === 401 && code === 'step_up_other_account' && hfStepUpRequest === req) {
          // Another Google account answered: nothing was saved and the nonce is
          // still good, so the box stays open for a new sign-in with the right one.
          req.sending = false;
          var other = hfOtherAccountText(req.account);
          hfStepUpAlert(other[0], other[1]);
          return;
        }
        if (hfStepUpRequest === req) cancelHfStepUp();
        if (!resp.ok) {
          if (code === 'step_up_other_account') {
            var t = hfOtherAccountText(req.account);
            hfShowAlert(req.statement_id, t[0], t[1]);
          } else hfError(code, req.statement_id);
        } else if (req.action === 'dismiss') {
          hfDoneNote = true;
          hfStatus('Zamietnuté: údaj sa v zázname nepoužije.', 'Dismissed: the value is not used in the record.');
        } else {
          hfDoneNote = true;
          var saved = (hfItem(req.statement_id) || {}).document ? HF_CONFIRMED_DOC_LABEL : HF_CONFIRMED_LABEL;
          hfStatus('Uložené: ' + saved[0] + '.', 'Saved: ' + saved[1] + '.');
        }
        if (resp.ok) hfEditing = null;
      } catch (e) {
        if (hfStepUpRequest === req) cancelHfStepUp();
        hfError('', req.statement_id);
      }
      await loadHealthFactsCard();
    }

    // #856 data rights: the export ZIP (caregiver, or an admin for the selected
    // patient; the one export button, in the docs toolbar) and the caregiver's
    // Drive disconnect (armed second click, no dialog).
    var disconnectArmed = null;

    function dataRightsStatus(sk, en) {
      var el = document.getElementById('data-rights-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    // The one export button (docs toolbar): progress on the button itself,
    // a failure in the error banner. The button label is restored afterwards.
    var EXPORT_LABEL_SK = 'Stiahnuť všetky údaje (ZIP)';
    var EXPORT_LABEL_EN = 'Download all data (ZIP)';

    function exportFailed(sk, en) {
      showError(dashLang === 'sk' ? sk : en);
    }

    async function downloadPatientExport() {
      if (DEMO || !currentPatientId) return;
      var btn = document.getElementById('patient-export-btn');
      if (btn) { btn.disabled = true; setI18n(btn, 'Pripravujem export…', 'Preparing the export…'); }
      try {
        var resp = await fetch('/api/patient-export?patient_id=' + encodeURIComponent(currentPatientId), {
          credentials: 'same-origin'
        });
        if (resp.status === 401) { logout(); return; }
        if (resp.status === 429) {
          exportFailed('Jeden export už prebieha. Skúste to o chvíľu znova.',
            'An export is already running. Try again in a moment.');
          return;
        }
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        var blob = await resp.blob();
        var url = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = url;
        a.download = 'oncofiles-export.zip';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      } catch (e) {
        exportFailed('Export sa nepodaril. Skúste to znova neskôr.',
          'The export failed. Try again later.');
      } finally {
        if (btn) { btn.disabled = false; setI18n(btn, EXPORT_LABEL_SK, EXPORT_LABEL_EN); }
      }
    }

    async function disconnectDrive() {
      if (DEMO || isAdminMode || !currentPatientId) return;
      var btn = document.getElementById('drive-disconnect-btn');
      if (disconnectArmed !== currentPatientId) {
        disconnectArmed = currentPatientId;
        armButton(btn);
        dataRightsStatus('Zdravomat stratí prístup k Drive.', 'Oncofiles loses access to Drive.');
        setTimeout(function () {
          if (disconnectArmed === null) return;
          disconnectArmed = null;
          disarmButton(btn, 'Odpojiť Google Drive', 'Disconnect Google Drive');
          dataRightsStatus('', '');
        }, 6000);
        return;
      }
      disconnectArmed = null;
      disarmButton(btn, 'Odpojiť Google Drive', 'Disconnect Google Drive');
      try {
        var resp = await fetch('/api/drive-disconnect', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patient_id: currentPatientId })
        });
        if (resp.status === 401) { logout(); return; }
        if (resp.status === 409) {
          dataRightsStatus('Práve prebieha spracovanie dokumentov. Skúste to o chvíľu znova.',
            'Documents are being processed right now. Try again in a while.');
          return;
        }
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        var data = await resp.json();
        if (data.status === 'not_connected') {
          dataRightsStatus('Google Drive nebol pripojený.', 'Google Drive was not connected.');
        } else if (data.google_revoke === 'failed' || data.google_revoke === 'skipped_shared_or_unknown') {
          dataRightsStatus('Drive je odpojený. Prístup aplikácie môžete skontrolovať aj v nastaveniach účtu Google (Zabezpečenie, aplikácie tretích strán).',
            'Drive is disconnected. You can also check the app’s access in your Google Account (Security, third-party apps).');
        } else {
          dataRightsStatus('Google Drive je odpojený. Súbory na Drive zostali bez zmeny.',
            'Google Drive is disconnected. Your Drive files are unchanged.');
        }
        refresh();
      } catch (e) {
        dataRightsStatus('Odpojenie sa nepodarilo. Skúste to znova neskôr.',
          'The disconnect failed. Try again later.');
      }
    }

    // #950 quarantine: attachments from other senders wait for the caregiver.
    // The caregiver sees sender, time, file names, types and sizes and decides
    // (approve files them like the caregiver's own mail; reject only marks
    // them). An admin's read-only view gets only a count. Built with
    // createElement/textContent only; demo data is invented.
    //
    // #976: each mail is one tile in the document list's tile style (#948:
    // list / grid switch, .doc-card tiles, .doc-thumb previews, the quick
    // look): previews of its files, sender, time, file count and types, the
    // first lines of the mail's text (full text on expand, always as plain
    // text: textContent, links are not clickable) and Approve / Reject on the
    // tile. Previews come from GET /api/inbound-quarantine/preview (caregiver
    // only, a re-encoded JPEG, never the file itself), asked for lazily, ONE
    // request at a time, kept for the page's lifetime; a file without a
    // preview keeps its flat file-type mark.

    var Q_VIEW_KEY = 'oncofiles_quarantine_view';
    var Q_MAX_SHOTS = 4;               // previews on one tile; the rest as "+N"
    var Q_BODY_SHORT = 160;            // about three lines on a phone
    var Q_PREVIEW_MAX_BYTES = 5 * 1024 * 1024;
    var quarantineView = readQuarantineView();
    var quarantineData = null;         // the last card answer
    var qPreviewCache = new Map();     // 'item:n:size' -> {src, src_en?} | null (no preview)
    var qPreviewWanted = [];           // thumb keys to ask for, in order
    var qPreviewLargeWanted = null;    // the one large preview the quick look waits for
    var qPreviewInFlight = null;
    var qPreviewBusy = false;
    var qPreviewGen = 0;               // bumped when the patient changes
    var qPreviewRetries = new Map();   // key -> 429 answers so far
    var Q_BUSY_RETRIES = 3;
    var qObserver = null;
    var qLook = null;                  // {itemId, n} while the quick look shows a quarantined file

    function readQuarantineView() {
      try { return localStorage.getItem(Q_VIEW_KEY) === 'grid' ? 'grid' : 'list'; }
      catch (e) { return 'list'; }
    }

    function setQuarantineView(view) {
      quarantineView = view === 'grid' ? 'grid' : 'list';
      try { localStorage.setItem(Q_VIEW_KEY, quarantineView); } catch (e) { /* no storage: this page only */ }
      if (quarantineData) renderQuarantine(quarantineData);
    }

    function updateQuarantineViewControls(show) {
      var sw = document.getElementById('quarantine-view-switch');
      if (sw) sw.hidden = !show;
      var grid = quarantineView === 'grid';
      [['q-view-btn-list', !grid], ['q-view-btn-grid', grid]].forEach(function (pair) {
        var btn = document.getElementById(pair[0]);
        if (!btn) return;
        btn.setAttribute('aria-pressed', pair[1] ? 'true' : 'false');
      });
    }

    function quarantineStatus(sk, en) {
      var el = document.getElementById('quarantine-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function hideQuarantineCard() {
      var card = document.getElementById('quarantine-card');
      if (card) card.hidden = true;
      quarantineData = null;
      if (qLook) closeQuickLook();
    }

    function quarantineSize(n) {
      n = Number(n) || 0;
      if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
      if (n >= 1024) return Math.max(1, Math.round(n / 1024)) + ' kB';
      return n + ' B';
    }


    /** The row shape typeMark() reads: only the file name decides the mark. */
    function qFileDoc(f) { return { filename: String((f && f.name) || '') }; }

    function qKey(itemId, n, size) { return String(itemId) + ':' + String(n) + ':' + size; }

    function resetQuarantinePreviews() {
      qPreviewGen += 1;
      qPreviewCache.clear();
      qPreviewWanted = [];
      qPreviewLargeWanted = null;
      if (qObserver) { qObserver.disconnect(); qObserver = null; }
    }

    /** One file's preview tile: a button that opens the quick look. */
    function buildQuarantineThumb(item, n, f) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'thumb-btn quarantine-thumb-btn';
      btn.setAttribute('aria-haspopup', 'dialog');
      btn.setAttribute('data-q-item', String(item.id));
      btn.setAttribute('data-q-n', String(n));
      btn.title = f.name || '';
      var label = document.createElement('span');
      label.className = 'sr-only';
      setI18n(label, 'Náhľad: ' + (f.name || '?'), 'Preview: ' + (f.name || '?'));
      var box = document.createElement('span');
      box.className = 'doc-thumb';
      box.setAttribute('data-q-key', qKey(item.id, n, 'thumb'));
      var entry = f.preview ? qPreviewCache.get(qKey(item.id, n, 'thumb')) : null;
      if (entry) {
        box.appendChild(thumbImg(entry, qFileDoc(f)));
        box.classList.add('has-img');
      } else {
        box.appendChild(typeMark(qFileDoc(f)));
        if (entry === undefined) observeQuarantineThumb(box);
      }
      btn.appendChild(box);
      btn.appendChild(label);
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        openQuarantineLook(item.id, n, btn);
      });
      return btn;
    }

    function observeQuarantineThumb(box) {
      var key = box.getAttribute('data-q-key');
      if (typeof IntersectionObserver === 'undefined') { wantQuarantinePreview(key); return; }
      if (!qObserver) {
        qObserver = new IntersectionObserver(function (entries, observer) {
          entries.forEach(function (en) {
            if (!en.isIntersecting) return;
            observer.unobserve(en.target);
            wantQuarantinePreview(en.target.getAttribute('data-q-key'));
          });
        }, { rootMargin: '320px 0px' });
      }
      qObserver.observe(box);
    }

    function wantQuarantinePreview(key) {
      if (!key || qPreviewCache.has(key) || qPreviewWanted.indexOf(key) !== -1 || qPreviewInFlight === key) return;
      qPreviewWanted.push(key);
      pumpQuarantinePreviews();
    }

    /** One preview: a re-encoded JPEG from the server, read as a data URL. */
    async function fetchQuarantinePreview(itemId, n, size) {
      var url = '/api/inbound-quarantine/preview?item_id=' + encodeURIComponent(itemId) +
        '&n=' + encodeURIComponent(n) + '&size=' + size;
      function ok(src) { return typeof src === 'string' && src.indexOf('data:image/') === 0; }
      if (DEMO) {
        var answer = await apiFetch(url);  // demoRoute: an invented drawing, or null
        return answer && ok(answer.src) && (answer.src_en == null || ok(answer.src_en)) ? answer : null;
      }
      if (!currentPatientId) return null;
      var resp = await fetch(url + '&patient_id=' + encodeURIComponent(currentPatientId), {
        credentials: 'same-origin'
      });
      if (resp.status === 401) { logout(); return null; }
      if (resp.status === 429) {
        // a render of this patient still runs (one per patient): ask again later
        var wait = parseInt(resp.headers.get('Retry-After') || '2', 10);
        return { busy: Math.min(Math.max(isFinite(wait) ? wait : 2, 1), 30) };
      }
      if (!resp.ok) return null;  // 415 no safe preview, 409 / 422 refused: the mark stays
      if ((resp.headers.get('Content-Type') || '').indexOf('image/jpeg') !== 0) return null;
      var blob = await resp.blob();
      if (!blob || blob.size > Q_PREVIEW_MAX_BYTES) return null;
      var src = await new Promise(function (resolve) {
        var reader = new FileReader();
        reader.onload = function () { resolve(reader.result); };
        reader.onerror = function () { resolve(null); };
        reader.readAsDataURL(new Blob([blob], { type: 'image/jpeg' }));
      });
      return typeof src === 'string' && src.indexOf('data:image/jpeg') === 0 ? { src: src } : null;
    }

    /** One request at a time: the quick look's large preview first, else the next thumb. */
    async function pumpQuarantinePreviews() {
      if (qPreviewBusy) return;
      var key = null;
      if (qPreviewLargeWanted !== null) { key = qPreviewLargeWanted; qPreviewLargeWanted = null; }
      else if (qPreviewWanted.length) key = qPreviewWanted.shift();
      if (key === null) return;
      if (qPreviewCache.has(key)) { pumpQuarantinePreviews(); return; }
      var parts = key.split(':');
      qPreviewBusy = true;
      qPreviewInFlight = key;
      var gen = qPreviewGen;
      var entry = null;
      try { entry = await fetchQuarantinePreview(parts[0], parts[1], parts[2]); }
      catch (e) { entry = null; }
      qPreviewBusy = false;
      qPreviewInFlight = null;
      if (entry && entry.busy) {
        // 429 preview_busy: not "no preview"; try the same key again after
        // Retry-After, at most Q_BUSY_RETRIES times, then keep the mark
        var tries = (qPreviewRetries.get(key) || 0) + 1;
        qPreviewRetries.set(key, tries);
        if (tries <= Q_BUSY_RETRIES && gen === qPreviewGen) {
          setTimeout(function () {
            if (gen !== qPreviewGen) return;
            if (parts[2] === 'large') { if (qPreviewLargeWanted === null) qPreviewLargeWanted = key; }
            else if (qPreviewWanted.indexOf(key) === -1) qPreviewWanted.unshift(key);
            pumpQuarantinePreviews();
          }, entry.busy * 1000);
          return;
        }
        entry = null;
      }
      if (gen === qPreviewGen) {
        qPreviewCache.set(key, entry);
        applyQuarantinePreview(key);
      }
      pumpQuarantinePreviews();
    }

    function applyQuarantinePreview(key) {
      var entry = qPreviewCache.get(key);
      var parts = key.split(':');
      var f = qFindFile(parts[0], parts[1]);
      if (entry && f && parts[2] === 'thumb') {
        document.querySelectorAll('.doc-thumb[data-q-key]').forEach(function (box) {
          if (box.getAttribute('data-q-key') !== key || box.querySelector('img')) return;
          clearEl(box);
          box.appendChild(thumbImg(entry, qFileDoc(f.file)));
          box.classList.add('has-img');
        });
      }
      if (qLook && String(qLook.itemId) === parts[0] && String(qLook.n) === parts[1]) showQuarantineLargePreview();
    }

    /** Every mail the card shows (pending first, then the trash), flat. */
    function qAllItems() {
      if (!quarantineData) return [];
      return (quarantineData.items || []).map(function (it) { return { item: it, trash: false }; })
        .concat((quarantineData.trash || []).map(function (it) { return { item: it, trash: true }; }));
    }

    function qFindFile(itemId, n) {
      var all = qAllItems();
      for (var i = 0; i < all.length; i++) {
        if (String(all[i].item.id) !== String(itemId)) continue;
        var f = (all[i].item.files || [])[Number(n)];
        return f ? { item: all[i].item, file: f, trash: all[i].trash } : null;
      }
      return null;
    }

    /** Every file of every mail, in card order: what Left / Right walk through. */
    function qFlatFiles() {
      var out = [];
      qAllItems().forEach(function (entry) {
        (entry.item.files || []).forEach(function (_f, n) { out.push({ itemId: entry.item.id, n: n }); });
      });
      return out;
    }

    /** The sender as received (code), or a neutral text when the address
     *  holds unusual characters (never a shortened address); an unknown
     *  sender's address is labelled as not verified. */
    function quarantineSenderNodes(item) {
      var nodes = [];
      if (item.sender_shown === false || !item.sender || item.sender === '?') {
        var hidden = document.createElement('span');
        hidden.className = 'quarantine-sender-hidden';
        setI18n(hidden, 'adresa nezobrazená (nezvyčajné znaky)', 'address not shown (unusual characters)');
        nodes.push(hidden);
      } else {
        var code = document.createElement('code');
        code.textContent = item.sender;
        nodes.push(code);
      }
      if (item.reason === 'unknown_sender') {
        var note = document.createElement('span');
        note.className = 'quarantine-unverified section-meta';
        setI18n(note, ', adresa neoverená', ', address not verified');
        nodes.push(note);
      }
      return nodes;
    }

    function quarantineWarning(item) {
      var warn = document.createElement('p');
      warn.className = 'quarantine-warn';
      var mark = document.createElement('span');
      mark.className = 'state-mark attention';
      mark.setAttribute('aria-hidden', 'true');
      warn.appendChild(mark);
      var wt = document.createElement('span');
      // infra review of #970: the From may be the caregiver's own address
      setI18n(wt, ' Správa sa tvári, že je od vás, ale váš poskytovateľ pošty ju nepodpísal. Schváľte ju, len ak ste ju naozaj poslali vy.',
        ' This mail claims to be from you, but it is not signed by your mail provider. Approve it only if you really sent it.');
      warn.appendChild(wt);
      return warn;
    }

    /** The mail's text as plain text (textContent): never HTML, links not clickable. */
    function quarantineBodyBlock(item, full) {
      var wrap = document.createElement('div');
      wrap.className = 'quarantine-body-wrap';
      var text = String(loc(item, 'body_text') || '');
      if (!text) {
        var none = document.createElement('span');
        none.className = 'quarantine-body-none';
        setI18n(none, 'Text e-mailu nie je uložený.', 'The text of the e-mail is not kept.');
        wrap.appendChild(none);
        return wrap;
      }
      var label = document.createElement('span');
      label.className = 'quarantine-body-label';
      setI18n(label, 'Text e-mailu', 'Text of the e-mail');
      wrap.appendChild(label);
      var box = document.createElement('div');
      box.className = 'quarantine-body' + (full ? ' is-open' : '');
      box.textContent = text;
      wrap.appendChild(box);
      // the button only when lines are cut off (three are shown)
      if (!full && (text.length > Q_BODY_SHORT || text.split('\n').length > 3)) {
        var more = document.createElement('button');
        more.type = 'button';
        more.className = 'text-link';
        more.setAttribute('aria-expanded', 'false');
        more.setAttribute('data-action', 'toggleQuarantineBody|@this');
        setI18n(more, 'Zobraziť celý text', 'Show the full text');
        wrap.appendChild(more);
      }
      return wrap;
    }

    function toggleQuarantineBody(btn) {
      var box = btn && btn.parentNode ? btn.parentNode.querySelector('.quarantine-body') : null;
      if (!box) return;
      var open = !box.classList.contains('is-open');
      box.classList.toggle('is-open', open);
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open) setI18n(btn, 'Skryť text', 'Hide the text');
      else setI18n(btn, 'Zobraziť celý text', 'Show the full text');
    }

    function quarantineActions(item, trash) {
      var actions = document.createElement('div');
      actions.className = 'inbound-actions quarantine-actions';
      function button(action, sk, en) {
        var b = document.createElement('button');
        b.type = 'button';
        b.className = 'btn';
        b.setAttribute('data-action', action + '|' + item.id + '|@this');
        setI18n(b, sk, en);
        actions.appendChild(b);
      }
      if (trash) {
        button('restoreQuarantine', 'Obnoviť', 'Restore');
      } else {
        button('approveQuarantine', 'Schváliť', 'Approve');
        button('rejectQuarantine', 'Odmietnuť', 'Reject');
      }
      return actions;
    }

    /** One mail: previews, sender, time, each file once, the first lines of
        its text and the decision. A divider between mails, no box (#1645). */
    function buildQuarantineMail(item, trash) {
      var li = document.createElement('li');
      li.className = 'quarantine-mail';
      li.setAttribute('data-q-item', String(item.id));
      var files = item.files || [];
      var shots = document.createElement('div');
      shots.className = 'quarantine-shots';
      files.slice(0, Q_MAX_SHOTS).forEach(function (f, n) { shots.appendChild(buildQuarantineThumb(item, n, f)); });
      if (files.length > Q_MAX_SHOTS) {
        var extra = document.createElement('span');
        extra.className = 'quarantine-more';
        extra.textContent = '+' + (files.length - Q_MAX_SHOTS);
        shots.appendChild(extra);
      }
      li.appendChild(shots);

      var main = document.createElement('div');
      main.className = 'quarantine-main';
      var head = document.createElement('p');
      head.className = 'quarantine-sender';
      quarantineSenderNodes(item).forEach(function (n) { head.appendChild(n); });
      main.appendChild(head);
      var meta = document.createElement('p');
      meta.className = 'section-meta';
      var when = timeBoth(item.received_at);
      if (trash) {
        var days = Number(item.days_left) || 0;
        when[0] += ', ' + (item.state === 'expired' ? 'vypršalo' : 'odmietnuté') + ', zostáva ' + skDays(days);
        when[1] += ', ' + (item.state === 'expired' ? 'expired' : 'rejected') + ', ' + days + (days === 1 ? ' day left' : ' days left');
      }
      main.appendChild(setI18n(meta, when[0], when[1]));
      if (item.reason === 'auth_failed') main.appendChild(quarantineWarning(item));
      main.appendChild(quarantineFiles(files));
      main.appendChild(quarantineBodyBlock(item, false));
      main.appendChild(quarantineActions(item, trash));
      li.appendChild(main);
      return li;
    }

    /** Name, type and size of each file. */
    function quarantineFiles(files) {
      var ul = document.createElement('ul');
      ul.className = 'quarantine-files';
      files.forEach(function (f) {
        var li = document.createElement('li');
        li.textContent = (f.name || '?') + ', ' + (f.type || '?') + ', ' + quarantineSize(f.size);
        ul.appendChild(li);
      });
      return ul;
    }

    function quarantineMailList(items, trash) {
      var ul = document.createElement('ul');
      ul.className = quarantineView === 'grid' ? 'quarantine-grid' : 'quarantine-rows';
      items.forEach(function (item) { ul.appendChild(buildQuarantineMail(item, trash)); });
      return ul;
    }

    function renderQuarantine(data) {
      var card = document.getElementById('quarantine-card');
      var list = document.getElementById('quarantine-list');
      if (!card || !list) return;
      clearEl(list);
      if (qObserver) { qObserver.disconnect(); qObserver = null; }
      if (!data || !data.enabled || (!data.pending && !(data.trash || []).length)) { hideQuarantineCard(); updateQuarantineViewControls(false); return; }
      quarantineData = data;
      placeQuarantineCard(data);
      if (data.read_only) {
        updateQuarantineViewControls(false);
        var ro = document.createElement('p');
        ro.className = 'section-meta';
        setI18n(ro, 'Čaká na schválenie opatrovateľom: ' + data.pending,
          'Waiting for the caregiver’s approval: ' + data.pending);
        list.appendChild(ro);
        card.hidden = false;
        return;
      }
      updateQuarantineViewControls((data.items || []).length > 1 || (data.trash || []).length > 1);
      if ((data.items || []).length) list.appendChild(quarantineMailList(data.items, false));
      renderQuarantineTrash(list, data.trash || []);
      card.hidden = false;
      if (qLook) {
        if (qFindFile(qLook.itemId, qLook.n)) renderQuarantineLook();
        else closeQuickLook();  // decided or gone meanwhile
      }
    }

    /** Something to decide: the card is a row of "Waiting for you", with its
     *  count and, always visible, the warning about a mail that claims to be the
     *  caregiver's own. Only the trash left: the card moves to the settings. */
    function placeQuarantineCard(data) {
      var card = document.getElementById('quarantine-card');
      var pending = Number(data.pending) || 0;
      var home = document.getElementById(pending ? 'waiting-section' : 'quarantine-trash-slot');
      if (home && card.parentNode !== home) {
        if (pending) home.insertBefore(card, document.getElementById('hf-confirm-card'));
        else home.appendChild(card);
      }
      card.classList.toggle('is-trash-only', !pending);
      var count = document.getElementById('quarantine-count');
      if (count) count.textContent = pending ? '(' + pending + ')' : '';
      var forged = document.getElementById('quarantine-forged');
      if (!forged) return;
      clearEl(forged);
      if ((data.items || []).some(function (it) { return it.reason === 'auth_failed'; })) {
        forged.appendChild(quarantineWarning({ reason: 'auth_failed' }));
      }
    }

    // Trash ("Kôš", maintainer decision 2026-11-22): rejected / expired items
    // stay restorable for 30 days; Restore puts one back to pending (dashboard
    // only, never an e-mail link). Collapsed by default (<details>).
    function renderQuarantineTrash(list, trash) {
      if (!trash.length) return;
      var box = document.createElement('details');
      box.className = 'quarantine-trash';
      var sum = document.createElement('summary');
      setI18n(sum, 'Kôš (' + trash.length + ')', 'Trash (' + trash.length + ')');
      box.appendChild(sum);
      var note = document.createElement('p');
      note.className = 'section-meta';
      setI18n(note, 'Odmietnuté a vypršané prílohy sa dajú obnoviť 30 dní; potom sa ich súbory aj text e-mailu vymažú.',
        'Rejected and expired attachments can be restored for 30 days; then their files and the text of the e-mail are deleted.');
      box.appendChild(note);
      box.appendChild(quarantineMailList(trash, true));
      list.appendChild(box);
    }

    // ── Quick look of a quarantined file (the #948 overlay, its own content) ──

    function openQuarantineLook(itemId, n, opener) {
      var overlay = document.getElementById('quicklook');
      if (!overlay || !qFindFile(itemId, n)) return;
      var wasOpen = quickLook.id !== null;
      qLook = { itemId: itemId, n: Number(n) };
      quickLook.id = 'q:' + itemId + ':' + n;  // never a document id
      if (!wasOpen) {
        quickLook.opener = opener || document.activeElement;
        overlay.hidden = false;
        lockPageScroll(true);
      }
      renderQuarantineLook();
      if (!wasOpen) document.getElementById('ql-panel').focus();
    }

    function renderQuarantineLook() {
      if (!qLook) return;
      var found = qFindFile(qLook.itemId, qLook.n);
      if (!found) return;
      var f = found.file;
      var item = found.item;
      document.getElementById('ql-title').textContent = f.name || '?';
      var meta = document.getElementById('ql-meta');
      clearEl(meta);
      quarantineSenderNodes(item).forEach(function (n) { meta.appendChild(n); });
      var info = document.createElement('span');
      info.className = 'ql-date';
      info.textContent = (f.type || '?') + ', ' + quarantineSize(f.size) + ', ' + fmtDateTime(item.received_at);
      meta.appendChild(info);
      var flat = qFlatFiles();
      var idx = -1;
      flat.forEach(function (x, i) { if (String(x.itemId) === String(qLook.itemId) && x.n === qLook.n) idx = i; });
      document.getElementById('ql-pos').textContent = idx >= 0 ? (idx + 1) + ' / ' + flat.length : '';
      var prev = document.getElementById('ql-prev');
      var next = document.getElementById('ql-next');
      prev.disabled = idx <= 0;
      next.disabled = idx < 0 || idx >= flat.length - 1;
      if ((document.activeElement === prev || document.activeElement === next) && document.activeElement.disabled) {
        document.getElementById('ql-panel').focus();
      }
      showQuarantineLargePreview();
      var host = document.getElementById('ql-detail');
      clearEl(host);
      clearEl(document.getElementById('ql-links'));
      var panel = document.createElement('div');
      panel.className = 'quarantine-look-detail';
      if (item.reason === 'auth_failed') panel.appendChild(quarantineWarning(item));
      if ((item.files || []).length > 1) panel.appendChild(quarantineFiles(item.files));
      panel.appendChild(quarantineBodyBlock(item, true));
      panel.appendChild(quarantineActions(item, found.trash));
      host.appendChild(panel);
    }

    /** The large preview; until it arrives, the small one or the file-type mark. */
    function showQuarantineLargePreview() {
      var page = document.getElementById('ql-page');
      var found = qLook ? qFindFile(qLook.itemId, qLook.n) : null;
      if (!page || !found) return;
      var f = found.file;
      var large = f.preview ? qPreviewCache.get(qKey(qLook.itemId, qLook.n, 'large')) : null;
      var entry = large || (f.preview ? qPreviewCache.get(qKey(qLook.itemId, qLook.n, 'thumb')) : null);
      clearEl(page);
      if (entry) {
        var img = thumbImg(entry, qFileDoc(f));
        img.alt = (dashLang === 'sk' ? 'Náhľad: ' : 'Preview: ') + (f.name || '');
        page.appendChild(img);
      } else {
        page.appendChild(typeMark(qFileDoc(f)));
      }
      page.classList.toggle('has-img', !!entry);
      var waiting = !!f.preview && large === undefined;
      page.classList.toggle('is-loading', waiting);
      var key = qKey(qLook.itemId, qLook.n, 'large');
      if (waiting && qPreviewInFlight !== key) {
        qPreviewLargeWanted = key;  // only the latest
        pumpQuarantinePreviews();
      }
    }

    function quarantineLookStep(delta) {
      var flat = qFlatFiles();
      var idx = -1;
      flat.forEach(function (x, i) { if (String(x.itemId) === String(qLook.itemId) && x.n === qLook.n) idx = i; });
      var next = idx < 0 ? null : flat[idx + Number(delta)];
      if (next) openQuarantineLook(next.itemId, next.n);
    }

    async function loadQuarantine() {
      if (!document.getElementById('quarantine-card')) return;
      if (!DEMO && !currentPatientId) { hideQuarantineCard(); return; }
      try {
        renderQuarantine(await apiFetch('/api/inbound-quarantine'));
      } catch (e) {
        hideQuarantineCard();
      }
    }

    async function decideQuarantine(itemId, action, btn) {
      if (!currentPatientId) return;
      if (btn) btn.disabled = true;
      quarantineStatus('', '');
      try {
        var resp = await fetch('/api/inbound-quarantine/decide', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patient_id: currentPatientId, item_id: Number(itemId), action: action })
        });
        if (resp.status === 401) { logout(); return; }
        var data = await resp.json().catch(function () { return {}; });
        if (resp.ok && action === 'approve') {
          quarantineStatus('Schválené: prílohy idú do dokumentov pacienta.',
            'Approved: the attachments go into the patient’s documents.');
        } else if (resp.ok && action === 'restore') {
          quarantineStatus('Obnovené: prílohy znova čakajú na vaše rozhodnutie.',
            'Restored: the attachments wait for your decision again.');
        } else if (resp.ok) {
          var filedBefore = Number(data.already_filed) || 0;
          if (filedBefore) {
            quarantineStatus('Odmietnuté. ' + filedBefore + ' súbor(ov) už bolo zaradených skôr a zostáva v dokumentoch.',
              'Rejected. ' + filedBefore + ' file(s) were already filed earlier and stay in the documents.');
          } else {
            quarantineStatus('Odmietnuté: prílohy sa nespracujú.', 'Rejected: the attachments are not processed.');
          }
        } else {
          quarantineStatus('Teraz sa to nepodarilo (' + String(data.code || data.result || resp.status) + '). Skúste to neskôr.',
            'This did not work right now (' + String(data.code || data.result || resp.status) + '). Try again later.');
        }
      } catch (e) {
        quarantineStatus('Teraz sa to nepodarilo. Skúste to neskôr.', 'This did not work right now. Try again later.');
      }
      await loadQuarantine();
    }

    function approveQuarantine(itemId, btn) { return decideQuarantine(itemId, 'approve', btn); }
    function rejectQuarantine(itemId, btn) { return decideQuarantine(itemId, 'reject', btn); }
    function restoreQuarantine(itemId, btn) { return decideQuarantine(itemId, 'restore', btn); }

    // Admin zone: mail to patient addresses that was not filed (counts only).
    var INBOUND_REASON_TEXT = {
      unknown_sender: ['odosielateľ nie je opatrovateľ', 'sender is not the caregiver'],
      auth_failed: ['overenie odosielateľa neprešlo', 'sender check failed'],
      // #950 quarantine: held for the caregiver's approval
      quarantined_unknown_sender: ['v karanténe: odosielateľ nie je opatrovateľ', 'quarantined: sender is not the caregiver'],
      quarantined_auth_failed: ['v karanténe: overenie odosielateľa neprešlo', 'quarantined: sender check failed'],
      // #950 phase 2: welcome@ mail that did not start a trial
      welcome_auth_failed: ['welcome@: overenie odosielateľa neprešlo', 'welcome@: sender check failed'],
      welcome_not_gmail: ['welcome@: odosielateľ nie je z Gmailu', 'welcome@: sender is not on Gmail'],
      caregiver_multiple_patients: ['welcome@: opatrovateľ viacerých pacientov', 'welcome@: caregiver of several patients'],
      not_live: ['welcome@: ešte nie je spustené (INBOUND_GO_LIVE)', 'welcome@: not live yet (INBOUND_GO_LIVE)']
    };

    // ── Data sources (#1318): Drive, Gmail, Calendar ─────────────────────
    // One card for the patient's own caregiver: hidden in an admin's or a
    // viewer's read-only view (the routes answer 403 read_only there too) and
    // for any caller the routes refuse. Gmail and Calendar share the server
    // switch GMAIL_CALENDAR_ENABLED: while GET /api/calendar/calendars says
    // {"enabled": false} both rows read "coming soon" and the Gmail route (an
    // unknown-path 404 then) is never asked. Connecting goes through an
    // explicit consent step in the card BEFORE the Google screen, then the
    // existing incremental OAuth (/oauth/authorize/<service>, allowed_scopes).
    // Stop = choose nothing (label null / empty calendar list): reading stops,
    // what was already imported stays. Built with createElement + textContent.
    var sourcesData = null;           // {enabled, gmail: {status, data}, calendar: {status, data}}
    var sourcesConsentFor = null;     // 'gmail' | 'calendar' while the consent step is open
    var sourcesArmed = null;          // 'gmail' | 'calendar' armed for the stop click
    var SOURCE_KINDS = { gmail: 1, calendar: 1 };
    var SOURCE_ERROR_TEXT = {
      needs_reauth: ['Prístup ku Google treba obnoviť: pripojte zdroj znova.', 'Google access needs renewing: connect the source again.'],
      hard_auth: ['Prístup ku Google treba obnoviť: pripojte zdroj znova.', 'Google access needs renewing: connect the source again.'],
      refresh_failed: ['Prístup ku Google treba obnoviť: pripojte zdroj znova.', 'Google access needs renewing: connect the source again.'],
      network_unavailable: ['Google je teraz nedostupný. Skúste to o chvíľu.', 'Google cannot be reached right now. Try again in a moment.'],
      gmail_failed: ['Gmail teraz neodpovedá. Skúste to neskôr.', 'Gmail is not answering right now. Try again later.'],
      google_failed: ['Google teraz neodpovedá. Skúste to neskôr.', 'Google is not answering right now. Try again later.'],
      label_not_found: ['Tento štítok už v Gmaile nie je. Vyberte iný.', 'This label is no longer in Gmail. Choose another one.'],
      unknown_calendar: ['Niektorý kalendár už v zozname nie je. Obnovte kartu.', 'A calendar is no longer in the list. Refresh the card.'],
      too_many_calendars: ['Vybrali ste príliš veľa kalendárov.', 'You chose too many calendars.'],
      calendar_ids_invalid: ['Výber kalendárov sa nepodarilo uložiť.', 'The calendar choice could not be saved.'],
      enabled: ['Gmail a Kalendár sú zatiaľ vypnuté.', 'Gmail and Calendar are switched off for now.']
    };
    // The consent step, one text per source (what we read, where it goes).
    var SOURCE_CONSENT_TEXT = {
      gmail: ['Zdravomat bude čítať len e-maily s jedným štítkom, ktorý si vyberiete. Prílohy z nich uložíme do vášho priečinka na Google Drive a prečítame ich na našom serveri lokálnym modelom, ako každý iný dokument. Text e-mailov neukladáme. Nič z toho nejde do cloudovej AI a nepoužíva sa na trénovanie modelov.',
        'Oncofiles will read only the e-mails with the one label you choose. Their attachments go to your Google Drive folder and are read on our server by a local model, like any other document. We do not store the text of the e-mails. Nothing of it goes to a cloud AI or is used to train models.'],
      calendar: ['Zdravomat bude čítať len kalendáre, ktoré si vyberiete. Z udalostí, ktorých sa zúčastňujete, uložíme názov, miesto a čas ako návštevy (plánované alebo minulé) s označením, že pochádzajú z kalendára a nie sú overené. Popis a účastníkov neukladáme. Spracúvame ich na našom serveri, nič z toho nejde do cloudovej AI a nepoužíva sa na trénovanie modelov.',
        'Oncofiles will read only the calendars you choose. For events you take part in we store the title, place and time as visits (planned or past), marked as coming from the calendar and not verified. We do not store the description or the attendees. They are processed on our server; nothing of it goes to a cloud AI or is used to train models.']
    };
    var SOURCE_CONSENT_GOOGLE = {
      gmail: ['Google vám ukáže, že aplikácia môže čítať vaše e-maily. Užšie povolenie Google neponúka; my čítame len vybraný štítok.',
        'Google will show that the app can read your e-mail. Google offers no narrower permission; we read only the chosen label.'],
      calendar: ['Google vám ukáže, že aplikácia môže čítať vaše kalendáre. My čítame len tie, ktoré tu vyberiete.',
        'Google will show that the app can read your calendars. We read only the ones you choose here.']
    };

    function hideSourcesCard() {
      var card = document.getElementById('sources-card');
      if (card) card.hidden = true;
      sourcesData = null;
      sourcesConsentFor = null;
      sourcesArmed = null;
      var consent = document.getElementById('sources-consent');
      if (consent) consent.hidden = true;
    }

    function sourcesStatus(sk, en) {
      var el = document.getElementById('sources-status');
      if (!el) return;
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function sourcesErrorText(code) {
      return SOURCE_ERROR_TEXT[code] || ['Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.'];
    }

    /** GET a sources route: {status, data}; the demo answers from its twins. */
    async function sourcesGet(path) {
      if (DEMO) {
        await ensureDemoData();
        var twin = demoRoute(path);
        return { status: twin == null ? 404 : 200, data: twin == null ? null : JSON.parse(JSON.stringify(twin)) };
      }
      var resp = await fetch(path + '?patient_id=' + encodeURIComponent(currentPatientId), { credentials: 'same-origin' });
      if (resp.status === 401) { logout(); return { status: 401, data: null }; }
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      return { status: resp.status, data: data };
    }

    async function loadSources() {
      if (!document.getElementById('sources-card')) return;
      if (isAdminMode || (!DEMO && !currentPatientId)) { hideSourcesCard(); return; }
      try {
        var cal = await sourcesGet('/api/calendar/calendars');
        // 403 read_only / 404 not the caller's patient: no card at all
        if (cal.status === 401 || cal.status === 403 || cal.status === 404) { hideSourcesCard(); return; }
        var enabled = !!(cal.status === 200 && cal.data && cal.data.enabled);
        var gmail = enabled ? await sourcesGet('/api/gmail/labels') : null;
        if (gmail && (gmail.status === 401 || gmail.status === 403)) { hideSourcesCard(); return; }
        sourcesData = { enabled: enabled, calendar: cal, gmail: gmail };
        renderSources();
      } catch (e) {
        hideSourcesCard();
      }
    }

    function sourceButton(sk, en, action, id) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'btn';
      b.setAttribute('data-action', action);
      if (id) b.id = id;
      if (action.indexOf('stop') === 0) b.setAttribute('data-armable', '');
      setI18n(b, sk, en);
      return b;
    }

    function sourceRow(kind, nameSk, nameEn, markKind, stateSk, stateEn) {
      var li = document.createElement('li');
      li.className = 'source-row';
      li.setAttribute('data-source', kind);
      var head = document.createElement('div');
      head.className = 'source-head';
      var name = document.createElement('span');
      name.className = 'source-name';
      setI18n(name, nameSk, nameEn);
      head.appendChild(name);
      var state = document.createElement('span');
      state.className = 'source-state';
      state.appendChild(stateMark(markKind));
      var label = document.createElement('span');
      setI18n(label, stateSk, stateEn);
      state.appendChild(label);
      head.appendChild(state);
      li.appendChild(head);
      return li;
    }

    function sourceDetail(li, sk, en) {
      var p = document.createElement('p');
      p.className = 'source-detail';
      setI18n(p, sk, en);
      li.appendChild(p);
      return p;
    }

    function sourceActions(li, buttons) {
      var box = document.createElement('div');
      box.className = 'inbound-actions';
      buttons.forEach(function (b) { box.appendChild(b); });
      li.appendChild(box);
    }

    /** A source that is not connected (or must be connected again). */
    function sourceConnectRow(kind, nameSk, nameEn, code) {
      var reauth = code === 'needs_reauth' || code === 'hard_auth' || code === 'refresh_failed';
      var li = sourceRow(kind, nameSk, nameEn, reauth ? 'attention' : 'progress',
        reauth ? 'Treba pripojiť znova' : 'Nepripojené', reauth ? 'Needs reconnecting' : 'Not connected');
      if (reauth) {
        var t = sourcesErrorText(code);
        sourceDetail(li, t[0], t[1]);
      }
      sourceActions(li, [sourceButton(
        (reauth ? 'Znova pripojiť ' : 'Pripojiť ') + nameSk,
        (reauth ? 'Reconnect ' : 'Connect ') + nameEn,
        'startSourceConsent|' + kind)]);
      return li;
    }

    /** A source whose state could not be read (network, Google error). */
    function sourceErrorRow(kind, nameSk, nameEn, code) {
      var li = sourceRow(kind, nameSk, nameEn, 'attention', 'Nedostupné', 'Unavailable');
      var t = sourcesErrorText(code);
      sourceDetail(li, t[0], t[1]);
      return li;
    }

    function driveSourceRow() {
      var gs = (window._lastStatus && window._lastStatus.google_services) || {};
      var connected = !!(gs.drive && (gs.folder_id || gs.folder_name));
      var li = sourceRow('drive', 'Google Drive', 'Google Drive', connected ? 'ready' : 'progress',
        connected ? 'Pripojené' : 'Nepripojené', connected ? 'Connected' : 'Not connected');
      if (connected) {
        var folder = loc(gs, 'folder_name') || '';
        if (folder) sourceDetail(li, 'Priečinok: ' + folder, 'Folder: ' + folder);
        if (gs.owner_email) sourceDetail(li, 'Účet: ' + gs.owner_email, 'Account: ' + gs.owner_email);
        sourceActions(li, [sourceButton('Zmeniť priečinok', 'Change folder', 'showGdriveSetup')]);
      }
      return li;
    }

    function gmailSourceRow() {
      var g = sourcesData.gmail || { status: 0, data: null };
      var code = (g.data && g.data.error) || '';
      if (g.status !== 200) {
        if (g.status === 409) return sourceConnectRow('gmail', 'Gmail', 'Gmail', code);
        return sourceErrorRow('gmail', 'Gmail', 'Gmail', code);
      }
      var d = g.data || {};
      var labels = d.labels || [];
      var chosen = null;
      labels.forEach(function (lb) { if (lb.id === d.selected) chosen = lb; });
      var reading = !!(d.selected && !d.selected_missing);
      var li = sourceRow('gmail', 'Gmail', 'Gmail', reading ? 'ready' : (d.selected_missing ? 'attention' : 'progress'),
        reading ? 'Číta sa' : 'Pripojené, nič sa nečíta', reading ? 'Reading' : 'Connected, nothing is read');
      if (reading && chosen) {
        sourceDetail(li, 'Čítame len e-maily so štítkom „' + chosen.name + '“.', 'We read only e-mails labelled “' + demoEn(chosen.name) + '”.');
      } else if (d.selected_missing) {
        sourceDetail(li, 'Vybraný štítok už v Gmaile nie je. Vyberte iný.', 'The chosen label is no longer in Gmail. Choose another one.');
      }
      var imp = d.import || {};
      if (reading) {
        var n = Number(imp.messages_imported || 0), f = Number(imp.files_filed || 0);
        var when = imp.last_ok_at ? timeBoth(imp.last_ok_at) : null;
        sourceDetail(li,
          (when ? 'Naposledy načítané ' + when[0] : 'Prvé načítanie ešte prebieha') + ', e-mailov: ' + n + ', uložených príloh: ' + f,
          (when ? 'Last read ' + when[1] : 'The first read is still running') + ', e-mails: ' + n + ', attachments filed: ' + f);
      }
      if (!labels.length) {
        sourceDetail(li,
          'V Gmaile zatiaľ nemáte vlastný štítok. Vytvorte si napríklad štítok „Zdravie“ (aj s filtrom, ktorý ho pridáva automaticky) a obnovte kartu.',
          'You have no label of your own in Gmail yet. Create one, for example “Health” (a Gmail filter can add it automatically), and refresh the card.');
      } else {
        var wrap = document.createElement('div');
        wrap.className = 'source-pick';
        var lab = document.createElement('label');
        lab.setAttribute('for', 'src-gmail-label');
        setI18n(lab, 'Štítok, ktorý čítame', 'Label to read');
        wrap.appendChild(lab);
        var sel = document.createElement('select');
        sel.id = 'src-gmail-label';
        var none = document.createElement('option');
        none.value = '';
        setI18n(none, 'Vyberte štítok', 'Choose a label');
        sel.appendChild(none);
        labels.forEach(function (lb) {
          var o = document.createElement('option');
          o.value = lb.id;
          setI18n(o, String(lb.name), demoEn(lb.name));
          if (lb.id === d.selected) o.selected = true;
          sel.appendChild(o);
        });
        wrap.appendChild(sel);
        li.appendChild(wrap);
      }
      var buttons = [];
      if (labels.length) buttons.push(sourceButton('Uložiť štítok', 'Save the label', 'saveGmailLabel'));
      if (d.selected) buttons.push(sourceButton('Zastaviť čítanie', 'Stop reading', 'stopGmailLabel', 'src-gmail-stop'));
      if (buttons.length) sourceActions(li, buttons);
      return li;
    }

    function calendarSourceRow() {
      var c = sourcesData.calendar || { status: 0, data: null };
      var d = c.data || {};
      if (c.status !== 200) {
        if (c.status === 409) return sourceConnectRow('calendar', 'Kalendár Google', 'Google Calendar', d.error || '');
        return sourceErrorRow('calendar', 'Kalendár Google', 'Google Calendar', d.error || '');
      }
      if (!d.connected) {
        if (d.code === 'network_unavailable') return sourceErrorRow('calendar', 'Kalendár Google', 'Google Calendar', d.code);
        return sourceConnectRow('calendar', 'Kalendár Google', 'Google Calendar', d.code || '');
      }
      var chosen = d.chosen || [];
      var reading = chosen.length > 0;
      var li = sourceRow('calendar', 'Kalendár Google', 'Google Calendar', reading ? 'ready' : 'progress',
        reading ? 'Číta sa' : 'Pripojené, nič sa nečíta', reading ? 'Reading' : 'Connected, nothing is read');
      if (reading) {
        var last = null;
        chosen.forEach(function (r) { if (r.last_sync_at && (!last || r.last_sync_at > last)) last = r.last_sync_at; });
        sourceDetail(li,
          'Vybrané kalendáre: ' + chosen.length + ', ' + (last ? 'naposledy načítané ' + fmtDateTime(last, 'sk') : 'prvé načítanie ešte prebieha'),
          'Chosen calendars: ' + chosen.length + ', ' + (last ? 'last read ' + fmtDateTime(last, 'en') : 'the first read is still running'));
      }
      var missing = (d.chosen_not_listed || []).length;
      if (missing) {
        sourceDetail(li, 'Vybraných kalendárov, ktoré už v zozname nie sú: ' + missing,
          'Chosen calendars that are no longer listed: ' + missing);
      }
      var fs = document.createElement('fieldset');
      fs.className = 'source-pick source-calendars';
      var legend = document.createElement('legend');
      setI18n(legend, 'Kalendáre, ktoré čítame', 'Calendars to read');
      fs.appendChild(legend);
      (d.calendars || []).forEach(function (cal, i) {
        var row = document.createElement('label');
        row.className = 'check';
        var box = document.createElement('input');
        box.type = 'checkbox';
        box.id = 'src-cal-' + i;
        box.checked = !!cal.chosen;
        var lab = document.createElement('span');
        if (cal.name) setI18n(lab, String(cal.name), demoEn(cal.name));
        else setI18n(lab, cal.primary ? 'Hlavný kalendár' : 'Kalendár bez názvu', cal.primary ? 'Main calendar' : 'Untitled calendar');
        row.appendChild(box);
        row.appendChild(lab);
        fs.appendChild(row);
      });
      li.appendChild(fs);
      var buttons = [sourceButton('Uložiť výber', 'Save the choice', 'saveCalendarSelection')];
      if (reading) buttons.push(sourceButton('Zastaviť čítanie', 'Stop reading', 'stopCalendarSelection', 'src-calendar-stop'));
      sourceActions(li, buttons);
      return li;
    }

    function renderSources() {
      var card = document.getElementById('sources-card');
      var list = document.getElementById('sources-list');
      if (!card || !list || !sourcesData) return;
      clearEl(list);
      list.appendChild(driveSourceRow());
      var drive = driveConnected();
      setRowState('sources-card', drive ? 'Google Drive pripojený' : 'Google Drive nie je pripojený',
        drive ? 'Google Drive connected' : 'Google Drive is not connected');
      // #1645 U-042: while GMAIL_CALENDAR_ENABLED is off there is no Gmail or
      // Calendar row at all (a switched-off feature is not something to connect)
      var lead = document.getElementById('sources-lead');
      var stopNote = document.getElementById('sources-stop-note');
      if (sourcesData.enabled) {
        list.appendChild(gmailSourceRow());
        list.appendChild(calendarSourceRow());
        if (lead) setI18n(lead,
          'Odkiaľ Zdravomat berie vaše dokumenty a návštevy. Gmail a Kalendár Google čítame len v rozsahu, ktorý si tu vyberiete, a všetko spracúvame na našom serveri bez cloudovej AI.',
          'Where Oncofiles takes your documents and visits from. Gmail and Google Calendar are read only as far as you choose here, and everything is processed on our server without a cloud AI.');
      } else if (lead) {
        setI18n(lead, 'Odkiaľ Zdravomat berie vaše dokumenty. Všetko spracúvame na našom serveri bez cloudovej AI.',
          'Where Oncofiles takes your documents from. Everything is processed on our server without a cloud AI.');
      }
      if (stopNote) stopNote.hidden = !sourcesData.enabled;
      card.hidden = false;
    }

    // The consent step: explicit, per source, before the Google screen.
    function startSourceConsent(kind) {
      if (!SOURCE_KINDS[kind] || !sourcesData || !sourcesData.enabled || isAdminMode) return;
      sourcesConsentFor = kind;
      var box = document.getElementById('sources-consent');
      var text = document.getElementById('sources-consent-text');
      var google = document.getElementById('sources-consent-google');
      var check = document.getElementById('sources-consent-check');
      var go = document.getElementById('sources-consent-go');
      if (text) setI18n(text, SOURCE_CONSENT_TEXT[kind][0], SOURCE_CONSENT_TEXT[kind][1]);
      if (google) setI18n(google, SOURCE_CONSENT_GOOGLE[kind][0], SOURCE_CONSENT_GOOGLE[kind][1]);
      if (check) check.checked = false;
      if (go) go.disabled = true;
      if (box) box.hidden = false;
      if (check && check.focus) check.focus();
    }

    function sourceConsentChecked(el) {
      var go = document.getElementById('sources-consent-go');
      if (go) go.disabled = !(el && el.checked);
    }

    function sourceConsentCancel() {
      sourcesConsentFor = null;
      var box = document.getElementById('sources-consent');
      if (box) box.hidden = true;
    }

    function sourceConsentContinue() {
      var kind = sourcesConsentFor;
      var check = document.getElementById('sources-consent-check');
      if (!kind || !SOURCE_KINDS[kind] || !check || !check.checked || !currentPatientId || isAdminMode) return;
      window.open('/oauth/authorize/' + kind + '?patient_id=' + encodeURIComponent(currentPatientId), '_blank');
      sourceConsentCancel();
      sourcesStatus('Dokončite pripojenie v novej karte a potom tu kliknite na Obnoviť.',
        'Finish connecting in the new tab, then click Refresh here.');
    }

    async function postSources(path, payload) {
      payload.patient_id = currentPatientId;
      var resp = await fetch(path, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (resp.status === 401) { logout(); return null; }
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      if (!resp.ok) {
        var t = sourcesErrorText((data && data.error) || (data && data.enabled === false ? 'enabled' : ''));
        sourcesStatus(t[0], t[1]);
        return null;
      }
      return data;
    }

    /** The stop buttons need a second click within a few seconds. */
    function armSourceStop(kind, btnId) {
      var btn = document.getElementById(btnId);
      if (sourcesArmed !== kind) {
        sourcesArmed = kind;
        armButton(btn);
        sourcesStatus('Čítanie sa zastaví.', 'Reading stops.');
        setTimeout(function () {
          if (sourcesArmed !== kind) return;
          sourcesArmed = null;
          disarmButton(btn, 'Zastaviť čítanie', 'Stop reading');
          sourcesStatus('', '');
        }, 6000);
        return false;
      }
      sourcesArmed = null;
      return true;
    }

    async function saveGmailLabel() {
      if (!sourcesData || !sourcesData.enabled || isAdminMode || !currentPatientId) return;
      var sel = document.getElementById('src-gmail-label');
      var id = sel ? sel.value : '';
      if (!id) { sourcesStatus('Vyberte štítok.', 'Choose a label.'); return; }
      try {
        var data = await postSources('/api/gmail/label', { label_id: id });
        if (!data) return;
        sourcesStatus('Štítok je uložený. E-maily s ním načítame do niekoľkých minút.',
          'The label is saved. E-mails with it are read within a few minutes.');
        await loadSources();
      } catch (e) {
        sourcesStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    async function stopGmailLabel() {
      if (!sourcesData || !sourcesData.enabled || isAdminMode || !currentPatientId) return;
      if (!armSourceStop('gmail', 'src-gmail-stop')) return;
      try {
        var data = await postSources('/api/gmail/label', { label_id: null });
        if (!data) return;
        sourcesStatus('Gmail sa už nečíta. Dokumenty, ktoré sa z neho uložili, zostávajú.',
          'Gmail is no longer read. The documents already filed from it stay.');
        await loadSources();
      } catch (e) {
        sourcesStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    async function saveCalendarSelection() {
      if (!sourcesData || !sourcesData.enabled || isAdminMode || !currentPatientId) return;
      var cal = (sourcesData.calendar && sourcesData.calendar.data) || {};
      var ids = [];
      (cal.calendars || []).forEach(function (c, i) {
        var box = document.getElementById('src-cal-' + i);
        if (box && box.checked) ids.push(c.id);
      });
      if (!ids.length) {
        sourcesStatus('Vyberte aspoň jeden kalendár, alebo čítanie zastavte.', 'Choose at least one calendar, or stop reading.');
        return;
      }
      if (cal.max_chosen && ids.length > cal.max_chosen) {
        sourcesStatus('Vyberte najviac ' + cal.max_chosen + ' kalendárov.', 'Choose at most ' + cal.max_chosen + ' calendars.');
        return;
      }
      try {
        var data = await postSources('/api/calendar/selection', { calendar_ids: ids });
        if (!data) return;
        sourcesStatus('Výber je uložený. Návštevy z kalendárov sa načítavajú.',
          'The choice is saved. Visits from the calendars are being read.');
        await loadSources();
      } catch (e) {
        sourcesStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    async function stopCalendarSelection() {
      if (!sourcesData || !sourcesData.enabled || isAdminMode || !currentPatientId) return;
      if (!armSourceStop('calendar', 'src-calendar-stop')) return;
      try {
        var data = await postSources('/api/calendar/selection', { calendar_ids: [] });
        if (!data) return;
        sourcesStatus('Kalendár sa už nečíta. Návštevy, ktoré sa z neho uložili, zostávajú.',
          'The calendar is no longer read. The visits already stored from it stay.');
        await loadSources();
      } catch (e) {
        sourcesStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    // ── First steps (#1172; generalises the #950 trial card) ─────────────
    // GET /api/onboarding: the caregiver's checklist, derived on the server
    // (onboarding.state): step codes, done flags, first instants, the next
    // step, the progress, and the #950 trial block. Hidden in an admin's
    // read-only view (the server answers 403 read_only too) and once every
    // step is done (unless a trial still waits for its Drive). A step's state
    // is a shape AND a label: done = filled bar, next = highlighted ring,
    // waiting = hollow bar. Collapsing is remembered per patient in this
    // browser; a step that is no longer done opens the card again.
    var ONBOARDING_KEY = 'oncofiles_onboarding_collapsed';
    var onboardingData = null;
    var ONBOARDING_STEPS = {
      signed_in: ['Prihláste sa do prehľadu', 'Sign in to the dashboard'],
      documents_in: ['Dajte sem prvé dokumenty', 'Add your first documents'],
      first_ready: ['Počkajte, kým prečítame prvý dokument', 'Wait until the first document is read'],
      ai_connected: ['Pripojte svojho AI asistenta, napríklad Claude', 'Connect your AI assistant, for example Claude'],
      first_question: ['Položte prvú otázku', 'Ask your first question']
    };
    // with the chat on, an AI assistant is an extra, never a step still missing
    var ONBOARDING_AI_OPTIONAL = ['Pripojte svojho AI asistenta, napríklad Claude (nepovinné)',
      'Connect your AI assistant, for example Claude (optional)'];
    var ONBOARDING_HELP = {
      documents_in: ['Vyberte si jeden spôsob: pripojte priečinok na Google Drive, pošlite dokumenty e-mailom na svoju súkromnú adresu alebo ich nahrajte tu.',
        'Pick one way: connect a Google Drive folder, send documents by e-mail to your private address, or upload them here.'],
      first_ready: ['Dokumenty čítame na našom serveri lokálnym modelom; jedna strana trvá niekoľko minút. Medzitým si môžete pripojiť AI.',
        'We read your documents on our own server with a local model; one page takes a few minutes. Meanwhile you can connect your AI.'],
      ai_connected: ['Claude.ai sa pripája prihlásením cez Google, bez tokenu. Návod krok za krokom je v okne Pripojiť AI asistenta.',
        'Claude.ai connects by signing in with Google, no token needed. The step-by-step guide is in the Connect AI assistant window.'],
      first_question: ['V Claude sa opýtajte napríklad: „Aké boli moje posledné odbery krvi?“ Pri odpovedi uvidíte, z ktorej správy a strany je.',
        'In Claude ask, for example: “What were my latest blood results?” The answer shows the report and the page it comes from.']
    };
    var ONBOARDING_CLIENTS = {
      claude: ['Claude.ai', 'Claude.ai'],
      chatgpt: ['ChatGPT', 'ChatGPT'],
      loopback: ['aplikácia v počítači', 'a desktop app'],
      other: ['iná aplikácia', 'another app']
    };

    /** A first instant as a [SK, EN] day, or null. */
    function onboardingDay(iso) {
      return iso && parseTs(iso) ? dayBoth(iso) : null;
    }

    /** "Pripojené (Claude.ai, 4. 12. 2027)" per connected client, as [SK, EN] pairs. */
    function onboardingClientLines(step) {
      if (!step || !step.done) return [];
      var since = step.ai_clients_since || {};
      return (step.ai_clients || []).map(function (code) {
        var name = ONBOARDING_CLIENTS[code] || [code, code];
        var day = onboardingDay(since[code]);
        return ['Pripojené (' + name[0] + (day ? ', ' + day[0] : '') + ')',
          'Connected (' + name[1] + (day ? ', ' + day[1] : '') + ')'];
      });
    }

    function onboardingStep(code) {
      var steps = (onboardingData && onboardingData.steps) || [];
      for (var i = 0; i < steps.length; i++) if (steps[i].code === code) return steps[i];
      return null;
    }

    function readOnboardingCollapsed() {
      try { return JSON.parse(localStorage.getItem(ONBOARDING_KEY) || '{}') || {}; }
      catch (e) { return {}; }
    }

    function writeOnboardingCollapsed(map) {
      try { localStorage.setItem(ONBOARDING_KEY, JSON.stringify(map)); }
      catch (e) { /* no storage: the choice lasts this page */ }
    }

    function hideOnboardingCard() {
      var card = document.getElementById('onboarding-card');
      if (card) card.hidden = true;
      onboardingData = null;
      hideTrialCard();
    }

    // #950 phase 2: a welcome@ trial's own lines, inside the card.
    function hideTrialCard() {
      var card = document.getElementById('trial-card');
      if (card) card.hidden = true;
    }

    function showTrialCard(data) {
      var card = document.getElementById('trial-card');
      if (!card) return;
      var days = Number(data.days_left || 0);
      setI18n(document.getElementById('trial-days'),
        'Skúšobný účet: dokumenty u nás počkajú ešte ' + days + ' dní, kým si pripojíte vlastný Google Drive.',
        'Trial account: the documents wait with us for ' + days + ' more days, until you connect your own Google Drive.');
      var total = Number(data.documents || 0);
      var reading = Number(data.reading || 0);
      setI18n(document.getElementById('trial-step-docs'),
        'Dokumenty: ' + total + ' prijatých, ' + reading + ' sa ešte číta.',
        'Documents: ' + total + ' received, ' + reading + ' still being read.');
      var docsMark = document.getElementById('trial-step-docs-mark');
      if (docsMark) docsMark.className = 'step-mark' + (total > 0 && reading === 0 ? ' done' : '');
      var driveMark = document.getElementById('trial-step-drive-mark');
      if (driveMark) driveMark.className = 'step-mark' + (data.drive_connected ? ' done' : '');
      var driveBtn = document.getElementById('trial-drive-btn');
      if (driveBtn) driveBtn.hidden = !!data.drive_connected || isAdminMode;
      card.hidden = false;
    }

    function onboardingButton(sk, en, action, primary) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = primary ? 'btn btn-primary' : 'btn';
      b.setAttribute('data-action', action);
      setI18n(b, sk, en);
      return b;
    }

    /** The buttons of a step that is not done yet. */
    function onboardingActions(step, isNext) {
      var out = [];
      if (step.code === 'documents_in') {
        if (!step.drive_connected) {
          out.push(onboardingButton('Pripojiť Google Drive', 'Connect Google Drive', 'showGdriveSetup', isNext));
        }
        if (inboundData && inboundData.address) {
          out.push(onboardingButton('Poslať e-mailom', 'Send by e-mail', 'onboardingSendByEmail', false));
        }
        out.push(onboardingButton('Nahrať súbory', 'Upload files', 'onboardingUpload', isNext && !!step.drive_connected));
      } else if (step.code === 'ai_connected') {
        out.push(onboardingButton('Pripojiť AI asistenta', 'Connect AI assistant', 'showShareModal', isNext));
      } else if (step.code === 'first_question' && (chatEnabled || DEMO)) {
        out.push(onboardingButton('Opýtať sa v chate', 'Ask in the chat', 'onboardingAsk', isNext));
      }
      return out;
    }

    /** The steps the card counts: required ones, without the sign-in (whoever
     *  reads the card has done it; the server keeps the step for the funnel). */
    function onboardingVisible(data) {
      return ((data && data.steps) || []).filter(function (s) {
        return !s.optional && s.code !== 'signed_in' && ONBOARDING_STEPS[s.code];
      });
    }

    /** The card offers "Connect Google Drive" right now (the Drive row then stays away). */
    function onboardingOffersDrive() {
      var card = document.getElementById('onboarding-card');
      var body = document.getElementById('onboarding-body');
      if (!card || card.hidden || !body || body.hidden) return false;
      var step = onboardingStep('documents_in');
      if (step && !step.done && !step.drive_connected && onboardingData.next === 'documents_in') return true;
      var trial = onboardingData && onboardingData.trial;
      return !!(trial && trial.trial && !trial.drive_connected);
    }

    /** One row: the next step (ring), or the optional assistant (hollow bar). */
    function onboardingRow(step, isNext) {
      var li = document.createElement('li');
      li.className = 'onboarding-step ' + (isNext ? 'is-next' : 'is-waiting');
      li.setAttribute('data-step', step.code);
      if (isNext) li.setAttribute('aria-current', 'step');
      var mark = document.createElement('span');
      mark.className = 'step-mark' + (isNext ? ' next' : '');
      mark.setAttribute('aria-hidden', 'true');
      li.appendChild(mark);
      var main = document.createElement('div');
      main.className = 'onboarding-step-main';
      var head = document.createElement('div');
      head.className = 'onboarding-step-head';
      var name = isNext ? ONBOARDING_STEPS[step.code] : ONBOARDING_AI_OPTIONAL;
      var title = document.createElement('span');
      title.className = 'onboarding-step-title';
      setI18n(title, name[0], name[1]);
      head.appendChild(title);
      if (isNext) {
        var state = document.createElement('span');
        state.className = 'onboarding-step-state';
        setI18n(state, 'Ďalší krok', 'Next step');
        head.appendChild(state);
      }
      main.appendChild(head);
      var help = isNext ? ONBOARDING_HELP[step.code] : null;
      if (isNext && step.code === 'first_question' && (chatEnabled || DEMO)) {
        help = ['Opýtajte sa v chate alebo v Claude, napríklad: „Aké boli moje posledné odbery krvi?“',
          'Ask in the chat or in Claude, for example: “What were my latest blood results?”'];
      }
      if (help) {
        var hp = document.createElement('p');
        hp.className = 'onboarding-step-help';
        setI18n(hp, help[0], help[1]);
        main.appendChild(hp);
      }
      if (isNext && step.code === 'documents_in') {
        // #1248: records from the national EZK reach us only as PDFs
        var guide = document.createElement('a');
        guide.className = 'onboarding-step-guide';
        guide.setAttribute('data-sk-href', '/navody/ezk');
        guide.setAttribute('data-en-href', '/guides/ezk');
        guide.setAttribute('href', dashLang === 'sk' ? '/navody/ezk' : '/guides/ezk');
        guide.setAttribute('target', '_blank');
        guide.setAttribute('rel', 'noopener');
        setI18n(guide, 'Ako dostať záznamy z EZK (npz.sk)', 'How to get your records from EZK (npz.sk)');
        var gp = document.createElement('p');
        gp.className = 'onboarding-step-help';
        gp.appendChild(guide);
        main.appendChild(gp);
      }
      li.appendChild(main);
      var actions = onboardingActions(step, isNext);
      if (actions.length) {
        var box = document.createElement('div');
        box.className = 'onboarding-step-actions';
        actions.forEach(function (b) { box.appendChild(b); });
        (isNext ? main : li).appendChild(box);
      }
      return li;
    }

    function renderOnboarding(data) {
      var card = document.getElementById('onboarding-card');
      var list = document.getElementById('onboarding-steps');
      if (!card || !list) return;
      onboardingData = data;
      var steps = onboardingVisible(data);
      var trial = data.trial && data.trial.trial ? data.trial : null;
      if (trial) showTrialCard(trial); else hideTrialCard();
      if (!data.next && !(trial && !trial.converted)) { card.hidden = true; return; }

      // Only what is still open: the next step, and the optional assistant.
      clearEl(list);
      steps.forEach(function (step) {
        if (step.code === data.next) list.appendChild(onboardingRow(step, true));
      });
      var ai = onboardingStep('ai_connected');
      if (ai && ai.optional && !ai.done) list.appendChild(onboardingRow(ai, false));

      // The finished steps are one line: a filled bar each, and the count.
      var progress = document.getElementById('onboarding-progress');
      if (progress) {
        clearEl(progress);
        var done = 0;
        steps.forEach(function (step) {
          var bar = document.createElement('span');
          bar.className = 'step-mark' + (step.done ? ' done' : (step.code === data.next ? ' next' : ''));
          bar.setAttribute('aria-hidden', 'true');
          progress.appendChild(bar);
          if (step.done) done += 1;
        });
        var count = document.createElement('span');
        setI18n(count, 'Hotové: ' + done + ' z ' + steps.length, 'Done: ' + done + ' of ' + steps.length);
        progress.appendChild(count);
      }
      var nextLine = document.getElementById('onboarding-next');
      if (nextLine) {
        var label = data.next && ONBOARDING_STEPS[data.next];
        if (label) setI18n(nextLine, 'Ďalší krok: ' + label[0], 'Next step: ' + label[1]);
        else setI18n(nextLine, 'Všetky kroky sú hotové.', 'Every step is done.');
      }
      // A remembered collapse holds only while no step went back to not done.
      var map = readOnboardingCollapsed();
      var key = currentPatientId || 'demo';
      var collapsed = Object.prototype.hasOwnProperty.call(map, key) && Number(map[key]) <= Number(data.done_count || 0);
      if (Object.prototype.hasOwnProperty.call(map, key) && !collapsed) { delete map[key]; writeOnboardingCollapsed(map); }
      setOnboardingCollapsed(collapsed);
      card.hidden = false;
    }

    function setOnboardingCollapsed(collapsed) {
      var body = document.getElementById('onboarding-body');
      var toggle = document.getElementById('onboarding-toggle');
      var nextLine = document.getElementById('onboarding-next');
      if (body) body.hidden = !!collapsed;
      if (nextLine) nextLine.hidden = !collapsed;
      if (toggle) {
        toggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
        setI18n(toggle, collapsed ? 'Zobraziť' : 'Skryť', collapsed ? 'Show' : 'Hide');
      }
    }

    function toggleOnboarding() {
      var body = document.getElementById('onboarding-body');
      if (!body) return;
      var collapse = !body.hidden;
      var map = readOnboardingCollapsed();
      var key = currentPatientId || 'demo';
      if (collapse) map[key] = Number((onboardingData && onboardingData.done_count) || 0);
      else delete map[key];
      writeOnboardingCollapsed(map);
      setOnboardingCollapsed(collapse);
      syncDrivePrompt();  // a collapsed card offers nothing
    }

    async function loadOnboarding() {
      if (!document.getElementById('onboarding-card')) return;
      if (isAdminMode || (!DEMO && !currentPatientId)) { hideOnboardingCard(); return; }
      var forPatient = currentPatientId;
      try {
        var data = await apiFetch('/api/onboarding');
        if (forPatient !== currentPatientId) return;  // the patient changed meanwhile
        if (!data || !Array.isArray(data.steps)) { hideOnboardingCard(); return; }
        renderOnboarding(data);
      } catch (e) {
        hideOnboardingCard();
      }
    }

    /** documents_in, "send by e-mail": show the address card and copy the address. */
    function onboardingSendByEmail() {
      openSettingsAnchor('inbound-card');
      copyInboundAddress();
    }

    /** documents_in, "upload": open the upload panel and move to it. */
    function onboardingUpload() {
      openUploadPanel();
      var zone = document.getElementById('drop-zone');
      if (zone && zone.scrollIntoView) zone.scrollIntoView({ block: 'center' });
      var pick = document.getElementById('upload-files');  // the "Choose files" input
      if (pick && pick.focus) pick.focus();
    }

    /** first_question: move to the chat and put the cursor in the question box. */
    function onboardingAsk() {
      showPage('chat');
      var input = document.getElementById('chat-input');
      if (input && input.focus) input.focus();
    }

    /** The "Connect AI" modal: one "Connected" line per client the server saw. */
    function renderShareConnected() {
      var box = document.getElementById('share-connected');
      if (!box) return;
      clearEl(box);
      var lines = onboardingClientLines(onboardingStep('ai_connected'));
      lines.forEach(function (pair) {
        var li = document.createElement('li');
        var mark = document.createElement('span');
        mark.className = 'state-mark ready';
        mark.setAttribute('aria-hidden', 'true');
        li.appendChild(mark);
        var text = document.createElement('span');
        setI18n(text, pair[0], pair[1]);
        li.appendChild(text);
        box.appendChild(li);
      });
      box.hidden = lines.length === 0;
    }

    // Google caps an unverified OAuth client at 100 users: warn from 80 on,
    // by shape (diamond vs. disc) and by text, never by colour alone.
    var OAUTH_USERS_WARN = 80;

    function renderOauthUsers(data) {
      var line = document.getElementById('oauth-users-line');
      if (!line || !data) return;
      clearEl(line);
      var n = Number(data.google_oauth_users) || 0;
      var cap = Number(data.cap) || 100;
      var warn = n >= OAUTH_USERS_WARN;
      line.className = 'curated-ops-note oauth-users-line' + (warn ? ' is-warn' : '');
      var mark = document.createElement('span');
      mark.className = 'state-mark ' + (warn ? 'attention' : 'ready');
      mark.setAttribute('aria-hidden', 'true');
      line.appendChild(mark);
      var text = document.createElement('span');
      setI18n(text,
        'Používatelia Google OAuth: ' + n + ' / ' + cap +
          (warn ? ' (pozor: blíži sa limit Googlu pre neoverenú aplikáciu)' : ''),
        'Google OAuth users: ' + n + ' / ' + cap +
          (warn ? ' (warning: approaching Google’s unverified-app cap)' : ''));
      line.appendChild(text);
    }

    // #1026 chat monitoring (admin only): counts and codes, never text.
    var CHAT_MON_RESULTS = {
      answered: ['odpovedané', 'answered'], not_found: ['nenájdené', 'not found'],
      refused: ['odmietnuté', 'refused'], error: ['chyba', 'error'],
      cancelled: ['zrušené', 'cancelled']
    };

    function chatMonPairs(obj, labels) {
      var sk = [], en = [];
      Object.keys(obj || {}).forEach(function (k) {
        var n = Number(obj[k]) || 0;
        var l = (labels && labels[k]) || [k, k];
        sk.push(l[0] + ' ' + n);
        en.push(l[1] + ' ' + n);
      });
      return [sk.join(', ') || '–', en.join(', ') || '–'];
    }

    function chatMonLine(parent, sk, en) {
      var p = document.createElement('p');
      p.className = 'curated-ops-meta';
      setI18n(p, sk, en);
      parent.appendChild(p);
    }

    function renderChatMonitor(data) {
      var alertEl = document.getElementById('chat-monitor-alert');
      var body = document.getElementById('chat-monitor-body');
      if (!alertEl || !body || !data) return;
      clearEl(alertEl);
      clearEl(body);
      var a = data.alert || {};
      var warn = !!data.alerting;
      var mark = document.createElement('span');
      mark.className = 'state-mark ' + (warn ? 'attention' : 'ready');
      mark.setAttribute('aria-hidden', 'true');
      alertEl.appendChild(mark);
      var share = a.share === null || a.share === undefined ? '–' : Math.round(a.share * 100) + ' %';
      var text = document.createElement('span');
      setI18n(text,
        (warn ? 'Pozor: kontrola zdrojov nahradila priveľa odpovedí' : 'Kontrola zdrojov: v norme') +
          ' (' + (a.grounding_failures || 0) + ' z ' + (a.window_turns || 0) + ', ' + share +
          '; prah ' + Math.round((a.threshold || 0) * 100) + ' % od ' + (a.min_sample || 0) + ' otázok)',
        (warn ? 'Warning: the grounding guard replaced too many answers' : 'Grounding guard: normal') +
          ' (' + (a.grounding_failures || 0) + ' of ' + (a.window_turns || 0) + ', ' + share +
          '; threshold ' + Math.round((a.threshold || 0) * 100) + ' % from ' + (a.min_sample || 0) + ' questions)');
      alertEl.appendChild(text);
      var since = timeBoth(data.since);
      chatMonLine(body, 'Od ' + since[0] + ', dnes ' + (data.turns_today || 0) + ' otázok',
        'Since ' + since[1] + ', ' + (data.turns_today || 0) + ' questions today');
      var t = data.totals || {};
      var res = {};
      Object.keys(CHAT_MON_RESULTS).forEach(function (k) { res[k] = t[k] || 0; });
      var rp = chatMonPairs(res, CHAT_MON_RESULTS);
      chatMonLine(body, 'Spolu ' + (t.total || 0) + ': ' + rp[0], 'Total ' + (t.total || 0) + ': ' + rp[1]);
      var days = data.turns_by_day || {};
      var dsk = [], den = [];
      Object.keys(days).forEach(function (d) {
        var n = Number((days[d] || {}).total) || 0;
        dsk.push(fmtDate(d, 'sk') + ': ' + n);
        den.push(fmtDate(d, 'en') + ': ' + n);
      });
      chatMonLine(body, 'Po dňoch: ' + (dsk.join(', ') || '–'), 'Per day: ' + (den.join(', ') || '–'));
      var g = data.grounding || {};
      chatMonLine(body,
        'Kontrola zdrojov: nahradené ' + (g.turns_replaced || 0) + ', nanovo napísané ' +
          (g.turns_regenerated || 0) + ', skrátené ' + (g.turns_pruned || 0),
        'Grounding guard: replaced ' + (g.turns_replaced || 0) + ', regenerated ' +
          (g.turns_regenerated || 0) + ', pruned ' + (g.turns_pruned || 0));
      var nf = chatMonPairs(data.not_found_reasons);
      chatMonLine(body, 'Dôvody „nenašlo sa“: ' + nf[0], 'Not-found reasons: ' + nf[1]);
      var er = chatMonPairs(data.errors);
      chatMonLine(body, 'Chyby podľa kódu: ' + er[0], 'Errors by code: ' + er[1]);
      var s = data.seconds || {};
      var fmt = function (v) { return v === null || v === undefined ? '–' : String(v) + ' s'; };
      chatMonLine(body,
        'Trvanie (posledných ' + (s.samples || 0) + '): p50 ' + fmt(s.p50) + ', p95 ' + fmt(s.p95),
        'Duration (last ' + (s.samples || 0) + '): p50 ' + fmt(s.p50) + ', p95 ' + fmt(s.p95));
    }

    // #709 adoption (admin only): per patient and in total, counts only.
    var ADOPTION_CLIENTS = {
      claude: ['Claude', 'Claude'], chatgpt: ['ChatGPT', 'ChatGPT'],
      loopback: ['počítač', 'desktop'], bearer: ['token', 'token'],
      stdio: ['stdio', 'stdio'], other: ['iný', 'other']
    };
    var ADOPTION_RESULTS = {
      answered: ['odpovedané', 'answered'], not_found: ['nenájdené', 'not found'],
      refused: ['odmietnuté', 'refused'], error: ['chyba', 'error']
    };
    var ADOPTION_FUNNEL = [
      ['drive_connected_at', 'Drive', 'Drive'],
      ['first_document_at', 'dokument', 'document'],
      ['first_oauth_mcp_at', 'MCP', 'MCP'],
      ['first_chat_at', 'chat', 'chat']
    ];

    function adoptionPairs(obj, labels) {
      var sk = [], en = [];
      Object.keys(obj || {}).forEach(function (k) {
        var l = labels[k] || [k, k];
        sk.push(l[0] + ' ' + obj[k]);
        en.push(l[1] + ' ' + obj[k]);
      });
      return [sk.join(', ') || '–', en.join(', ') || '–'];
    }

    function adoptionCell(row, sk, en) {
      var td = document.createElement('td');
      setI18n(td, sk, en);
      row.appendChild(td);
      return td;
    }

    function renderAdoption(data) {
      var totalsEl = document.getElementById('adoption-totals');
      var body = document.getElementById('adoption-body');
      if (!totalsEl || !body || !data) return;
      var t = data.totals || {};
      var rate = t.error_rate == null ? '–' : (Math.round(t.error_rate * 1000) / 10) + ' %';
      var top = (t.top_tools || []).map(function (x) { return x.tool + ' ' + x.calls; }).join(', ') || '–';
      setI18n(totalsEl,
        'Aktívni používatelia: 7 dní ' + (t.wau || 0) + ', 30 dní ' + (t.mau || 0) +
          '. MCP volania ľudí: ' + (t.mcp_calls || 0) + ' (chybovosť ' + rate + '). Otázky v chate: ' +
          (t.chat_turns || 0) + '. Najčastejšie nástroje: ' + top + '.',
        'Active users: 7 days ' + (t.wau || 0) + ', 30 days ' + (t.mau || 0) +
          '. People’s MCP calls: ' + (t.mcp_calls || 0) + ' (error rate ' + rate + '). Chat questions: ' +
          (t.chat_turns || 0) + '. Top tools: ' + top + '.');
      clearEl(body);
      var patients = data.patients || [];
      if (!patients.length) {
        var none = document.createElement('p');
        none.className = 'curated-ops-meta';
        setI18n(none, 'Žiadni aktívni pacienti.', 'No active patients.');
        body.appendChild(none);
        return;
      }
      var weeks = data.weeks || [];
      var wrap = document.createElement('div');
      wrap.className = 'adoption-wrap';
      wrap.setAttribute('tabindex', '0');
      wrap.setAttribute('role', 'region');
      wrap.setAttribute('aria-label', dashLang === 'en' ? 'Adoption by patient' : 'Adopcia podľa pacienta');
      var table = document.createElement('table');
      table.className = 'adoption-table';
      var head = document.createElement('tr');
      [['Pacient', 'Patient'], ['Aktívne dni po týždňoch', 'Active days per week'],
       ['MCP podľa klienta', 'MCP by client'], ['Chat', 'Chat'],
       ['Dashboard', 'Dashboard'], ['Lievik', 'Funnel']].forEach(function (h) {
        var th = document.createElement('th');
        th.scope = 'col';
        setI18n(th, h[0], h[1]);
        head.appendChild(th);
      });
      var thead = document.createElement('thead');
      thead.appendChild(head);
      table.appendChild(thead);
      var tbody = document.createElement('tbody');
      patients.forEach(function (p) {
        var row = document.createElement('tr');
        var who = document.createElement('td');
        var name = document.createElement('div');
        name.className = 'adoption-name';
        name.textContent = p.display_name || p.slug || '–';
        who.appendChild(name);
        var meta = document.createElement('div');
        meta.className = 'curated-ops-meta';
        setI18n(meta,
          (p.slug || '') + ', ' + (p.patient_type || '') + (p.trial ? ', skúšobný' : '') +
            ', od ' + fmtDate(p.created_at, 'sk'),
          (p.slug || '') + ', ' + (p.patient_type || '') + (p.trial ? ', trial' : '') +
            ', since ' + fmtDate(p.created_at, 'en'));
        who.appendChild(meta);
        row.appendChild(who);
        // inline bars: one per ISO week, height = active days of 7
        var barsTd = document.createElement('td');
        var bars = document.createElement('div');
        bars.className = 'adoption-bars';
        var days = p.weekly_active_days || [];
        days.forEach(function (n, i) {
          var bar = document.createElement('span');
          bar.className = 'adoption-bar' + (n ? '' : ' is-empty');
          bar.style.height = Math.max(8, Math.round(Math.min(7, n) / 7 * 100)) + '%';
          bar.title = (weeks[i] || '') + ': ' + n;
          bars.appendChild(bar);
        });
        bars.setAttribute('aria-hidden', 'true');
        barsTd.appendChild(bars);
        var barsText = document.createElement('span');
        barsText.className = 'curated-ops-meta';
        barsText.textContent = days.join(', ');
        barsTd.appendChild(barsText);
        row.appendChild(barsTd);
        var mcp = adoptionPairs(p.mcp_by_client, ADOPTION_CLIENTS);
        adoptionCell(row, mcp[0], mcp[1]);
        var chat = adoptionPairs(p.chat_by_result, ADOPTION_RESULTS);
        adoptionCell(row, chat[0], chat[1]);
        var u = p.usage || {};
        adoptionCell(row,
          'návštevy ' + (u.session || 0) + ', detail ' + (u.doc_detail_open || 0) +
            ', náhľad ' + (u.quicklook_open || 0) + ', nahrané ' + (u.upload_file || 0) +
            ', export ' + (u.export || 0) + ', e-mail ' + (u.inbound_mail_filed || 0),
          'sessions ' + (u.session || 0) + ', detail ' + (u.doc_detail_open || 0) +
            ', quick look ' + (u.quicklook_open || 0) + ', uploads ' + (u.upload_file || 0) +
            ', export ' + (u.export || 0) + ', e-mail ' + (u.inbound_mail_filed || 0));
        var f = p.funnel || {};
        var funnelTd = document.createElement('td');
        ADOPTION_FUNNEL.forEach(function (step) {
          var item = document.createElement('span');
          item.className = 'adoption-step';
          var mark = document.createElement('span');
          mark.className = 'step-mark' + (f[step[0]] ? ' done' : '');
          mark.setAttribute('aria-hidden', 'true');
          item.appendChild(mark);
          var label = document.createElement('span');
          var when = dayBoth(f[step[0]]);
          setI18n(label, step[1] + ' ' + when[0], step[2] + ' ' + when[1]);
          item.appendChild(label);
          funnelTd.appendChild(item);
        });
        var w2 = document.createElement('span');
        w2.className = 'adoption-step';
        var w2v = f.active_week2;
        setI18n(w2,
          '2. týždeň: ' + (w2v === true ? 'aktívny' : w2v === false ? 'nie' : 'ešte nie je'),
          'week 2: ' + (w2v === true ? 'active' : w2v === false ? 'no' : 'not yet'));
        funnelTd.appendChild(w2);
        row.appendChild(funnelTd);
        tbody.appendChild(row);
      });
      table.appendChild(tbody);
      wrap.appendChild(table);
      body.appendChild(wrap);
    }

    // #950 phase 3: time-to-value funnel of welcome@ trials (counts and
    // median durations only; no ids, addresses, names or files).
    var TRIAL_FUNNEL_STEPS = {
      received: ['Prijatý mail', 'Mail received'],
      first_reply: ['Prvá odpoveď', 'First reply'],
      signed_in: ['Prihlásenie', 'Signed in'],
      first_doc_ready: ['Prvý dokument pripravený', 'First document ready'],
      first_mcp_call: ['Prvé volanie AI', 'First AI call'],
      drive_connected: ['Pripojený Drive', 'Drive connected']
    };

    function funnelDuration(s) {
      if (s === null || s === undefined) return '–';
      if (s < 120) return s + ' s';
      if (s < 7200) return Math.round(s / 60) + ' min';
      if (s < 172800) return Math.round(s / 3600) + ' h';
      return Math.round(s / 86400) + ' d';
    }

    function renderTrialFunnel(body, funnel) {
      if (!funnel || !funnel.trials) return;
      var head = document.createElement('p');
      head.className = 'curated-ops-meta';
      setI18n(head,
        'Skúšobné účty (welcome@): ' + funnel.trials + ', presunuté do Drive: ' + (funnel.converted || 0) +
          ', mail „pripravené“: ' + (funnel.ready_mail_sent || 0) + '.',
        'Trials (welcome@): ' + funnel.trials + ', moved to Drive: ' + (funnel.converted || 0) +
          ', "ready" mails: ' + (funnel.ready_mail_sent || 0) + '.');
      body.appendChild(head);
      var table = document.createElement('table');
      table.className = 'inbound-admin-table';
      var tr = document.createElement('tr');
      [['Krok', 'Step'], ['Počet', 'Count'], ['Medián od mailu', 'Median from mail'],
        ['Medián od predch.', 'Median from previous']].forEach(function (h) {
        var th = document.createElement('th');
        setI18n(th, h[0], h[1]);
        tr.appendChild(th);
      });
      table.appendChild(tr);
      (funnel.steps || []).forEach(function (st) {
        var row = document.createElement('tr');
        var label = TRIAL_FUNNEL_STEPS[st.step] || [st.step, st.step];
        [label, [String(st.count), String(st.count)],
          [funnelDuration(st.median_s_from_received), funnelDuration(st.median_s_from_received)],
          [funnelDuration(st.median_s_from_previous), funnelDuration(st.median_s_from_previous)]
        ].forEach(function (cell) {
          var td = document.createElement('td');
          setI18n(td, cell[0], cell[1]);
          row.appendChild(td);
        });
        table.appendChild(row);
      });
      body.appendChild(table);
    }

    function renderInboundUnmatched(data) {
      var totalsEl = document.getElementById('inbound-admin-totals');
      var body = document.getElementById('inbound-admin-body');
      if (!totalsEl || !body) return;
      var t = (data && data.totals) || {};
      var unmatched = (t.unmatched_unknown_sender || 0) + (t.unmatched_auth_failed || 0);
      var badTotal = (t.unknown_token || 0) + (t.inactive_token || 0) + (t.lapsed_token || 0);
      var bad = (data && data.bad_tokens) || {};
      setI18n(totalsEl,
        (data && data.enabled ? 'Príjem pošty je zapnutý. ' : 'Príjem pošty je vypnutý (chýba tajomstvo webhooku). ') +
          'Zaradené správy: ' + (t.mails_filed || 0) + ', prijaté súbory: ' + (t.files_accepted || 0) +
          ', nezaradené: ' + unmatched + ', neznáma adresa: ' + badTotal +
          ' (za poslednú hodinu: ' + (bad.last_hour || 0) + ').',
        (data && data.enabled ? 'Receiving mail is on. ' : 'Receiving mail is off (no webhook secret). ') +
          'Filed mails: ' + (t.mails_filed || 0) + ', files accepted: ' + (t.files_accepted || 0) +
          ', unmatched: ' + unmatched + ', unknown address: ' + badTotal +
          ' (last hour: ' + (bad.last_hour || 0) + ').');
      clearEl(body);
      // #952: durable queue (counts survive restarts). download_expired = the
      // attachments waited longer than Brevo keeps them; nothing was filed.
      var jobs = data && data.jobs;
      if (jobs) {
        var fr = jobs.failed_reasons || {};
        // attempts used up: generic errors plus the temporary codes that never
        // cleared (rate limit, download, Drive, missing API key)
        var usedUp = ['max_attempts', 'rate_limited', 'fetch_failed', 'store_failed', 'no_api_key']
          .reduce(function (n, k) { return n + (fr[k] || 0); }, 0);
        var jobLine = document.createElement('p');
        jobLine.className = 'curated-ops-meta';
        setI18n(jobLine,
          'Fronta: čaká ' + (jobs.pending || 0) + ', spracúva sa ' + (jobs.processing || 0) +
            ', hotové ' + (jobs.done || 0) + ', zlyhalo ' + (jobs.failed || 0) +
            ' (prílohy expirovali: ' + (fr.download_expired || 0) + ', limit pokusov: ' + usedUp + ').',
          'Queue: pending ' + (jobs.pending || 0) + ', processing ' + (jobs.processing || 0) +
            ', done ' + (jobs.done || 0) + ', failed ' + (jobs.failed || 0) +
            ' (attachments expired: ' + (fr.download_expired || 0) + ', attempts used up: ' + usedUp + ').');
        body.appendChild(jobLine);
      }
      // #950: alert codes (counts only). claimed_address_refusals_high = one
      // patient address kept getting more unverified mail than it can hold, so
      // Brevo batches were refused (503, retried later; nothing is dropped).
      // Likely a forgery flood on that address.
      var alerts = (data && data.alerts) || {};
      var refusals = alerts.claimed_address_refusals_high || 0;
      if (refusals) {
        var alertLine = document.createElement('p');
        alertLine.className = 'curated-ops-meta inbound-alert';
        setI18n(alertLine,
          'Upozornenie: adresa pacienta opakovane dostáva viac neoverenej pošty, než unesie; dávky sa odmietajú a Brevo ich zopakuje, nič sa nezahodí (' + refusals + '×, kód claimed_address_refusals_high).',
          'Alert: a patient address keeps getting more unverified mail than it can hold; batches are refused and Brevo retries them, nothing is dropped (' + refusals + '×, code claimed_address_refusals_high).');
        body.appendChild(alertLine);
      }
      // #950 short tokens: many mails to unknown / inactive / lapsed addresses
      // within an hour, all addresses together; likely someone guessing tokens.
      var badHigh = alerts.bad_tokens_high || 0;
      if (badHigh) {
        var badLine = document.createElement('p');
        badLine.className = 'curated-ops-meta inbound-alert';
        setI18n(badLine,
          'Upozornenie: veľa pošty na neexistujúce adresy za hodinu (možné hádanie adries); nič sa neuložilo ani neodoslalo (' + badHigh + '×, kód bad_tokens_high).',
          'Alert: many mails to unknown addresses within an hour (possible address guessing); nothing was stored or sent (' + badHigh + '×, code bad_tokens_high).');
        body.appendChild(badLine);
      }
      renderTrialFunnel(body, data && data.trial_funnel);
      // #950 quarantine: pending bytes against its own budget, and the retained
      // bytes of rejected / expired items a future lifecycle purge would free.
      var q = data && data.quarantine;
      if (q && q.enabled) {
        var mb = function (n) { return (Number(n || 0) / 1048576).toFixed(1) + ' MB'; };
        var qLine = document.createElement('p');
        qLine.className = 'curated-ops-meta';
        setI18n(qLine,
          'Karanténa: čaká ' + mb(q.pending_bytes) + ' z ' + mb(q.pending_budget_bytes) + '; odmietnuté a vypršané zaberajú ' + mb(q.retained_bytes) + ' (nič sa nemaže).',
          'Quarantine: pending ' + mb(q.pending_bytes) + ' of ' + mb(q.pending_budget_bytes) + '; rejected and expired hold ' + mb(q.retained_bytes) + ' (nothing is deleted).');
        body.appendChild(qLine);
      }
      var senders = (data && data.senders) || [];
      if (!senders.length) {
        var empty = document.createElement('p');
        empty.className = 'curated-ops-meta';
        setI18n(empty, 'Žiadni nepriradení odosielatelia.', 'No unmatched senders.');
        body.appendChild(empty);
        return;
      }
      var table = document.createElement('table');
      table.className = 'inbound-admin-table';
      var head = document.createElement('tr');
      [['Odosielateľ (odtlačok)', 'Sender (hash)'], ['Pacient', 'Patient'], ['Správy', 'Mails'],
        ['Súbory', 'Files'], ['Dôvod', 'Reason'], ['Naposledy', 'Last']].forEach(function (h) {
        var th = document.createElement('th');
        setI18n(th, h[0], h[1]);
        head.appendChild(th);
      });
      table.appendChild(head);
      senders.forEach(function (s) {
        var tr = document.createElement('tr');
        var reasons = Object.keys(s.reasons || {}).map(function (code) {
          var r = INBOUND_REASON_TEXT[code] || [code, code];
          return [r[0] + ' ' + s.reasons[code], r[1] + ' ' + s.reasons[code]];
        });
        var when = timeBoth(s.last_at);
        [[s.sender_hash, s.sender_hash], [s.patient, s.patient], [String(s.mails), String(s.mails)],
          [String(s.files), String(s.files)],
          [reasons.map(function (r) { return r[0]; }).join(', '), reasons.map(function (r) { return r[1]; }).join(', ')],
          when].forEach(function (cell) {
          var td = document.createElement('td');
          setI18n(td, String(cell[0] || ''), String(cell[1] || ''));
          tr.appendChild(td);
        });
        table.appendChild(tr);
      });
      body.appendChild(table);
    }

    // ── Patient selector ────────────────────────────────────────────────

    var adminPatientIds = new Set();
    var sharedPatientIds = new Set();  // #1173: shared with me read-only
    var isAdminMode = false;
    var isSharedMode = false;
    // #411: caller is global admin (DASHBOARD_ADMIN_EMAILS / static bearer).
    // Distinct from `isAdminMode` which means "current selected patient is one
    // I'm admin-viewing read-only". The leaderboard widget on the analytics
    // panel hides itself unless this is true.
    var isGlobalAdmin = false;

    function patientLabel(p) {
      return loc(p, 'display_name') + (p.is_active ? '' : (dashLang === 'sk' ? ' (archivovaný)' : ' (archived)'));
    }

    /** After a language switch: the names in the patient selector follow it. */
    function relabelPatients() {
      var select = document.getElementById('patient-select');
      if (!select) return;
      Array.prototype.forEach.call(select.options, function(opt) {
        var p = patientsCache.find(function(x) { return x.patient_id === opt.value; });
        if (p) opt.textContent = patientLabel(p);
      });
    }

    async function loadPatients() {
      try {
        var data;
        if (DEMO) {
          data = await apiFetch('/api/patients');
        } else {
          var resp = await fetch('/api/patients', {
            credentials: 'same-origin'
          });
          if (resp.status === 401) { logout(); return; }
          if (!resp.ok) return;
          data = await resp.json();
        }
        patientsListOk = true;

        // Handle both new format {own, admin} and legacy array format
        var ownPatients = data.own || data;
        // #1173: patients shared with me read-only (accepted invitations)
        var sharedPatients = data.shared || [];
        sharedPatientIds = new Set(sharedPatients.map(function(p) { return p.patient_id; }));
        var adminPatients = (data.admin || []).filter(function(p) { return !sharedPatientIds.has(p.patient_id); });
        var isAdmin = data.is_admin || false;
        isGlobalAdmin = isAdmin;
        chatEnabled = !!data.chat_enabled;  // #1023: the server's CHAT_ENABLED
        withingsPatientIds = new Set(data.withings_patients || []);  // #1306
        geneticsPatientIds = new Set(data.genetics_patients || []);  // #1459
        applyServerLang(data.ui_lang, data.ui_lang_source);
        applyMailPref(data.lifecycle_mails, data.tips);  // #1136 phase 2

        // Build combined cache (own + shared + admin)
        patientsCache = ownPatients.concat(sharedPatients, adminPatients);
        adminPatientIds = new Set(adminPatients.map(function(p) { return p.patient_id; }));

        var select = document.getElementById('patient-select');
        clearEl(select);
        select.disabled = patientsCache.length === 0;
        if (patientsCache.length === 0) {
          // an empty disabled selector; the page itself offers "Create patient"
          // #1159: a remembered id of another session is no patient of this one.
          currentPatientId = '';
          isAdminMode = false;
          await loadOffers();  // #1173: an invitee without patients sees the offer card
          return;
        }

        // Render own patients
        ownPatients.forEach(function(p) {
          var opt = document.createElement('option');
          opt.value = p.patient_id;
          opt.textContent = patientLabel(p);
          select.appendChild(opt);
        });

        // #1173: separator + patients shared with me (read-only)
        if (sharedPatients.length > 0) {
          var shSep = document.createElement('option');
          shSep.disabled = true;
          shSep.textContent = dashLang === 'sk' ? '── Zdieľané so mnou (len na čítanie) ──' : '── Shared with me (read-only) ──';
          select.appendChild(shSep);
          sharedPatients.forEach(function(p) {
            var opt = document.createElement('option');
            opt.value = p.patient_id;
            opt.textContent = patientLabel(p);
            select.appendChild(opt);
          });
        }

        // Render admin separator + admin patients (read-only)
        if (isAdmin && adminPatients.length > 0) {
          var sep = document.createElement('option');
          sep.disabled = true;
          sep.textContent = dashLang === 'sk' ? '── Pacienti iných opatrovateľov ──' : '── Other caregivers\' patients ──';
          select.appendChild(sep);
          adminPatients.forEach(function(p) {
            var opt = document.createElement('option');
            opt.value = p.patient_id;
            opt.textContent = patientLabel(p);
            select.appendChild(opt);
          });
        }

        // The once-a-year action is the last option, not a button (U-001)
        if (!DEMO) {
          var add = document.createElement('option');
          add.value = ADD_PATIENT_OPTION;
          select.appendChild(setI18n(add, 'Pridať pacienta', 'Add patient'));
        }

        // Restore selection from localStorage or default to first
        if (currentPatientId && patientsCache.some(function(p) {
          return p.patient_id === currentPatientId;
        })) {
          select.value = currentPatientId;
        } else {
          currentPatientId = patientsCache.length > 0 ? patientsCache[0].patient_id : '';
          select.value = currentPatientId;
          localStorage.setItem('oncofiles_patient_id', currentPatientId);
        }
        await loadOffers();  // #1173: sharing offers of this account (hidden while none)
        updateAdminMode();
        updateArchiveButton();
      } catch (e) {
        console.warn('Failed to load patients:', e);
      }
    }

    function updateAdminMode() {
      // #1173: a patient shared with me is read-only exactly like an admin's
      // view (every write control hidden; the server refuses them anyway).
      isSharedMode = sharedPatientIds.has(currentPatientId);
      isAdminMode = adminPatientIds.has(currentPatientId) || isSharedMode;
      // Show/hide admin read-only banner
      var banner = document.getElementById('admin-readonly-banner');
      if (banner) banner.hidden = !(isAdminMode && !isSharedMode);
      var sharedBanner = document.getElementById('shared-readonly-banner');
      if (sharedBanner) sharedBanner.hidden = !isSharedMode;
      // #856/#1173: the export is for the owner only (the server refuses a viewer)
      var exportBtn = document.getElementById('patient-export-btn');
      if (exportBtn) exportBtn.hidden = isSharedMode;
      var dataRights = document.getElementById('data-rights-card');
      if (dataRights) dataRights.hidden = isSharedMode;
      if (isAdminMode) { hideMembersCard(); hideLinksBlock(); hideSourcesCard(); hideKeysCard(); hideAssistantsCard(); }
      if (isAdminMode) hideHealthFactsCard();  // #1562: owner only
      // Disable modify controls in admin mode
      var archiveBtn = document.getElementById('archive-patient-btn');
      if (archiveBtn) archiveBtn.hidden = isAdminMode;
      // #921: an admin's read-only view cannot add documents (the server refuses too).
      var uploadBtn = document.getElementById('upload-btn');
      if (uploadBtn) uploadBtn.hidden = isAdminMode;
      if (isAdminMode) closeUploadPanel();
      // #950: the document e-mail address is the caregiver's (a write credential).
      if (isAdminMode) { hideInboundCard(); inboundFor = null; }
      // #1172: the first steps are the caregiver's own checklist (the server refuses an admin).
      if (isAdminMode) hideOnboardingCard();
      // #856: only the caregiver disconnects Drive (the server refuses an admin too).
      syncDriveDisconnect();
      syncDrivePrompt();
      dataRightsStatus('', '');
      // #1023: the chat is the caregiver's only (an admin's read-only view has none).
      updateChatVisibility();
      renderRecordCard();  // #1557: whose record this is (owner only)
      renderDetailsCard();
    }

    // ── Patient details (the owner's settings) ──────────────────────────────
    // Name, date of birth and record type. Read only when the row is opened,
    // for the patient selected then; only the fields the person changed are
    // sent. An assistant cannot change them (tools.patient).
    var detailsShown = null;  // {patient_id, name, date_of_birth, patient_type} in the form

    function detailsStatus(sk, en) {
      var el = document.getElementById('details-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function fillDetails(data) {
      detailsShown = data;
      document.getElementById('details-name').value = data ? data.name : '';
      document.getElementById('details-dob').value = data ? data.date_of_birth : '';
      document.getElementById('details-type').value = data ? data.patient_type : 'oncology';
      document.getElementById('details-save-btn').disabled = !data;
      document.getElementById('details-readme-note').hidden = !(data && data.drive_readme);
    }

    function renderDetailsCard() {
      var card = document.getElementById('details-card');
      if (!card) return;
      var own = patientsCache.some(function (x) { return x.patient_id === currentPatientId; });
      card.hidden = !own || isAdminMode;
      if (!card.hidden && detailsShown && detailsShown.patient_id === currentPatientId) return;
      fillDetails(null);
      detailsStatus('', '');
      if (!card.hidden && card.querySelector('details').open) loadDetails();
    }

    async function loadDetails() {
      var pid = currentPatientId;
      if (!pid || isAdminMode || (detailsShown && detailsShown.patient_id === pid)) return;
      try {
        var data = await apiFetch('/api/patient-details');
        if (pid !== currentPatientId) return;  // another patient was chosen meanwhile
        fillDetails({ patient_id: pid, name: loc(data, 'name') || '', date_of_birth: data.date_of_birth || '',
          patient_type: data.patient_type, drive_readme: !!data.drive_readme });
        detailsStatus('', '');
      } catch (e) {
        if (pid === currentPatientId) detailsStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    async function savePatientDetails() {
      if (isAdminMode || !detailsShown || detailsShown.patient_id !== currentPatientId) return;
      var pid = currentPatientId;
      var now = {
        name: document.getElementById('details-name').value.trim(),
        date_of_birth: document.getElementById('details-dob').value,
        patient_type: document.getElementById('details-type').value
      };
      var body = { patient_id: pid };
      Object.keys(now).forEach(function (k) { if (now[k] !== detailsShown[k]) body[k] = now[k]; });
      var btn = document.getElementById('details-save-btn');
      btn.disabled = true;
      try {
        var resp = await fetch('/api/patient-details', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body)
        });
        if (resp.status === 401) { logout(); return; }
        var data = null;
        try { data = await resp.json(); } catch (e) { data = null; }
        if (pid !== currentPatientId) return;
        btn.disabled = false;
        if (!resp.ok || !data) {
          if (data && data.field === 'name') detailsStatus('Zadajte meno pacienta.', 'Enter the patient name.');
          else if (data && data.field === 'date_of_birth') {
            detailsStatus('Zadajte skutočný dátum narodenia, ktorý nie je v budúcnosti.', 'Enter a real date of birth that is not in the future.');
          } else detailsStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
          return;
        }
        fillDetails({ patient_id: pid, name: data.name, date_of_birth: data.date_of_birth, patient_type: data.patient_type,
          drive_readme: !!data.drive_readme });
        detailsStatus('Uložené.', 'Saved.');
        if (body.name !== undefined) await loadPatients();  // the selector shows the name
      } catch (e) {
        if (pid !== currentPatientId) return;
        btn.disabled = false;
        detailsStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    (function () {
      var row = document.querySelector('#details-card details');
      if (row) row.addEventListener('toggle', function () { if (row.open) loadDetails(); });
    })();

    // ── #1557: whose record this is (the owner's settings) ──────────────────
    // An assistant's write lands in a record only when the record says whose
    // it is (self / someone I care for / my child). Set here by the owner,
    // never over MCP. The fields come with the owner's /api/patients entry;
    // POST /api/patient-subject saves them. Hidden in every read-only view.
    // The select names the choice; the default labels themselves live in
    // the subject_kind vocab domain (the server sends record_label_effective).
    var SUBJECT_KIND_TEXT = {
      unknown: ['Nenastavené', 'Not set'],
      self: ['Moje vlastné záznamy', 'My own records'],
      cared_for: ['Blízka osoba, o ktorú sa starám', 'Someone I care for'],
      child: ['Moje dieťa', 'My child']
    };

    function recordStatus(sk, en) {
      var el = document.getElementById('record-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function renderRecordCard() {
      var card = document.getElementById('record-card');
      if (!card) return;
      var p = patientsCache.find(function (x) { return x.patient_id === currentPatientId; }) || null;
      if (!p || isAdminMode || !p.subject_kind || !assistantConnected()) { card.hidden = true; return; }
      var sel = document.getElementById('record-subject');
      if (sel) {
        clearEl(sel);
        ['unknown', 'self', 'cared_for', 'child'].forEach(function (code) {
          var opt = document.createElement('option');
          opt.value = code;
          var t = SUBJECT_KIND_TEXT[code];
          setI18n(opt, t[0], t[1]);
          sel.appendChild(opt);
        });
        sel.value = p.subject_kind;
      }
      var kind = SUBJECT_KIND_TEXT[p.subject_kind] || ['', ''];
      setRowState('record-card', kind[0], kind[1]);
      var label = document.getElementById('record-label');
      if (label) {
        label.value = p.record_label || '';
        if (p.record_label_effective) label.placeholder = loc(p, 'record_label_effective');
      }
      // #1557 (maintainer decision 2026-12-21): the always-visible rule
      var unknownNote = document.getElementById('record-unknown-note');
      if (unknownNote) unknownNote.classList.toggle('is-emphasis', p.subject_kind === 'unknown');
      var lead = document.getElementById('record-lead');
      if (lead) lead.title = p.public_ref || '';  // the reference the assistant sees (U-047)
      recordStatus('', '');
      card.hidden = false;
    }

    /** One coral button per screen: "Add documents" steps back while the first
     *  steps show their own. */
    function syncPrimaryButton() {
      var btn = document.getElementById('upload-btn');
      if (!btn) return;
      var card = document.getElementById('onboarding-card');
      var body = document.getElementById('onboarding-body');
      var taken = !!(card && !card.hidden && body && !body.hidden && card.querySelector('.btn-primary'));
      btn.classList.toggle('btn-primary', !taken);
    }

    /** Whose record this is matters only once an assistant can write into it (U-047). */
    function assistantConnected() {
      var step = onboardingStep('ai_connected');
      return !!(step && step.done) || !!(assistantsData && (assistantsData.grants || []).length);
    }

    /** After the steps and the assistants have loaded: show or hide the card,
     *  never touching a choice the person is making in it. */
    function syncRecordCard() {
      var card = document.getElementById('record-card');
      if (card && (card.hidden || !assistantConnected())) renderRecordCard();
    }

    async function saveRecordSubject() {
      if (isAdminMode || !currentPatientId) return;
      var sel = document.getElementById('record-subject');
      var label = document.getElementById('record-label');
      try {
        var resp = await fetch('/api/patient-subject', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            patient_id: currentPatientId,
            subject_kind: sel ? sel.value : 'unknown',
            record_label: label ? String(label.value || '').trim() : ''
          })
        });
        if (resp.status === 401) { logout(); return; }
        var data = null;
        try { data = await resp.json(); } catch (e) { data = null; }
        if (!resp.ok || !data) {
          if (data && data.field === 'record_label') {
            recordStatus('Označenie má najviac 40 znakov.', 'The label has at most 40 characters.');
          } else {
            recordStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
          }
          return;
        }
        var p = patientsCache.find(function (x) { return x.patient_id === currentPatientId; });
        if (p) {
          p.subject_kind = data.subject_kind;
          p.record_label = data.record_label;
          p.public_ref = data.public_ref;
          p.record_label_effective = data.record_label_effective;
        }
        renderRecordCard();
        recordStatus('Uložené.', 'Saved.');
      } catch (e) {
        recordStatus('Nepodarilo sa to. Skúste to znova neskôr.', 'That did not work. Try again later.');
      }
    }

    var ADD_PATIENT_OPTION = '__add_patient__';

    /** The patient selector: a patient, or "Add patient" (the last option),
     *  which opens the wizard and leaves the selection as it was. */
    function selectPatient(value) {
      if (value !== ADD_PATIENT_OPTION) { switchPatient(value); return; }
      var select = document.getElementById('patient-select');
      if (select) select.value = currentPatientId;
      showOnboarding();
    }

    function switchPatient(patientId) {
      currentPatientId = patientId;
      localStorage.setItem('oncofiles_patient_id', patientId);
      updateAdminMode();
      updateArchiveButton();
      clearAllPatientData();
      // Tile filter, search and open row belong to the previous patient: a
      // "needs attention" filter left over showed an empty list for a patient
      // with none (prod click-through, #917).
      resetDocView();
      loadGermlineBanner();
      refresh();
    }

    // Germline risk banner — #385 Session 3. Hidden unless patient has
    // germline_findings (BRCA1/2, Lynch, Li-Fraumeni etc.). Keeps the red
    // banner narrow: gene names + classification only; full details live in
    // the hereditary-genetics document category.
    async function loadGermlineBanner() {
      var banner = document.getElementById('germline-banner');
      var list = document.getElementById('germline-findings-list');
      if (DEMO || !banner || !list || !currentPatientId) { if (banner) banner.hidden = true; return; }
      try {
        var resp = await fetch('/api/patient-context?patient_id=' + encodeURIComponent(currentPatientId), {
          credentials: 'same-origin'
        });
        if (!resp.ok) { banner.hidden = true; return; }
        var ctx = await resp.json();
        var findings = ctx && ctx.germline_findings;
        if (!findings || Object.keys(findings).length === 0) { banner.hidden = true; return; }
        // Build DOM via textContent only — germline values are user-supplied
        // through update_patient_context and must never be interpolated as HTML.
        while (list.firstChild) list.removeChild(list.firstChild);
        Object.keys(findings).sort().forEach(function(gene) {
          var f = findings[gene] || {};
          if (typeof f !== 'object') return;
          var span = document.createElement('span');
          span.className = 'germline-finding';
          var strong = document.createElement('strong');
          var text = String(gene);
          if (f.classification) text += ' (' + String(f.classification) + ')';
          if (f.variant) text += ' ' + String(f.variant);
          if (f.test_lab) text += ', ' + String(f.test_lab);
          strong.textContent = text;
          span.appendChild(strong);
          list.appendChild(span);
        });
        banner.hidden = false;
        if (typeof applyDashLang === 'function') applyDashLang();
      } catch (e) {
        banner.hidden = true;
      }
    }

    function updateArchiveButton() {
      var btn = document.getElementById('archive-patient-btn');
      if (!btn || !patientsCache) return;
      var p = patientsCache.find(function(x) { return x.patient_id === currentPatientId; });
      if (!p) return;
      if (p.is_active) {
        setI18n(btn, 'Archivovať pacienta', 'Archive patient');
        btn.classList.remove('restore');
      } else {
        setI18n(btn, 'Obnoviť pacienta', 'Restore patient');
        btn.classList.add('restore');
      }
    }

    var archiveArmed = null;

    async function togglePatientArchive() {
      if (!currentPatientId) return;
      var p = patientsCache.find(function(x) { return x.patient_id === currentPatientId; });
      if (!p) return;
      var btn = document.getElementById('archive-patient-btn');
      var newActive = !p.is_active;
      // Two-step confirm without a browser dialog: the first click arms the
      // button for a few seconds, the second one does it.
      if (archiveArmed !== currentPatientId) {
        archiveArmed = currentPatientId;
        if (btn) {
          btn.classList.add('armed');
          setI18n(btn, newActive ? 'Naozaj obnoviť? Kliknite znova' : 'Naozaj archivovať? Kliknite znova',
            newActive ? 'Really restore? Click again' : 'Really archive? Click again');
        }
        setTimeout(function() {
          if (archiveArmed === null) return;
          archiveArmed = null;
          if (btn) btn.classList.remove('armed');
          updateArchiveButton();
        }, 6000);
        return;
      }
      archiveArmed = null;
      if (btn) btn.classList.remove('armed');
      try {
        var resp = await fetch('/api/patients/' + currentPatientId, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ is_active: newActive })
        });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        await loadPatients();
        updateArchiveButton();
      } catch (e) {
        console.error('Archive/restore failed:', e);
        updateArchiveButton();
        showError(dashLang === 'sk' ? 'Stav pacienta sa nepodarilo zmeniť.' : 'The patient status could not be changed.');
      }
    }

    function clearAllPatientData() {
      // Nothing of the previous patient lingers: the page is the skeleton again
      // until everything above the list has answered for the new one.
      showPageSkeleton();
      // the chat and the brief stay open for the next patient; the rest may not be there
      if (pageWanted !== 'chat' && pageWanted !== 'brief') pageWanted = 'docs';
      pageScroll = {};
      docsData = [];
      deepLinkDoc = null;
      docsSignature = '';
      activityData = null;
      hideInboundCard();
      inboundFor = null;
      hideOnboardingCard();
      hideSourcesCard();
      resetChat();
      tableMessage('Načítavam…', 'Loading…');
      var countEl = document.getElementById('docs-count');
      if (countEl) countEl.textContent = '';
      var note = document.getElementById('progress-note');
      if (note) note.hidden = true;
      var act = document.getElementById('activity-rows');
      if (act) clearEl(act);
    }

    // ── Onboarding wizard ───────────────────────────────────────────────

    var wizardPatientId = '';
    var wizardPatientUuid = '';  // UUID from POST /api/patients; token rows key on it
    var wizardExisting = false;  // Drive for a patient that already exists: no "patient created" at the end
    var wizardCurrentStep = 1;
    var wizardPatientType = '';  // oncology | general, '' when unknown (#853 confirmation text)
    var wizardPatientName = '';  // display name, for the default new folder name

    // Shown in step 2 when POST /api/patients reports context_saved: false:
    // the patient exists, but type / birth date were not stored (#824).
    // The text is static markup (data-sk / data-en); only visibility changes.
    function setWizardContextWarning(visible) {
      var el = document.getElementById('wiz-context-warning');
      if (!el) return;
      el.textContent = el.getAttribute(dashLang === 'sk' ? 'data-sk' : 'data-en');
      el.hidden = !visible;
    }

    // ── The "More" menu (language, archive, settings, report, sign out) ──
    function setAccountMenu(open) {
      var menu = document.getElementById('account-menu');
      var btn = document.getElementById('account-btn');
      if (!menu || !btn) return;
      menu.hidden = !open;
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    function toggleAccountMenu() {
      var menu = document.getElementById('account-menu');
      if (menu) setAccountMenu(menu.hidden);
    }
    // An item closes the menu, except the language and the armed archive click.
    document.addEventListener('click', function(e) {
      var menu = document.getElementById('account-menu');
      if (!menu || menu.hidden || !e.target.closest || e.target.closest('#account-btn')) return;
      if (e.target.closest('#account-menu') &&
          (!e.target.closest('.menu-item') || e.target.closest('#archive-patient-btn'))) return;
      setAccountMenu(false);
    });

    // ── Settings and connections (collapsed, B10) ──
    // Mails and the connector link here: #settings opens the section, a card's
    // own id opens it and moves to that card (openSettingsAnchor).
    var SETTINGS_ANCHORS = ['settings', 'mail-pref', 'assistants-card', 'details-card', 'record-card', 'keys-card', 'members-card',
      'inbound-card', 'sources-card', 'apple-health-card', 'withings-card', 'artifacts-card', 'data-rights-card'];
    var settingsPending = null;  // an anchor waiting until its card has loaded
    var listPending = false;  // opened from a link to a filtered list (#filter=…)

    function parseSettingsHash(hash) {
      var id = String(hash || '').replace(/^#/, '');
      return SETTINGS_ANCHORS.indexOf(id) === -1 ? null : id;
    }

    /** Open the section and move to a card in it (to the section while the card is hidden). */
    function openSettingsAnchor(id) {
      var box = document.getElementById('settings');
      if (!box) return;
      box.open = true;
      var card = id && id !== 'settings' ? document.getElementById(id) : null;
      var target = card && !card.hidden ? card : box;
      var row = target === card && card.querySelector ? card.querySelector('details') : null;
      if (row) row.open = true;
      if (target.scrollIntoView) target.scrollIntoView({ block: 'start' });
    }

    /** The short state at the right of a settings row; empty when the page does not know one. */
    function setRowState(cardId, sk, en) {
      var el = document.querySelector('#' + cardId + ' .set-state');
      if (el) setI18n(el, sk || '', en || '');
    }

    function setRowCount(cardId, n) { setRowState(cardId, n ? String(n) : '', n ? String(n) : ''); }

    function openSettings() {
      if (ADMIN_PAGE) { location.href = '/dashboard#settings'; return; }
      openSettingsAnchor('settings');
      var head = document.querySelector('#settings > summary');
      if (head && head.focus) head.focus({ preventScroll: true });
    }

    /** Go where the link that opened the page points, once the cards are shown.
     *  `last` = every card has loaded: move to the card itself, once. */
    function openPendingSettings(last) {
      if (listPending) { listPending = false; showDocList(); }
      if (!settingsPending) return;
      openSettingsAnchor(settingsPending);
      if (last) settingsPending = null;
    }

    // ── The Drive prompt: one row, one place (U-049) ──
    function driveConnected() {
      var gs = (window._lastStatus && window._lastStatus.google_services) || {};
      return !!(gs.drive && (gs.folder_id || gs.folder_name));
    }

    function syncDrivePrompt() {
      var row = document.getElementById('gdrive-connect-bar');
      syncPrimaryButton();
      if (row) row.hidden = !window._lastStatus || isAdminMode || driveConnected() || onboardingOffersDrive();
    }

    function syncDriveDisconnect() {
      var show = !isAdminMode && driveConnected();
      ['drive-disconnect-btn', 'drive-disconnect-note'].forEach(function (id) {
        var el = document.getElementById(id);
        if (el) el.hidden = !show;
      });
    }

    function showGdriveSetup() {
      // Open wizard Step 2 directly for the current patient (skip patient creation)
      var pid = currentPatientId;
      if (!pid) return;
      if (onboardingBlocked()) { showOnboardingClosed(null); return; }
      wizardPatientId = pid;
      // #835: the select holds the patient's UUID; keep it so "Go to Dashboard"
      // re-selects this patient by UUID, never by slug.
      wizardPatientUuid = pid;
      wizardExisting = true;
      wizardCurrentStep = 2;
      var current = patientsCache.find(function(x) { return x.patient_id === pid; });
      wizardPatientName = (current && current.display_name) || '';
      wizardPatientType = (current && current.patient_type) || '';
      document.getElementById('wiz-folder-link').value = '';  // a pasted link wins, so never keep a stale one
      for (var i = 1; i <= 4; i++) {
        document.getElementById('wiz-step-' + i).hidden = i !== 2;
      }
      // Check if patient already has drive scope — skip to folder selection
      var gs = window._lastStatus && window._lastStatus.google_services;
      if (gs && gs.drive) {
        document.getElementById('wiz-step2-auth').hidden = true;
        document.getElementById('wiz-step2-folder').hidden = false;
        document.getElementById('wiz-step2-auth-done').hidden = false;
        var statusEl = document.getElementById('wiz-step2-status');
        if (statusEl) statusEl.hidden = true;
        wizardStep2LoadFolders();
      } else {
        document.getElementById('wiz-step2-auth').hidden = false;
        document.getElementById('wiz-step2-folder').hidden = true;
        document.getElementById('wiz-step2-auth-done').hidden = true;
        var statusEl = document.getElementById('wiz-step2-status');
        if (statusEl) statusEl.hidden = true;
      }
      setWizardContextWarning(false);
      updateWizardDots();
      openDialog('wizard-overlay');
      wizardScrollTop();
    }

    function showOnboarding() {
      if (onboardingBlocked()) { showOnboardingClosed(null); return; }
      syncAccountNote();
      var firstVisit = document.getElementById('wiz-first-visit');
      if (firstVisit) firstVisit.hidden = true;  // only maybeStartFirstVisit shows it
      wizardPatientId = '';
      wizardPatientUuid = '';
      wizardExisting = false;
      wizardCurrentStep = 1;
      wizardPatientType = '';
      wizardPatientName = '';
      setWizardContextWarning(false);
      // Reset form fields
      document.getElementById('wiz-name').value = '';
      document.getElementById('wiz-id').value = '';
      // no type is preselected: the person says which one it is
      document.querySelectorAll('input[name="wiz-type"]').forEach(function (r) { r.checked = false; });
      wizardTypeChanged();
      document.getElementById('wiz-id-field').hidden = !isGlobalAdmin;
      document.getElementById('wiz-dob').value = '';
      document.getElementById('wiz-diagnosis').value = '';
      document.getElementById('wiz-email').value = '';
      // Security review 2026-12-15: only an admin may name another caregiver
      // (the server refuses it for everyone else); the field is hidden then.
      var emailField = document.getElementById('wiz-email').closest('.field');
      if (emailField) emailField.hidden = !isGlobalAdmin;
      // #1136: the language of the patient's e-mails starts as the UI language.
      document.getElementById('wiz-lang').value = dashLang === 'en' ? 'en' : 'sk';
      document.getElementById('wiz-consent').checked = false;  // #857: consent is per patient
      document.getElementById('wiz-folder-link').value = '';  // a pasted link wins, so never keep a stale one
      document.getElementById('wiz-step1-error').hidden = true;
      // Show step 1, hide others
      for (var i = 1; i <= 4; i++) {
        document.getElementById('wiz-step-' + i).hidden = i !== 1;
      }
      updateWizardDots();
      openDialog('wizard-overlay');
      wizardScrollTop();
    }

    function wizardType() {
      var picked = document.querySelector('input[name="wiz-type"]:checked');
      return picked ? picked.value : '';
    }

    /** The diagnosis is asked only for oncology, and never required. */
    function wizardTypeChanged() {
      var on = wizardType() === 'oncology';
      document.getElementById('wiz-diagnosis-field').hidden = !on;
      if (!on) document.getElementById('wiz-diagnosis').value = '';
    }

    // #910: a new step starts at its top, so the step indicator is never clipped.
    function wizardScrollTop() {
      var panel = document.querySelector('#wizard-overlay .dialog-body');
      if (panel) panel.scrollTop = 0;
    }

    /** The close button: a patient created in this wizard is shown, else nothing changes. */
    function closeWizard() {
      if (!wizardExisting && wizardCurrentStep > 1) { wizardFinish(); return; }
      hideOnboarding();
    }

    function hideOnboarding() {
      closeDialog('wizard-overlay');
    }

    // #852: server-side onboarding gate. /api/onboarding-status tells this
    // caller the mode and whether it may create a patient / connect Drive /
    // set a folder; when not, an invitation notice replaces the wizard. The
    // server enforces the same rule (403 onboarding_closed), this only spares
    // the user a failing wizard. Unknown (fetch failed) = let the server decide.
    var onboardingStatus = null;

    async function loadOnboardingStatus() {
      if (DEMO) return;
      try {
        var resp = await fetch('/api/onboarding-status', { credentials: 'same-origin' });
        if (resp.ok) onboardingStatus = await resp.json();
      } catch (e) { /* keep null: the server still enforces the gate */ }
    }

    function onboardingBlocked() {
      return !!(onboardingStatus && onboardingStatus.allowed === false);
    }

    // A signed-in caller with no patient yet, while onboarding is open, goes
    // straight into the New Patient wizard (consent step included, #857) with
    // one sentence on the two ways in. Once per browser session, so "Cancel"
    // is not undone by the next reload; never in the demo or in invite/closed.
    var FIRST_VISIT_KEY = 'oncofiles_first_visit_wizard';
    function maybeStartFirstVisit() {
      if (DEMO || patientsCache.length !== 0) return;
      // an invited person answers the invitation first: no dialog over it
      var offers = document.getElementById('offers-card');
      if (offers && !offers.hidden) return;
      if (!onboardingStatus || onboardingStatus.mode !== 'open' || onboardingStatus.allowed !== true) return;
      try {
        if (sessionStorage.getItem(FIRST_VISIT_KEY)) return;
        sessionStorage.setItem(FIRST_VISIT_KEY, '1');
      } catch (e) { /* storage blocked: still show it this once */ }
      showOnboarding();
      var intro = document.getElementById('wiz-first-visit');
      if (intro) intro.hidden = false;
      var byMail = document.getElementById('wiz-first-visit-mail');
      if (byMail) byMail.hidden = !(onboardingStatus && onboardingStatus.inbound_welcome_enabled === true);
    }

    // A refusal body from the server: {error, message_sk, message_en, waitlist_url}.
    function isGateRefusal(resp, data) {
      return resp.status === 403 && data &&
        (data.error === 'onboarding_closed' || data.error === 'legacy_sync_admin_only');
    }

    function gateRefusalText(data) {
      if (data && data.message_sk && data.message_en) {
        return dashLang === 'sk' ? data.message_sk : data.message_en;
      }
      return (data && data.error) || 'Error';
    }

    function showOnboardingClosed(data) {
      // #1110: the block has no inner text in the HTML (only data-sk/data-en),
      // so fill all three from their attributes in the current language before
      // the overlay opens (applyDashLang on load does too; this does not rely on it).
      ['onboarding-closed-title', 'onboarding-closed-text', 'onboarding-closed-waitlist'].forEach(function(id) {
        var el = document.getElementById(id);
        if (el) setI18n(el, el.getAttribute('data-sk'), el.getAttribute('data-en'));
      });
      var text = document.getElementById('onboarding-closed-text');
      if (data && data.message_sk && data.message_en) {
        setI18n(text, data.message_sk, data.message_en);
      }
      var link = document.getElementById('onboarding-closed-waitlist');
      var url = (data && data.waitlist_url) || (onboardingStatus && onboardingStatus.waitlist_url);
      if (url && /^\/(?!\/)/.test(url)) link.setAttribute('href', url);  // same-origin path only
      hideOnboarding();
      openDialog('onboarding-closed-overlay');
    }

    function hideOnboardingClosed() {
      closeDialog('onboarding-closed-overlay');
    }

    function updateWizardDots() {
      for (var i = 1; i <= 4; i++) {
        var dot = document.getElementById('wiz-dot-' + i);
        dot.className = 'wizard-step-dot';
        if (i < wizardCurrentStep) dot.className += ' done';
        else if (i === wizardCurrentStep) dot.className += ' active';
      }
    }

    function wizardGoToStep(step) {
      document.getElementById('wizard-overlay').setAttribute('aria-labelledby', 'wiz-title-' + step);
      for (var i = 1; i <= 4; i++) {
        document.getElementById('wiz-step-' + i).hidden = i !== step;
      }
      wizardCurrentStep = step;
      updateWizardDots();
      wizardScrollTop();
    }

    // The button carries data-sk / data-en; put its own label back in the active language.
    function wizardResetCreateBtn(btn) {
      btn.textContent = btn.getAttribute(dashLang === 'sk' ? 'data-sk' : 'data-en');
    }

    // #857: version of the privacy + terms text the consent checkbox refers to.
    // Must equal oncofiles.patient_consent.CONSENT_VERSION (a test keeps them equal).
    var CONSENT_VERSION = '2026-12-31';  // #1686: problem reports no longer go to GitHub

    async function wizardStep1Submit() {
      var btn = document.getElementById('wiz-create-btn');
      var errEl = document.getElementById('wiz-step1-error');
      errEl.hidden = true;
      wizSetPlain(errEl, '');  // drop data-sk/en of an earlier bilingual error
      btn.disabled = true;
      btn.textContent = dashLang === 'sk' ? 'Vytváram…' : 'Creating…';

      var name = document.getElementById('wiz-name').value.trim();
      // an admin's own choice; empty = the server picks a random one
      var pid = isGlobalAdmin ? document.getElementById('wiz-id').value.trim().toLowerCase() : '';
      var type = wizardType();
      if (!name || !type) {
        if (!name) wizSetBi(errEl, 'Meno pacienta je povinné.', 'The patient name is required.');
        else wizSetBi(errEl, 'Vyberte typ: onkológia alebo všeobecné zdravie.', 'Choose the type: oncology or general health.');
        errEl.hidden = false;
        btn.disabled = false;
        wizardResetCreateBtn(btn);
        return;
      }
      // #853: the curated folder contract needs the birth date (birth-date guard).
      if (!document.getElementById('wiz-dob').value) {
        wizSetBi(errEl,
          'Dátum narodenia je povinný: Zdravomat podľa neho rozpozná, že dátum narodenia nie je dátum dokumentu.',
          'Date of birth is required: Oncofiles uses it so that a birth date is never filed as a document date.');
        errEl.hidden = false;
        btn.disabled = false;
        wizardResetCreateBtn(btn);
        return;
      }

      // #857: the server refuses a patient without this consent as well.
      if (!document.getElementById('wiz-consent').checked) {
        wizSetBi(errEl,
          'Potvrďte prosím súhlas so spracovaním zdravotných údajov tejto osoby.',
          'Please confirm consent to the processing of this person’s health data.');
        errEl.hidden = false;
        btn.disabled = false;
        wizardResetCreateBtn(btn);
        return;
      }

      var body = JSON.stringify({
        consent: true,
        consent_version: CONSENT_VERSION,
        patient_id: pid || null,
        display_name: name,
        patient_type: type,
        date_of_birth: document.getElementById('wiz-dob').value || null,
        diagnosis_summary: document.getElementById('wiz-diagnosis').value.trim() || null,
        caregiver_email: document.getElementById('wiz-email').value.trim() || null,
        preferred_lang: document.getElementById('wiz-lang').value,
        lang: dashLang === 'en' ? 'en' : 'sk'  // #1136: the UI language (fallback)
      });
      async function doCreate() {
        return await fetch('/api/patients', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: body
        });
      }
      try {
        var resp = await doCreate();
        // Auto-retry once on transient server errors (503/500).
        if (resp.status === 503 || resp.status === 500) {
          btn.textContent = dashLang === 'sk' ? 'Skúšam to znova' : 'Trying again';
          await new Promise(function (r) { setTimeout(r, 3500); });
          resp = await doCreate();
        }
        var data = await resp.json();
        if (isGateRefusal(resp, data)) {
          btn.disabled = false;
          wizardResetCreateBtn(btn);
          showOnboardingClosed(data);
          return;
        }
        if (resp.status === 409) {
          wizSetBi(errEl, 'Tento pacient už existuje. Zvoľte iné ID.',
            'This patient already exists. Choose a different ID.');
          errEl.hidden = false;
          btn.disabled = false;
          wizardResetCreateBtn(btn);
          return;
        }
        if (resp.status === 429 && data.message_sk && data.message_en) {
          // #1555: the daily sign-up budget is spent ("try later").
          wizSetBi(errEl, data.message_sk, data.message_en);
          errEl.hidden = false;
          btn.disabled = false;
          wizardResetCreateBtn(btn);
          return;
        }
        if (resp.status === 400 && data.error_sk && data.error_en) {
          // Every refusal carries both texts (#857 consent, #1645 U-073 fields).
          wizSetBi(errEl, data.error_sk, data.error_en);
          errEl.hidden = false;
          btn.disabled = false;
          wizardResetCreateBtn(btn);
          return;
        }
        if (resp.status === 400) {
          // #1645 U-073: never the server's English sentence
          wizSetBi(errEl, 'Skontrolujte zadané údaje a skúste to znova.', 'Check the details and try again.');
          errEl.hidden = false;
          btn.disabled = false;
          wizardResetCreateBtn(btn);
          return;
        }
        if (!resp.ok) {
          wizSetBi(errEl, 'Pacienta sa nepodarilo vytvoriť. Skúste to o minútu znova.',
            'The patient could not be created. Try again in a minute.');
          errEl.hidden = false;
          btn.disabled = false;
          wizardResetCreateBtn(btn);
          return;
        }
        // No token comes back from patient creation (#824).
        wizardPatientUuid = (data.patient && data.patient.patient_id) || '';
        wizardPatientId = wizardPatientUuid || pid;
        wizardPatientType = (data.patient && data.patient.patient_type) || '';
        wizardPatientName = name;
        setWizardContextWarning(data.context_saved === false);
        wizardGoToStep(2);
      } catch (e) {
        wizSetBi(errEl, 'Spojenie zlyhalo. Skúste to o minútu znova.', 'The connection failed. Try again in a minute.');
        errEl.hidden = false;
      }
      btn.disabled = false;
      wizardResetCreateBtn(btn);
    }

    function wizardStep2Auth() {
      var url = '/oauth/authorize/drive?patient_id=' + encodeURIComponent(wizardPatientId);
      window.open(url, '_blank');
      var statusEl = document.getElementById('wiz-step2-status');
      wizSetBi(statusEl,
        'Dokončite autorizáciu v novej karte a potom kliknite nižšie.',
        'Complete the authorization in the new tab, then click below.');
      statusEl.hidden = false;
      document.getElementById('wiz-step2-auth-done').hidden = false;
    }

    // #563 / #835: folder browser. The folder that gets connected is always the
    // one being browsed (shown in the breadcrumb); subfolders are a list of rows
    // that navigate into them, built with createElement + textContent only.
    var wizardFolderParent = 'root';
    var wizardFolderName = 'My Drive';
    var wizardFolderStack = [];
    var wizardFolderInfo = null;     // "current" from /api/gdrive-folders
    var wizardFolderNewMode = false;
    var wizardFolderPending = null;  // request body shown in the confirmation box
    var wizardFolderLoading = false;

    // Bilingual text on a dynamic element: keeps data-sk / data-en so that
    // applyDashLang() can switch it later.
    function wizSetBi(el, sk, en) {
      el.setAttribute('data-sk', sk);
      el.setAttribute('data-en', en);
      el.textContent = dashLang === 'sk' ? sk : en;
    }

    // Plain (not translated) text, e.g. a folder path or a server error.
    function wizSetPlain(el, text) {
      el.removeAttribute('data-sk');
      el.removeAttribute('data-en');
      el.textContent = text;
    }

    function wizShow(id, on) {
      var el = document.getElementById(id);
      if (el) el.hidden = !on;
    }

    function wizardFolderStatus(sk, en, isError) {
      var el = document.getElementById('wiz-step2-folder-status');
      el.classList.toggle('is-error', !!isError);
      if (en === undefined) wizSetPlain(el, sk); else wizSetBi(el, sk, en);
      el.hidden = false;
    }

    async function wizardStep2LoadFolders(parentId, pushEntry) {
      if (wizardFolderLoading) return;
      document.getElementById('wiz-step2-auth').hidden = true;
      document.getElementById('wiz-step2-folder').hidden = false;
      var parent = parentId || 'root';
      var statusEl = document.getElementById('wiz-step2-folder-status');
      var list = document.getElementById('wiz-folder-list');
      wizardFolderLoading = true;
      list.setAttribute('aria-busy', 'true');
      wizardFolderStatus('Načítavam priečinky…', 'Loading folders…');

      try {
        var resp = await fetch(
          '/api/gdrive-folders?patient_id=' + encodeURIComponent(wizardPatientId) +
            '&parent=' + encodeURIComponent(parent),
          { credentials: 'same-origin' }
        );
        if (!resp.ok) {
          var err = await resp.json();
          if (err.error) wizardFolderStatus(err.error);
          else wizardFolderStatus('Priečinky sa nepodarilo načítať.', 'Failed to load folders.');
          return;
        }
        var data = await resp.json();
        if (!parentId) wizardFolderStack = [];  // fresh entry: reset breadcrumb
        if (pushEntry) wizardFolderStack.push(pushEntry);  // only after a successful load
        wizardFolderParent = data.parent_id || parent;
        wizardFolderName = data.parent_name || 'My Drive';
        wizardFolderInfo = data.current || null;
        document.getElementById('wiz-folder-path').textContent =
          wizardFolderStack.map(function(f) { return f.name; }).concat([wizardFolderName]).join(' / ');
        document.getElementById('wiz-folder-up').hidden = wizardFolderParent === 'root';

        // Subfolders only: the browsed folder itself is the breadcrumb, never a row.
        clearEl(list);
        var folders = data.folders || [];
        folders.forEach(function(f) {
          var li = document.createElement('li');
          var row = document.createElement('button');
          row.type = 'button';
          row.className = 'wizard-folder-row';
          row.dataset.action = 'wizardFolderOpen|@this';
          row.dataset.folderId = f.id;
          row.dataset.folderName = f.name;
          var name = document.createElement('span');
          name.className = 'wizard-folder-row-name';
          name.textContent = f.name;
          var open = document.createElement('span');
          open.className = 'wizard-folder-row-open';
          wizSetBi(open, 'Otvoriť ▸', 'Open ▸');
          row.appendChild(name);
          row.appendChild(open);
          li.appendChild(row);
          list.appendChild(li);
        });
        wizShow('wiz-folder-list-label', folders.length > 0);
        wizShow('wiz-folder-empty', folders.length === 0);

        var patientName = wizardPatientName || document.getElementById('wiz-name').value.trim();
        document.getElementById('wiz-folder-name').value = (dashLang === 'sk' ? 'Zdravomat - ' : 'Oncofiles - ') + patientName;
        statusEl.hidden = true;
        wizardFolderNewMode = false;
        wizardFolderConfirmBack();
      } catch (e) {
        wizardFolderStatus((dashLang === 'sk' ? 'Chyba: ' : 'Error: ') + e.message);
      } finally {
        wizardFolderLoading = false;
        list.removeAttribute('aria-busy');
      }
    }

    function wizardFolderOpen(row) {
      if (!row || !row.dataset.folderId) return;
      wizardStep2LoadFolders(row.dataset.folderId, { id: wizardFolderParent, name: wizardFolderName });
    }

    function wizardFolderUp() {
      if (wizardFolderLoading) return;
      var prev = wizardFolderStack.pop();
      // Going up to My Drive root passes no id, which also resets the stack.
      wizardStep2LoadFolders(prev && prev.id !== 'root' ? prev.id : undefined);
    }

    function wizardFolderNewToggle() {
      wizardFolderNewMode = !wizardFolderNewMode;
      wizardFolderTargetUpdate();
      if (wizardFolderNewMode) document.getElementById('wiz-folder-name').focus();
    }

    // Says in plain words what the primary button will connect.
    function wizardFolderTargetUpdate() {
      var info = wizardFolderInfo || {};
      var link = document.getElementById('wiz-folder-link').value.trim();
      var atRoot = wizardFolderParent === 'root';
      var path = document.getElementById('wiz-folder-path').textContent;
      var label = document.getElementById('wiz-folder-target-label');
      var target = document.getElementById('wiz-folder-target-path');
      var canConnect = true;
      if (info.curated) wizardFolderNewMode = false;  // nothing is created inside a README folder
      if (link) {
        wizSetBi(label, 'Pripojí sa priečinok z vloženého odkazu.', 'The folder from the pasted link will be connected.');
        target.textContent = '';
      } else if (wizardFolderNewMode) {
        wizSetBi(label, 'Vytvorí a pripojí sa nový priečinok:', 'A new folder will be created and connected:');
        target.textContent = path + ' / ' + (document.getElementById('wiz-folder-name').value.trim() || (dashLang === 'sk' ? 'Zdravomat' : 'Oncofiles'));
      } else if (atRoot) {
        wizSetBi(label, 'Najprv otvorte priečinok. Samotný My Drive sa pripojiť nedá.', 'Open a folder first. My Drive itself cannot be connected.');
        target.textContent = '';
        canConnect = false;
      } else {
        wizSetBi(label, 'Pripojí sa tento priečinok:', 'Connect this folder:');
        target.textContent = path;
      }
      document.getElementById('wiz-folder-btn').disabled = !canConnect;
      wizShow('wiz-folder-new', wizardFolderNewMode);
      wizShow('wiz-folder-new-toggle', !info.curated);
      var toggle = document.getElementById('wiz-folder-new-toggle');
      if (wizardFolderNewMode) wizSetBi(toggle, '× Nevytvárať nový priečinok', '× Do not create a new folder');
      else wizSetBi(toggle, '+ Vytvoriť tu nový priečinok', '+ Create a new folder here');
      wizShow('wiz-folder-curated-note', !!info.curated && !link);
    }

    // In-wizard box (not a browser dialog). `info` is either "current" from
    // /api/gdrive-folders, a 409 body from the server (container_folder or
    // bootstrap_refused, #853) or a refusal built here. Variants:
    //  - hard: a subfolder is another patient's README folder -> "Back" only;
    //  - tooMany: too many subfolders to check them all -> "Back" only;
    //  - refused: the folder cannot get a README contract (has subfolders, no
    //    birth date, another patient's folder, ...) -> "Back" only;
    //  - retry: the check could not run -> "Back" + "Try again";
    //  - otherwise the confirmation before connecting (#835): says what will
    //    be written where -> "Back" + "Set up and connect" / "Connect".
    // The first four are refusals the server enforces; nothing the wizard
    // sends can lift them.
    function wizardFolderAskConfirm(body, info) {
      wizardFolderPending = body;
      var n = info.subfolder_count || 0;
      var text = document.getElementById('wiz-folder-confirm-text');
      var reason = info.reason || info.container_reason;
      var hard = reason === 'curated_children' || (info.curated_children || 0) > 0;
      var tooMany = !hard && reason === 'too_many_to_check';
      var retry = !hard && reason === 'check_failed';
      var refused = !hard && !tooMany && !retry && info.code === 'bootstrap_refused';
      var blocked = hard || tooMany || retry || !!reason;
      wizShow('wiz-folder-confirm-go', !blocked);
      wizShow('wiz-folder-confirm-retry', retry);
      // #853: no birth date in the patient context -> ask for it here; the
      // server validates and stores it, then sets the folder up.
      wizShow('wiz-folder-dob', refused && reason === 'missing_dob');
      if (hard) {
        wizSetBi(text,
          'Tento priečinok sa nedá pripojiť, pretože obsahuje priečinky iných pacientov (podpriečinky s vlastným kontraktom README). Vráťte sa a otvorte priečinok konkrétneho pacienta.',
          'This folder cannot be connected because it contains other patients\' folders (subfolders with their own README contract). Go back and open the folder of the patient you mean.');
      } else if (tooMany) {
        wizSetBi(text,
          'Tento priečinok má príliš veľa podpriečinkov na bezpečnú kontrolu. Otvorte priečinok konkrétneho pacienta alebo vložte odkaz naň.',
          'This folder has too many subfolders to check safely. Open the folder of the patient you mean, or paste its link.');
      } else if (refused) {
        wizSetBi(text, info.error_sk || info.error || '', info.error || '');
      } else if (blocked) {
        wizSetBi(text,
          'Tento priečinok sa teraz nepodarilo skontrolovať. Skúste to o chvíľu znova.',
          'Could not check this folder right now. Try again in a moment.');
      } else {
        wizardFolderConfirmText(text, body, info);
      }
      wizSetBi(document.getElementById('wiz-folder-confirm-path-label'),
        blocked ? 'Priečinok:' : 'Pripojí sa priečinok:',
        blocked ? 'Folder:' : 'Folder that will be connected:');
      var pathEl = document.getElementById('wiz-folder-confirm-path');
      if (body.folder_id && body.folder_id !== wizardFolderParent) {
        wizSetBi(pathEl, 'priečinok z vloženého odkazu', 'the folder from the pasted link');
      } else if (body.folder_name) {
        wizSetPlain(pathEl, document.getElementById('wiz-folder-path').textContent + ' / ' + body.folder_name);
      } else {
        wizSetPlain(pathEl, document.getElementById('wiz-folder-path').textContent);
      }
      document.getElementById('wiz-folder-confirm-go').disabled = false;
      document.getElementById('wiz-step2-folder-status').hidden = true;
      wizShow('wiz-folder-main', false);
      wizShow('wiz-folder-confirm', true);
      document.getElementById('wiz-folder-confirm').scrollIntoView({ block: 'nearest' });
    }

    // #853 / #835: what connecting will write, before anything is written.
    function wizardFolderConfirmText(text, body, info) {
      var go = document.getElementById('wiz-folder-confirm-go');
      var t = wizardPatientType;
      var setSk = 'Zdravomat do neho zapíše kontrakt README.md' +
        (t === 'general' ? ' (typ všeobecné zdravie)' : t === 'oncology' ? ' (typ onkologický)' : '') + ', súbory _index.json, _changelog.md, _actions.jsonl a pevnú sadu priečinkov (00-inbox, labs, report, …). Nič sa nezmaže ani nepresunie. Súbory v ňom potom číta lokálny model na našom serveri.';
      var setEn = 'Oncofiles writes a README.md contract' +
        (t === 'general' ? ' (general health type)' : t === 'oncology' ? ' (oncology type)' : '') + ', _index.json, _changelog.md, _actions.jsonl and a fixed set of folders (00-inbox, labs, report, …) into it. Nothing is deleted or moved. The local model on our server then reads the files in it.';
      if (info.curated) {
        wizSetBi(text,
          'Tento priečinok má vlastný kontrakt README; pripojením sa v ňom nič nevytvorí ani nepresunie.',
          'This folder has its own README contract; nothing will be created or moved by connecting it.');
        wizSetBi(go, 'Pripojiť', 'Connect');
      } else if (body.folder_name) {
        wizSetBi(text, 'Vytvorí sa nový priečinok. ' + setSk, 'A new folder is created. ' + setEn);
        wizSetBi(go, 'Vytvoriť a pripojiť', 'Create and connect');
      } else if (body.folder_id && body.folder_id !== wizardFolderParent) {
        wizSetBi(text,
          'Ak priečinok z odkazu ešte nemá kontrakt README: ' + setSk + ' Musí byť bez podpriečinkov; súbory v ňom ostanú na mieste a Zdravomat ich zatriedi pri prvom spracovaní.',
          'If the linked folder has no README contract yet: ' + setEn + ' It must have no subfolders; files in it stay where they are and Oncofiles files them on its first run.');
        wizSetBi(go, 'Nastaviť a pripojiť', 'Set up and connect');
      } else {
        wizSetBi(text,
          setSk + ' Súbory, ktoré už v priečinku sú, ostanú na mieste a Zdravomat ich zatriedi pri prvom spracovaní.',
          setEn + ' Files already in the folder stay where they are; Oncofiles files them on its first run.');
        wizSetBi(go, 'Nastaviť a pripojiť', 'Set up and connect');
      }
    }

    // #853: send the same request again with the birth date typed in the box.
    // The date is data, not a flag: the server still runs every check.
    function wizardFolderDobGo() {
      if (!wizardFolderPending) return;
      var dob = document.getElementById('wiz-folder-dob-input').value;
      if (!dob) {
        wizSetBi(document.getElementById('wiz-folder-confirm-text'),
          'Zadajte dátum narodenia pacienta.', 'Enter the patient\'s date of birth.');
        return;
      }
      wizardFolderSend(Object.assign({}, wizardFolderPending, { date_of_birth: dob }));
    }

    function wizardFolderConfirmBack() {
      wizardFolderPending = null;
      wizShow('wiz-folder-dob', false);
      wizShow('wiz-folder-confirm', false);
      wizShow('wiz-folder-main', true);
      wizardFolderTargetUpdate();
    }

    // "Try again" of the check_failed variant: run the check once more. A
    // pasted link is re-sent (the server checks it); a browsed folder is
    // re-loaded, and the box comes back if its check fails again.
    async function wizardFolderConfirmRetry() {
      var body = wizardFolderPending;
      if (!body) return;
      if (body.folder_id && body.folder_id !== wizardFolderParent) {
        wizardFolderSend(body);
        return;
      }
      var parent = wizardFolderParent;
      await wizardStep2LoadFolders(parent === 'root' ? undefined : parent);
      var info = wizardFolderInfo || {};
      if (wizardFolderParent === parent && info.container_reason === 'check_failed') {
        wizardFolderAskConfirm(body, info);
      }
    }

    function wizardFolderConfirmGo() {
      if (!wizardFolderPending) return;
      // The user confirmed what will be written. No flag is sent: the server
      // decides on its own whether the folder may be connected.
      wizardFolderSend(wizardFolderPending);
    }

    function wizardStep2SetFolder() {
      var linkVal = document.getElementById('wiz-folder-link').value.trim();
      var body = { patient_id: wizardPatientId };
      var info = {};
      if (linkVal) {
        body.folder_id = linkVal;  // server parses links and bare ids (#563)
      } else if (wizardFolderNewMode) {
        body.folder_name = document.getElementById('wiz-folder-name').value.trim() || (dashLang === 'sk' ? 'Zdravomat' : 'Oncofiles');
        body.parent_id = wizardFolderParent;
      } else {
        if (wizardFolderParent === 'root') return;
        body.folder_id = wizardFolderParent;
        info = wizardFolderInfo || {};
        if (!info.curated && !info.container_reason && info.subfolder_count > 0) {
          // #853: a README contract is only written into a folder without
          // subfolders (the server refuses the same way).
          info = {
            code: 'bootstrap_refused',
            reason: 'has_subfolders',
            subfolder_count: info.subfolder_count,
            error: 'This folder has subfolders. Oncofiles sets up its folders only in a folder without subfolders: create a new folder here (files can be moved into it later), or open one of the subfolders.',
            error_sk: 'Tento priečinok má podpriečinky. Zdravomat si svoje priečinky vytvorí iba v priečinku bez podpriečinkov: vytvorte tu nový priečinok (súbory doň môžete presunúť neskôr) alebo otvorte niektorý z podpriečinkov.'
          };
        }
      }
      // Always ask before connecting (#835): the box says what will be written.
      wizardFolderAskConfirm(body, info);
    }

    async function wizardFolderSend(body) {
      var btn = document.getElementById('wiz-folder-btn');
      var goBtn = document.getElementById('wiz-folder-confirm-go');
      var retryBtn = document.getElementById('wiz-folder-confirm-retry');
      btn.disabled = true;
      goBtn.disabled = true;
      retryBtn.disabled = true;
      wizShow('wiz-folder-confirm', false);
      wizShow('wiz-folder-main', true);
      wizardFolderStatus('Pripájam a nastavujem priečinok… (môže to trvať pol minúty)', 'Connecting and setting up the folder… (this can take half a minute)');
      function unlock() {
        goBtn.disabled = false;
        retryBtn.disabled = false;
        wizardFolderTargetUpdate();  // re-derives the primary button's state
      }

      try {
        var resp = await fetch('/api/gdrive-set-folder', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body)
        });
        var data = await resp.json();
        if (isGateRefusal(resp, data)) {
          unlock();
          showOnboardingClosed(data);
          return;
        }
        if (resp.status === 409 && (data.code === 'container_folder' || data.code === 'bootstrap_refused')) {
          // Server-side refusal (e.g. a pasted link the browser knows nothing about).
          wizardFolderAskConfirm(body, data);
          unlock();
          return;
        }
        if (!resp.ok) {
          if (data.error) wizardFolderStatus(data.error_sk || data.error, data.error, true);
          else wizardFolderStatus('Priečinok sa nepodarilo pripojiť.', 'Failed to connect the folder.', true);
          unlock();
          return;
        }
        if (data.bootstrapped) {
          wizardFolderStatus(
            'Priečinok je nastavený: kontrakt README.md a ' + data.folders_created + ' priečinkov.',
            'Folder set up: README.md contract and ' + data.folders_created + ' folders.');
        } else if (data.curated) {
          wizardFolderStatus(
            'Priečinok pripojený. Má vlastný kontrakt README.md, preto sa nevytvorili žiadne priečinky.',
            'Folder connected. It has its own README.md contract, so no folders were created.');
        } else {
          wizardFolderStatus(
            'Priečinok je pripravený. Vytvorené priečinky kategórií: ' + data.subfolders_created + '.',
            'Folder ready! ' + data.subfolders_created + ' category folders created.');
        }
        wizardSetStep3Variant(data);
        setTimeout(function() { wizardGoToStep(3); }, 1000);
      } catch (e) {
        wizardFolderStatus((dashLang === 'sk' ? 'Chyba: ' : 'Error: ') + e.message, undefined, true);
        unlock();
      }
    }

    // Step 3 (#835): reading starts by itself. curated_root === false: the folder
    // only overlaps a README folder, so nothing in it is processed.
    function wizardSetStep3Variant(data) {
      var isRoot = !data || (data.curated !== false && data.curated_root !== false);
      wizShow('wiz-step3-curated-root', isRoot);
      wizShow('wiz-step3-curated-overlap', !isRoot);
      wizardPipelineNote(isRoot && data ? data.pipeline : null, data && data.loose_files);
    }

    // #853: only what differs from "starts by itself": paused, or files already there.
    function wizardPipelineNote(p, looseFiles) {
      var el = document.getElementById('wiz-step3-pipeline');
      if (!el) return;
      var sk = [], en = [];
      if (p && !p.processing_enabled) {
        sk.push('Spracovanie je teraz na serveri pozastavené. Priečinok je zaradený a spracuje sa, keď ho správca zapne.');
        en.push('Processing is paused on the server right now. The folder is enrolled and will be processed once the maintainer switches it on.');
      }
      if (p && looseFiles > 0) {
        sk.push('Súbory, ktoré už boli v priečinku (' + looseFiles + '), sa zatriedia pri prvých behoch.');
        en.push('Files that were already in the folder (' + looseFiles + ') are filed during the first runs.');
      }
      if (!sk.length) { el.hidden = true; return; }
      wizSetBi(el, sk.join(' '), en.join(' '));
      el.hidden = false;
    }

    // ── #573 Operations panel: curated-folder runs (admin only) ──────────
    var curatedOpsPoll = null;
    var curatedArmed = {};

    function coEl(tag, text, cls) {
      var e = document.createElement(tag);
      if (text !== undefined && text !== null) e.textContent = String(text);
      if (cls) e.className = cls;
      return e;
    }

    function coBilingual(tag, sk, en, cls) {
      var e = coEl(tag, sk, cls);
      e.setAttribute('data-sk', sk);
      e.setAttribute('data-en', en);
      return e;
    }

    async function coFetch(url, opts) {
      opts = opts || {};
      var headers = {};
      if (opts.body) headers['Content-Type'] = 'application/json';
      var resp = await fetch(url, { method: opts.method || 'GET', headers: headers, body: opts.body ? JSON.stringify(opts.body) : undefined });
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      return { ok: resp.ok, status: resp.status, data: data };
    }


    function coRunLine(run) {
      if (!run) return ['Zatiaľ žiadny beh.', 'No run yet.'];
      var when = timeBoth(run.finished_at || run.started_at);
      var trig = run.trigger ? ' (' + run.trigger + ')' : '';
      var msg = run.message ? ', ' + run.message : '';
      return [
        'Posledný beh: ' + (run.dry_run ? 'náhľad' : 'naostro') + trig + ', ' + when[0] + ', ' + run.status +
          ', dokumenty ' + run.documents + ' (zaradené ' + run.filed + ', na kontrolu ' + run.review + ', nespracované ' + run.not_processed + ')' + msg,
        'Last run: ' + (run.dry_run ? 'preview' : 'real') + trig + ', ' + when[1] + ', ' + run.status +
          ', documents ' + run.documents + ' (filed ' + run.filed + ', for review ' + run.review + ', not processed ' + run.not_processed + ')' + msg
      ];
    }

    async function loadCuratedOps() {
      var section = document.getElementById('curated-ops-section');
      if (!section) return;
      var res = await coFetch('/api/admin/curated/overview');
      if (!res.ok || !res.data) { section.hidden = true; return; }
      section.hidden = false;
      var n = res.data.nightly || {};
      var c = res.data.continuous || {};
      var note = document.getElementById('curated-ops-nightly');
      var noteText = n.enabled && c.enabled
        ? [('Priebežné spracovanie je zapnuté: server kontroluje priečinky každé ' + Math.round(c.poll_s / 60) + ' min a nové súbory spracuje do niekoľkých minút (po ' + c.chunk_docs + ' dokumentov na beh). '
            + (n.hour === null ? 'Plný beh každú hodinu.' : 'Plný nočný beh o ' + n.hour + ':00 (Bratislava).')),
           ('Continuous processing is on: the server checks the folders every ' + Math.round(c.poll_s / 60) + ' min and processes new files within minutes (' + c.chunk_docs + ' documents per run). '
            + (n.hour === null ? 'Full run every hour.' : 'Full nightly run at ' + n.hour + ':00 (Bratislava).'))]
        : n.enabled
        ? (n.hour === null
          ? ['Beh je zapnutý na serveri: každú hodinu najviac ' + n.max_runs + ' behov naostro (náhľad raz za 24 h) pre pacientov so zapnutým prepínačom.',
             'Runs are on: every hour at most ' + n.max_runs + ' real runs (a preview once per 24 h) for patients with the switch on.']
          : ['Nočný beh je zapnutý na serveri: každú noc o ' + n.hour + ':00 (Bratislava) náhľad a potom najviac ' + n.max_runs + ' behov naostro pre pacientov so zapnutým prepínačom.',
             'The nightly run is on: every night at ' + n.hour + ':00 (Bratislava) a preview, then at most ' + n.max_runs + ' real runs for patients with the switch on.'])
        : ['Automatické spracovanie je na serveri vypnuté (CURATED_NIGHTLY_ENABLED): nebeží priebežné spracovanie ani nočná kontrola. Prepínače pacientov sa uložia, ale nespustia sa.',
           'Automatic processing is off on the server (CURATED_NIGHTLY_ENABLED): neither continuous processing nor the nightly check runs. Patient switches are saved but do not start anything.'];
      setI18n(note, noteText[0], noteText[1]);
      var body = document.getElementById('curated-ops-body');
      clearEl(body);
      var anyRunning = false;
      (res.data.patients || []).forEach(function (p) {
        var card = coEl('div', null, 'curated-ops-card');
        card.appendChild(coEl('h3', p.name + ' (' + p.slug + ', ' + p.patient_type + ')'));
        card.appendChild(coBilingual('div',
          'Priečinok: ' + (p.folder_name || '–') + (p.drive_connected ? '' : ', Drive nepripojený'),
          'Folder: ' + (p.folder_name || '–') + (p.drive_connected ? '' : ', Drive not connected'), 'curated-ops-meta'));
        var runLine = p.running
          ? ['Práve beží: ' + (p.running.dry_run ? 'náhľad' : 'naostro') + ' (' + (p.running.trigger || '') + ')',
             'Running now: ' + (p.running.dry_run ? 'preview' : 'real') + ' (' + (p.running.trigger || '') + ')']
          : coRunLine(p.last_run);
        if (p.running) anyRunning = true;
        var st = coBilingual('div', runLine[0], runLine[1], 'curated-ops-meta');
        if (p.last_run && !p.running) st.classList.add(p.last_run.status === 'ok' ? 'curated-ops-status-ok' : 'curated-ops-status-bad');
        card.appendChild(st);
        var actions = coEl('div', null, 'curated-ops-actions');
        var prev = coBilingual('button', 'Náhľad (dry run)', 'Preview (dry run)', 'btn');
        prev.setAttribute('data-action', 'curatedRun|' + p.patient_id + '|dry|@this');
        prev.disabled = !!p.running || !p.drive_connected;
        actions.appendChild(prev);
        var real = coBilingual('button', 'Spustiť naostro', 'Run for real', 'btn');
        real.setAttribute('data-armable', '');
        real.setAttribute('data-action', 'curatedRun|' + p.patient_id + '|real|@this');
        real.disabled = !!p.running || !!p.real_run_blocked || !p.drive_connected;
        if (p.real_run_blocked) real.title = p.real_run_blocked;
        actions.appendChild(real);
        var rep = coBilingual('button', 'Report', 'Report', 'btn');
        rep.setAttribute('data-action', 'curatedReport|' + p.patient_id);
        actions.appendChild(rep);
        var lbl = coEl('label', null, 'check');
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = !!p.nightly_enabled;
        cb.setAttribute('data-change', 'curatedNightly|' + p.patient_id + '|@this');
        lbl.appendChild(cb);
        // One per-patient switch (#665): it enrols the patient in continuous
        // processing AND the nightly sweep, so it is not labelled "nightly".
        lbl.appendChild(coBilingual('span', 'Automatické spracovanie', 'Automatic processing'));
        actions.appendChild(lbl);
        actions.appendChild(coBilingual('span',
          'Nové súbory sa spracujú do niekoľkých minút, úplná kontrola beží v noci.',
          'New files are processed within minutes; a full check runs nightly.', 'curated-ops-meta'));
        card.appendChild(actions);
        body.appendChild(card);
      });
      if (typeof applyDashLang === 'function') applyDashLang();
      if (curatedOpsPoll) { clearTimeout(curatedOpsPoll); curatedOpsPoll = null; }
      if (anyRunning) curatedOpsPoll = setTimeout(loadCuratedOps, 30000);
    }

    async function curatedRun(pid, mode, btn) {
      var dry = mode !== 'real';
      if (!dry) {
        // Two-step confirm without a browser dialog: first click arms, second runs.
        if (!curatedArmed[pid]) {
          curatedArmed[pid] = true;
          armButton(btn);
          setTimeout(function () { curatedArmed[pid] = false; loadCuratedOps(); }, 6000);
          return;
        }
        curatedArmed[pid] = false;
      }
      btn.disabled = true;
      var res = await coFetch('/api/admin/curated/run', { method: 'POST', body: { patient_id: pid, dry_run: dry } });
      var note = document.getElementById('curated-ops-nightly');
      if (!res.ok) note.textContent = 'Nespustené: ' + ((res.data && res.data.error) || ('HTTP ' + res.status));
      loadCuratedOps();
    }

    async function curatedNightly(pid, el) {
      await coFetch('/api/admin/curated/nightly', { method: 'POST', body: { patient_id: pid, enabled: !!el.checked } });
      loadCuratedOps();
    }

    async function curatedReport(pid) {
      var box = document.getElementById('curated-ops-report');
      clearEl(box);
      var res = await coFetch('/api/admin/curated/report?patient_id=' + encodeURIComponent(pid));
      if (!res.ok || !res.data || !res.data.run) { box.appendChild(coBilingual('p', 'Žiadny report.', 'No report.', 'curated-ops-note')); return; }
      var run = res.data.run, r = run.report || {};
      var runId = 'Report ' + (r.run_id || run.id);
      box.appendChild(coBilingual('h4', runId + ', ' + (run.dry_run ? 'náhľad' : 'naostro') + ', ' + run.status,
        runId + ', ' + (run.dry_run ? 'preview' : 'real') + ', ' + run.status));
      if (r.message) box.appendChild(coEl('p', r.message, 'curated-ops-note'));
      if (r.gates && r.gates.length) {
        box.appendChild(coBilingual('h4', 'Kontroly', 'Checks'));
        var ul = coEl('ul', null, 'curated-ops-gates');
        r.gates.forEach(function (g) {
          var li = coEl('li');
          li.appendChild(stateMark(g.ok ? 'ready' : (g.blocking === false ? 'progress' : 'attention')));
          li.appendChild(coEl('span', g.name + (g.detail ? ': ' + g.detail : '')));
          ul.appendChild(li);
        });
        box.appendChild(ul);
      }
      var docs = r.documents || [];
      box.appendChild(coBilingual('h4', 'Dokumenty (' + docs.length + ')', 'Documents (' + docs.length + ')'));
      if (docs.length) {
        var t = coEl('table'), hr = coEl('tr');
        [['Zdroj', 'Source'], ['Výsledok', 'Result'], ['Cieľ / dôvod', 'Target / reason']].forEach(function (p) { hr.appendChild(coBilingual('th', p[0], p[1])); });
        t.appendChild(hr);
        docs.forEach(function (d) {
          var tr = coEl('tr');
          tr.appendChild(coEl('td', d.source));
          tr.appendChild(coEl('td', d.result));
          var plain = d.to || (d.reasons ? d.reasons.join('; ') : '');
          tr.appendChild(coBilingual('td',
            plain || (d.proposal ? 'návrh: ' + d.proposal : '') || (d.survivor ? 'duplikát: ' + d.survivor : ''),
            plain || (d.proposal ? 'proposal: ' + d.proposal : '') || (d.survivor ? 'duplicate: ' + d.survivor : '')));
          t.appendChild(tr);
        });
        box.appendChild(t);
      }
      [['Upozornenia', 'Warnings', r.flags], ['Čaká na kontrolu', 'Waiting for review', r.awaiting_review],
        ['Nespracované (rozpočet)', 'Not processed (budget)', r.not_processed]].forEach(function (p) {
        if (p[2] && p[2].length) {
          box.appendChild(coBilingual('h4', p[0] + ' (' + p[2].length + ')', p[1] + ' (' + p[2].length + ')'));
          var ul2 = coEl('ul');
          p[2].forEach(function (x) { ul2.appendChild(coEl('li', x)); });
          box.appendChild(ul2);
        }
      });
      applyDashLang();
    }

    // ── #573 Verify-only re-read and re-OCR console (admin only) ─────────
    // Counts only: the API never returns fact values, dates or evidence text.
    var RR_MAX = 10;
    var rrState = { pid: '', selected: {}, docs: {}, pending: null, poll: null, loaded: false };

    function rrMsg(el, sk, en) {
      el.textContent = dashLang === 'sk' ? sk : en;
      el.setAttribute('data-sk', sk);
      el.setAttribute('data-en', en);
    }

    function rrSelectedIds() {
      return Object.keys(rrState.selected).filter(function (k) { return rrState.selected[k]; }).map(Number);
    }

    function rrUpdateButtons(running) {
      var n = rrSelectedIds().length;
      var none = !rrState.pid;
      ['rr-dry-btn', 'rr-real-btn'].forEach(function (id) {
        var b = document.getElementById(id);
        if (b) b.disabled = !!running || none || n === 0 || n > RR_MAX;
      });
      // Only a re-OCR dry run may auto-pick documents; every real run needs a selection.
      var rd = document.getElementById('rr-reocr-dry-btn');
      if (rd) rd.disabled = !!running || none || n > RR_MAX;
      var rr = document.getElementById('rr-reocr-real-btn');
      if (rr) rr.disabled = !!running || none || n === 0 || n > RR_MAX;
    }

    async function loadRereadConsole() {
      var section = document.getElementById('reread-section');
      if (!section) return;
      if (rrState.loaded) return;  // the page refresh cycle must not wipe selections
      var res = await coFetch('/api/admin/curated/overview');
      if (!res.ok || !res.data) { section.hidden = true; return; }
      rrState.loaded = true;
      section.hidden = false;
      var sel = document.getElementById('rr-patient');
      clearEl(sel);
      var blank = coBilingual('option', 'Vyberte pacienta', 'Pick a patient');
      blank.value = '';
      sel.appendChild(blank);
      (res.data.patients || []).forEach(function (p) {
        var o = coEl('option', p.name + ' (' + p.slug + ')' + (p.drive_connected ? '' : ', Drive ✗'));
        o.value = p.slug || p.patient_id;
        sel.appendChild(o);
      });
      rrUpdateButtons(false);
      if (typeof applyDashLang === 'function') applyDashLang();
    }

    async function rrSelectPatient(value) {
      rrState.pid = value || '';
      rrState.selected = {};
      rrState.docs = {};
      rrConfirmCancel();
      clearEl(document.getElementById('rr-candidates'));
      clearEl(document.getElementById('rr-status'));
      rrMsg(document.getElementById('rr-note'), '', '');
      if (!rrState.pid) { rrUpdateButtons(false); return; }
      await rrLoadCandidates();
      await rrLoadStatus();
    }

    async function rrLoadCandidates() {
      var box = document.getElementById('rr-candidates');
      clearEl(box);
      var res = await coFetch('/api/admin/reread-candidates?patient_slug=' + encodeURIComponent(rrState.pid));
      if (!res.ok || !res.data) {
        box.appendChild(coBilingual('p', 'Kandidátov sa nepodarilo načítať (HTTP ' + res.status + ').', 'Could not load candidates (HTTP ' + res.status + ').', 'curated-ops-note'));
        return;
      }
      var docs = res.data.documents || [];
      if (!docs.length) {
        box.appendChild(coBilingual('p', 'Žiadne dokumenty s neoverenými hodnotami z Cowork OCR.', 'No documents with unverified Cowork-OCR values.', 'curated-ops-note'));
        rrUpdateButtons(false);
        return;
      }
      box.appendChild(coBilingual('h4', 'Kandidáti (' + docs.length + '), vyberte najviac ' + RR_MAX, 'Candidates (' + docs.length + '), pick at most ' + RR_MAX));
      var t = coEl('table'), hr = coEl('tr');
      hr.appendChild(coEl('th', ''));
      [['ID', 'ID'], ['Súbor', 'File'], ['Kategória', 'Category'], ['Neoverené (Cowork)', 'Unverified (Cowork)']].forEach(function (h) { hr.appendChild(coBilingual('th', h[0], h[1])); });
      t.appendChild(hr);
      docs.forEach(function (d) {
        rrState.docs[d.document_id] = d;
        var tr = coEl('tr');
        var td = coEl('td');
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.setAttribute('data-change', 'rrToggle|' + d.document_id + '|@this');
        cb.setAttribute('aria-label', 'doc ' + d.document_id);
        td.appendChild(cb);
        tr.appendChild(td);
        tr.appendChild(coEl('td', d.document_id, 'rr-num'));
        tr.appendChild(coEl('td', d.filename));
        tr.appendChild(coEl('td', d.category || '–'));
        tr.appendChild(coEl('td', d.cowork_unverified, 'rr-num'));
        t.appendChild(tr);
      });
      box.appendChild(t);
      rrUpdateButtons(false);
      if (typeof applyDashLang === 'function') applyDashLang();
    }

    function rrToggle(docId, el) {
      if (el.checked && rrSelectedIds().length >= RR_MAX) {
        el.checked = false;
        rrMsg(document.getElementById('rr-note'), 'Najviac ' + RR_MAX + ' dokumentov naraz.', 'At most ' + RR_MAX + ' documents at a time.');
        return;
      }
      rrState.selected[docId] = !!el.checked;
      rrConfirmCancel();
      rrUpdateButtons(false);
    }

    function rrStart(kind, mode) {
      if (!rrState.pid) return;
      var ids = rrSelectedIds();
      if (ids.length > RR_MAX) return;
      if (kind === 'reread' && ids.length === 0) return;
      if (mode !== 'real') { rrSubmit(kind, ids, true); return; }
      // Real store: explicit selection only (the server answers 400 otherwise),
      // then a typed confirmation built into the page (no window.confirm).
      if (ids.length === 0) return;
      var expected = ids.length;
      rrState.pending = { kind: kind, ids: ids, expected: expected };
      var box = document.getElementById('rr-confirm');
      var txt = document.getElementById('rr-confirm-text');
      if (kind === 'reread') {
        rrMsg(txt, 'Uložiť overenie pre ' + expected + ' dokumentov do databázy. Najprv over, že infra urobila čerstvý snapshot DB. Na potvrdenie napíš počet dokumentov (' + expected + ').',
          'Store the verification of ' + expected + ' documents in the database. First make sure infra took a fresh DB snapshot. To confirm, type the number of documents (' + expected + ').');
      } else {
        rrMsg(txt, 'Prepísať naostro: ' + expected + ' vybraných dokumentov, mení sidecary v Drive (so zálohou) a databázu. Najprv čerstvý snapshot DB. Na potvrdenie napíš ' + expected + '.',
          'Re-OCR for real: ' + expected + ' selected documents, rewrites sidecars in Drive (with a backup) and the database. Fresh DB snapshot first. To confirm, type ' + expected + '.');
      }
      var input = document.getElementById('rr-confirm-input');
      input.value = '';
      document.getElementById('rr-confirm-go').disabled = true;
      box.hidden = false;
      input.focus();
    }

    function rrConfirmCheck(value) {
      var go = document.getElementById('rr-confirm-go');
      if (go) go.disabled = !rrState.pending || String(value).trim() !== String(rrState.pending.expected);
    }

    function rrConfirmGo() {
      var p = rrState.pending;
      var input = document.getElementById('rr-confirm-input');
      if (!p || !input || input.value.trim() !== String(p.expected)) return;
      rrConfirmCancel();
      rrSubmit(p.kind, p.ids, false);
    }

    function rrConfirmCancel() {
      rrState.pending = null;
      var box = document.getElementById('rr-confirm');
      if (box) box.hidden = true;
    }

    async function rrSubmit(kind, ids, dry) {
      rrUpdateButtons(true);
      var url = kind === 'reocr' ? '/api/admin/reocr' : '/api/admin/reread';
      var body = { patient_slug: rrState.pid, dry_run: dry };
      if (ids.length) body.document_ids = ids;
      var res = await coFetch(url, { method: 'POST', body: body });
      var note = document.getElementById('rr-note');
      if (res.status === 202) {
        rrMsg(note, (dry ? 'Skúšobný beh' : 'Beh naostro') + ' spustený.', (dry ? 'Dry run' : 'Real run') + ' started.');
      } else if (res.ok && res.data && res.data.status) {
        rrMsg(note, 'Nič na spracovanie.', 'Nothing to do.');
      } else {
        var err = (res.data && res.data.error) || ('HTTP ' + res.status);
        rrMsg(note, 'Nespustené: ' + err, 'Not started: ' + err);
      }
      await rrLoadStatus();
    }

    function rrCell(v) {
      return (v === undefined || v === null) ? '–' : v;
    }

    async function rrLoadStatus() {
      if (rrState.poll) { clearTimeout(rrState.poll); rrState.poll = null; }
      if (!rrState.pid) return;
      var pidAtCall = rrState.pid;
      var res = await coFetch('/api/admin/reocr-status?patient_slug=' + encodeURIComponent(pidAtCall));
      if (pidAtCall !== rrState.pid) return;  // patient changed meanwhile
      var box = document.getElementById('rr-status');
      clearEl(box);
      if (!res.ok || !res.data) {
        box.appendChild(coBilingual('p', 'Stav sa nepodarilo načítať (HTTP ' + res.status + ').', 'Could not load status (HTTP ' + res.status + ').', 'curated-ops-note'));
        rrUpdateButtons(false);
        return;
      }
      var j = res.data;
      var running = j.state === 'running';
      var kindSk = j.kind === 'reread' ? 'overenie' : (j.kind ? 're-OCR' : '–');
      var kindEn = j.kind === 'reread' ? 'verification' : (j.kind ? 're-OCR' : '–');
      var ended = j.finished_at || j.started_at;
      var when = timeBoth(ended);
      var modeSk = j.dry_run === undefined ? '' : (j.dry_run ? ', skúšobne' : ', naostro');
      var modeEn = j.dry_run === undefined ? '' : (j.dry_run ? ', dry run' : ', real');
      box.appendChild(coBilingual('h4', 'Posledná úloha: ' + kindSk + modeSk + ', ' + j.state + (ended ? ' (' + when[0] + ')' : ''),
        'Last job: ' + kindEn + modeEn + ', ' + j.state + (ended ? ' (' + when[1] + ')' : '')));
      if (j.error) box.appendChild(coBilingual('p', 'Chyba: ' + j.error, 'Error: ' + j.error, 'curated-ops-note'));
      if (j.pre_store) box.appendChild(coBilingual('p', 'Bezpečnostná kópia DB pred uložením: ' + j.pre_store, 'Pre-store DB safety copy: ' + j.pre_store, 'curated-ops-note'));
      if (running) box.appendChild(coBilingual('p', 'Beží… lokálny model číta minúty na stranu; stav sa obnovuje každých 15 s.', 'Running… the local model takes minutes per page; status refreshes every 15 s.', 'curated-ops-note'));
      var names = {};
      (j.documents || []).forEach(function (d) { names[d.document_id] = d.filename; });
      var results = j.results || [];
      if (results.length) {
        var t = coEl('table'), hr = coEl('tr');
        [['Dokument', 'Document'], ['Výsledok', 'Result'], ['Potvrdené', 'Confirmed'], ['Bez dátumu', 'Date unconfirmed'],
         ['Nepotvrdené', 'Unconfirmed'], ['Kandidáti', 'Candidates'], ['Sekundy', 'Seconds'], ['Chyba', 'Error']].forEach(function (h) { hr.appendChild(coBilingual('th', h[0], h[1])); });
        t.appendChild(hr);
        results.forEach(function (r) {
          var tr = coEl('tr');
          tr.appendChild(coEl('td', r.document_id + ' ' + (r.filename || names[r.document_id] || '')));
          tr.appendChild(coEl('td', r.result || '–'));
          ['confirmed', 'date_unconfirmed', 'unconfirmed', 'candidates', 'seconds'].forEach(function (k) { tr.appendChild(coEl('td', rrCell(r[k]), 'rr-num')); });
          tr.appendChild(coEl('td', r.error || (r.lost_count ? ('lost ' + r.lost_count) : '')));
          t.appendChild(tr);
        });
        box.appendChild(t);
      } else if ((j.documents || []).length) {
        var ul = coEl('ul');
        j.documents.forEach(function (d) { ul.appendChild(coEl('li', d.document_id + ' ' + (d.filename || ''))); });
        box.appendChild(ul);
      }
      if (j.verification && j.verification.coded !== undefined) {
        var v = j.verification;
        box.appendChild(coBilingual('p', 'Po uložení: potvrdené re-readom ' + rrCell(v.reread_applied) + ', neoverené ' + v.unverified + ' z ' + v.coded + ' (' + v.unverified_pct + ' %).',
          'After store: confirmed by re-read ' + rrCell(v.reread_applied) + ', unverified ' + v.unverified + ' of ' + v.coded + ' (' + v.unverified_pct + ' %).', 'curated-ops-note'));
      }
      rrUpdateButtons(running);
      if (typeof applyDashLang === 'function') applyDashLang();
      if (running) rrState.poll = setTimeout(rrLoadStatus, 15000);
    }

    async function triggerManualSync() {
      var btn = document.getElementById('ip-sync-btn');
      if (!btn || btn.disabled) return;
      btn.disabled = true;
      var origText = btn.textContent;
      btn.textContent = dashLang === 'sk' ? 'Synchronizujem\u2026' : 'Syncing\u2026';
      try {
        var pid = currentPatientId || '';
        var resp = await fetch('/api/sync-trigger', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patient_id: pid })
        });
        if (resp.ok) {
          btn.textContent = '\u2713';
          setTimeout(function() { btn.textContent = origText; btn.disabled = false; refresh(); }, 1500);
        } else {
          var data = await resp.json();
          btn.textContent = isGateRefusal(resp, data) ? gateRefusalText(data) : (data.error || 'Error');
          setTimeout(function() { btn.textContent = origText; btn.disabled = false; }, 3000);
        }
      } catch (e) {
        btn.textContent = 'Error';
        setTimeout(function() { btn.textContent = origText; btn.disabled = false; }, 3000);
      }
    }

    async function wizardSkipToEnd() {
      if (wizardExisting) { await wizardFinish(); return; }  // nothing was created
      wizardGoToStep(4);
    }

    async function wizardFinish() {
      hideOnboarding();
      // Switch to new patient and reload. #835: by UUID (what /api/patients
      // lists and the select holds); the slug only when no UUID came back.
      currentPatientId = wizardPatientUuid || wizardPatientId;
      localStorage.setItem('oncofiles_patient_id', currentPatientId);
      await loadPatients();
      document.getElementById('patient-select').value = currentPatientId;
      refresh();
    }

    async function wizardFinishConnect() {
      await wizardFinish();
      showShareModal();
    }

    // ── Share modal ─────────────────────────────────────────────────────

    // #1390 / #1310: the same server has an address per language; the Slovak
    // one signs in under the name Zdravomat. Follows the SK/EN switch.
    var MCP_URL_EN = 'https://oncofiles.com/mcp';
    var MCP_URL_SK = 'https://zdravomat.sk/mcp';
    var shareToken = '';  // an onco_ token minted in this dialog, for the command

    function mcpUrl() { return dashLang === 'sk' ? MCP_URL_SK : MCP_URL_EN; }
    function mcpName() { return dashLang === 'sk' ? 'zdravomat' : 'oncofiles'; }

    // [sk, en] per illustration: a fixed list, never a path built from the page
    var GUIDE_IMAGES = {
      'connect-claude': ['/guide/connect-claude-sk.svg', '/guide/connect-claude.svg'],
      'connect-code': ['/guide/connect-code-sk.svg', '/guide/connect-code.svg']
    };

    /** Address, command and illustrations of the dialog in the page's language. */
    function applyMcpUrl() {
      ['share-url', 'share-url-other'].forEach(function(id) {
        var el = document.getElementById(id);
        if (el) el.textContent = mcpUrl();
      });
      updateShareInstructions();
      document.querySelectorAll('img[data-guide]').forEach(function (img) {
        var pair = GUIDE_IMAGES[img.getAttribute('data-guide')];
        if (pair) img.src = pair[dashLang === 'sk' ? 0 : 1];
      });
    }

    function showShareModal() {
      var genBtn = document.getElementById('share-gen-btn');
      genBtn.disabled = false;
      setI18n(genBtn, 'Vygenerovať token', 'Generate a token');
      setI18n(document.getElementById('share-token'), 'zatiaľ nevygenerovaný', 'not generated yet');
      shareToken = '';
      applyMcpUrl();
      // one credential for scripts: the app key, whenever the server has them on
      var keysCard = document.getElementById('keys-card');
      var keysOn = !!(keysCard && !keysCard.hidden);
      document.getElementById('share-key-note').hidden = !keysOn;
      document.getElementById('share-token-box').hidden = keysOn;
      renderShareConnected();  // #1172: "Connected (Claude.ai, 4. 12.)" per client
      // #1645 U-002: ChatGPT is "coming soon"; name the chat only when it is on
      var withChat = chatEnabled || DEMO;
      var soon = document.getElementById('share-chatgpt-soon');
      var soonChat = document.getElementById('share-chatgpt-soon-chat');
      if (soon) soon.hidden = withChat;
      if (soonChat) soonChat.hidden = !withChat;
      openDialog('share-overlay');
    }

    function hideShareModal() {
      closeDialog('share-overlay');
    }

    function copyText(elementId) {
      var text = document.getElementById(elementId).textContent;
      navigator.clipboard.writeText(text).then(function() {
        // Brief visual feedback
        var btn = document.getElementById(elementId).parentNode.querySelector('.btn');
        if (btn) {
          setI18n(btn, 'Skopírované', 'Copied');
          setTimeout(function() { setI18n(btn, 'Kopírovať', 'Copy'); }, 1500);
        }
      });
    }

    // #1390: the token is shown here, on the device that asked for it, so it
    // is minted directly (no one-time share code: the page used to redeem the
    // code itself at once, so the code it showed was already spent).
    async function generateConnectToken() {
      var btn = document.getElementById('share-gen-btn');
      btn.disabled = true;
      setI18n(btn, 'Generujem…', 'Generating…');
      try {
        var resp = await fetch('/api/patient-tokens', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patient_id: currentPatientId, label: 'connect-ai' })
        });
        var data = await resp.json();
        if (!resp.ok || !data.bearer_token) {
          setI18n(btn, 'Nepodarilo sa. Skúsiť znova', 'It did not work. Try again');
          btn.disabled = false;
          return;
        }
        setI18n(btn, 'Token vygenerovaný', 'Token generated');
        var tokenEl = document.getElementById('share-token');
        tokenEl.removeAttribute('data-sk');
        tokenEl.removeAttribute('data-en');
        tokenEl.textContent = data.bearer_token;
        shareToken = data.bearer_token;
        updateShareInstructions();
      } catch (e) {
        setI18n(btn, 'Nepodarilo sa. Skúsiť znova', 'It did not work. Try again');
        btn.disabled = false;
      }
    }

    function updateShareInstructions() {
      // Claude Code command (#1172: a remote server needs the http transport;
      // without a token Claude Code signs in through /mcp, OAuth)
      var cmd = 'claude mcp add --transport http ' + mcpName() + ' ' + mcpUrl();
      if (shareToken) cmd += " --header 'Authorization: Bearer " + shareToken + "'";
      var el = document.getElementById('share-code-cmd');
      if (el) el.textContent = cmd;
    }

    function switchShareTab(tabId) {
      ['claude-ai', 'claude-code', 'chatgpt'].forEach(function (id) {
        var tab = document.getElementById('share-tabbtn-' + id);
        document.getElementById('share-tab-' + id).hidden = id !== tabId;
        tab.setAttribute('aria-selected', id === tabId ? 'true' : 'false');
        tab.tabIndex = id === tabId ? 0 : -1;
      });
    }

    // ── One skeleton until everything above the list has answered (U-003, U-066) ──
    // The blocks above the list (what waits, first steps) show and hide in one
    // step with it, so a card that arrives late never moves the list.
    function showPageSkeleton() {
      var skel = document.getElementById('page-skeleton');
      var body = document.getElementById('page-body');
      if (skel) skel.hidden = false;
      if (body) body.hidden = true;
      if (pageRevealTimer) clearTimeout(pageRevealTimer);
      pageRevealTimer = setTimeout(revealPage, PAGE_REVEAL_MAX_MS);
    }

    function revealPage() {
      if (pageRevealTimer) { clearTimeout(pageRevealTimer); pageRevealTimer = null; }
      var skel = document.getElementById('page-skeleton');
      var body = document.getElementById('page-body');
      if (skel) skel.hidden = true;
      if (body) body.hidden = false;
    }

    // ── The parts of the page ──
    // Documents, chat, the brief before a visit, the exercise program and the
    // DNA results: tabs in the header, one part shown at a time, so neither the
    // chat nor the list is below the other. A tab is there only while its card
    // is. What waits for the person, the first steps and the event log belong
    // to the documents; the settings stay below every part (dashboard.css).
    var PAGE_TABS = [['docs', null], ['chat', 'chat-card'], ['brief', 'visit-brief-card'],
      ['exercise', 'exercise-card'], ['genetics', 'genetics-card']];
    var pageWanted = DEMO ? 'chat' : 'docs';  // the demo opens on an answered question
    var pageShown = 'docs';
    var pageScroll = {};  // where each part was left

    function parsePageHash(hash) {
      var key = String(hash || '').replace(/^#/, '');
      return PAGE_TABS.some(function (t) { return t[0] === key; }) ? key : null;
    }

    /** Show the wanted part, or the documents while its card is not there. */
    function syncPageTabs() {
      var there = PAGE_TABS.filter(function (t) {
        var card = t[1] && document.getElementById(t[1]);
        return !t[1] || (card && !card.hidden);
      }).map(function (t) { return t[0]; });
      pageShown = there.indexOf(pageWanted) === -1 ? 'docs' : pageWanted;
      PAGE_TABS.forEach(function (t) {
        var on = t[0] === pageShown;
        var tab = document.getElementById('page-tab-' + t[0]);
        var panel = document.getElementById('visit-panel-' + t[0]);
        if (tab) {
          tab.hidden = there.indexOf(t[0]) === -1;
          tab.setAttribute('aria-selected', on ? 'true' : 'false');
          tab.tabIndex = on ? 0 : -1;
        }
        if (panel) panel.hidden = !on;
      });
      var bar = document.getElementById('page-tabs');
      if (bar) bar.hidden = ADMIN_PAGE || there.length < 2 || !hasActivePatient();
      var body = document.getElementById('page-body');
      if (body) body.setAttribute('data-page', pageShown);
      var section = document.getElementById('visit-section');
      if (section) section.hidden = !document.getElementById('visit-panel-' + pageShown);
    }

    /** A tab was chosen, or something on the page leads to another part. */
    function showPage(key) {
      var before = pageShown;
      pageScroll[before] = window.scrollY || 0;
      pageWanted = key;
      syncPageTabs();
      if (pageShown === before) return;
      var tab = document.getElementById('page-tab-' + pageShown);
      if (tab && tab.scrollIntoView) tab.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      window.scrollTo(0, pageScroll[pageShown] || 0);
      writeViewHash();
    }

    var pageTabBar = document.getElementById('page-tabs');
    if (pageTabBar) pageTabBar.addEventListener('keydown', function (e) {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      var tabs = Array.prototype.filter.call(pageTabBar.querySelectorAll('[role="tab"]'), function (t) { return !t.hidden; });
      var at = tabs.indexOf(document.activeElement);
      if (at === -1) return;
      e.preventDefault();
      var next = tabs[(at + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
      showPage(next.id.replace('page-tab-', ''));
      next.focus();
    });

    // #1159: patient-scoped routes are called only while a patient is selected
    // and is in the list the server returned (never for an admin session with
    // no active patient, nor a fresh sign-in before the wizard created one):
    // every such call was an #868 acl_refused row.
    // ── Exercise program (#1353) ─────────────────────────────────────────
    // GET /api/exercise-program: the exercise_program tool's answer (groups by
    // body region, dose, frequency, the therapist's words verbatim,
    // verification, source_ref, speakable {sk, en}, version). Caregiver and
    // admin read it; an admin's read-only view gets no write buttons, a viewer
    // of #1173 gets no card. "Potvrdiť" (armed second click) and "Upraviť"
    // (dose form) POST /api/exercise-program/confirm with expected_version;
    // a 409 conflict reloads the program. "Prečítať" uses the browser's own
    // speechSynthesis with the speakable text of the UI language: nothing is
    // sent anywhere, so it works in the demo too.
    var exerciseData = null;
    var exerciseFor = null;
    var exerciseArmed = null;     // patient:id armed for confirm
    var exerciseEditing = null;   // id whose form is open
    var exerciseLinking = null;   // id whose "link a video" picker is open
    var exerciseSpeaking = null;  // id being read aloud
    var EXERCISE_DOSE_FIELDS = [
      ['sets', 'Série', 'Sets', ''],
      ['reps', 'Opakovania', 'Repetitions', ''],
      ['reps_per_side', 'Opakovania na stranu', 'Repetitions per side', ''],
      ['steps', 'Kroky', 'Steps', ''],
      ['hold_s', 'Výdrž', 'Hold', ' s'],
      ['transition_s', 'Prechod', 'Transition', ' s'],
      ['rest_s', 'Oddych', 'Rest', ' s']
    ];
    // the fields the server accepts from this form (exercises.DASHBOARD_CORRECTION_FIELDS)
    var EXERCISE_EDIT_FIELDS = [
      ['sets', 'Série', 'Sets', 'int'],
      ['reps', 'Opakovania', 'Repetitions', 'int'],
      ['reps_per_side', 'Opakovania na stranu', 'Repetitions per side', 'int'],
      ['hold_s', 'Výdrž (s)', 'Hold (s)', 'num'],
      ['frequency_per_week', 'Koľkokrát týždenne', 'Times a week', 'num'],
      ['frequency_text', 'Frekvencia (text)', 'Frequency (text)', 'text']
    ];

    function exerciseStatus(sk, en) {
      var el = document.getElementById('exercise-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    function hideExerciseCard() {
      var card = document.getElementById('exercise-card');
      if (card) card.hidden = true;
      exerciseData = null;
    }

    function exerciseNum(v) {
      var s = String(v);
      return dashLang === 'sk' ? s.replace('.', ',') : s;
    }

    function exerciseSpeechSupported() {
      return typeof window.speechSynthesis !== 'undefined' &&
        typeof window.SpeechSynthesisUtterance !== 'undefined';
    }

    function exerciseFind(id) {
      var want = Number(id);
      var found = null;
      ((exerciseData && exerciseData.groups) || []).forEach(function (g) {
        (g.exercises || []).forEach(function (ex) { if (ex.id === want) found = ex; });
      });
      return found;
    }

    // The therapist's words stay as spoken; only demo rows carry an English twin
    // (`<field>_en`, see loc()), shown when the UI is English.
    function exerciseTwin(obj, key) {
      var en = obj && obj[key + '_en'];
      return en == null || en === '' ? (obj ? obj[key] : null) : en;
    }

    function exerciseList(cls, titleSk, titleEn, lines, linesEn) {
      var box = document.createElement('div');
      box.className = 'exercise-quotes ' + cls;
      var h = document.createElement('h4');
      setI18n(h, titleSk, titleEn);
      box.appendChild(h);
      var ul = document.createElement('ul');
      var twins = Array.isArray(linesEn) && linesEn.length === lines.length ? linesEn : lines;
      lines.forEach(function (line, i) {
        var li = document.createElement('li');
        setI18n(li, line, twins[i]);  // the therapist's words, verbatim
        ul.appendChild(li);
      });
      box.appendChild(ul);
      return box;
    }

    function exerciseButton(sk, en, action) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'btn';
      b.setAttribute('data-action', action);
      setI18n(b, sk, en);
      return b;
    }

    function exerciseMark(ex) {
      var wrap = document.createElement('span');
      wrap.className = 'exercise-verification';
      var mark = document.createElement('span');
      var text = document.createElement('span');
      if (ex.unverified) {
        mark.className = 'state-mark progress';  // hollow ring: never colour alone
        var reasons = ex.unverified_reasons || [];
        if (reasons.indexOf('spoken_transcript') >= 0) setI18n(text, 'z prepisu, neoverené', 'from a transcript, unverified');
        else if (reasons.indexOf('video_frames') >= 0) setI18n(text, 'z videa, neoverené', 'from a video, unverified');
        else setI18n(text, 'neoverené', 'unverified');
      } else {
        mark.className = 'state-mark ready';
        var vl = ex.verification_label || {};
        setI18n(text, vl.sk || 'overené', vl.en || 'verified');
      }
      mark.setAttribute('aria-hidden', 'true');
      wrap.appendChild(mark);
      wrap.appendChild(text);
      return wrap;
    }

    // Time into the source recording (transcript or video), m:ss or h:mm:ss.
    function exerciseClock(seconds) {
      var s = Math.max(0, Math.round(seconds));
      var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = String(s % 60).padStart(2, '0');
      return h ? h + ':' + String(m).padStart(2, '0') + ':' + r : m + ':' + r;
    }


    // #1645 U-125: the source as a text link: label, date, where in the source.
    // A page is "strana N" / "page N"; a recording time is "čas m:ss" / "at m:ss".
    function exerciseSourceChip(ex) {
      var ref = ex.source_ref || {};
      if (!ref.document_id) return null;
      var label = ref.label || {};
      var labelSk = label.sk || 'Dokument';
      labelSk = labelSk.charAt(0).toLowerCase() + labelSk.slice(1);
      var day = (ref.date ? dayBoth(ref.date) : null);
      var sk = 'Zdroj: ' + labelSk + (day ? ', ' + day[0] : '');
      var en = 'From: ' + (label.en || 'Document') + (day ? ', ' + day[1] : '');
      if (typeof ref.offset_s === 'number') {
        var clock = exerciseClock(ref.offset_s);
        sk += ', čas ' + clock;
        en += ', at ' + clock;
      } else if (Number(ref.page) > 0) {
        sk += ', strana ' + Number(ref.page);
        en += ', page ' + Number(ref.page);
      }
      var chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'text-link exercise-source';
      chip.setAttribute('data-action', 'openExerciseSource|' + String(ref.document_id) + '|@this');
      setI18n(chip, sk, en);
      return chip;
    }

    function exerciseEditForm(ex) {
      var form = document.createElement('div');
      form.className = 'exercise-edit';
      form.id = 'exercise-edit-' + String(ex.id);
      EXERCISE_EDIT_FIELDS.forEach(function (f) {
        var label = document.createElement('label');
        var span = document.createElement('span');
        setI18n(span, f[1], f[2]);
        label.appendChild(span);
        var input = document.createElement('input');
        input.type = f[3] === 'text' ? 'text' : 'number';
        if (f[3] === 'int') { input.min = '1'; input.step = '1'; }
        if (f[3] === 'num') { input.min = '0'; input.step = 'any'; }
        if (f[3] === 'text') input.maxLength = 200;
        input.setAttribute('data-field', f[0]);
        var current = f[0] === 'frequency_per_week' ? (ex.frequency || {}).per_week
          : f[0] === 'frequency_text' ? (ex.frequency || {}).text : (ex.dose || {})[f[0]];
        input.value = current == null ? '' : String(current);
        input.setAttribute('data-initial', input.value);
        label.appendChild(input);
        form.appendChild(label);
      });
      var actions = document.createElement('div');
      actions.className = 'exercise-actions';
      actions.appendChild(exerciseButton('Uložiť', 'Save', 'saveExerciseCorrection|' + String(ex.id) + '|@this'));
      actions.appendChild(exerciseButton('Zrušiť', 'Cancel', 'cancelExerciseEdit'));
      form.appendChild(actions);
      return form;
    }

    /** A linked video / transcript of an exercise: opens that document (#1353). */
    function exerciseLinkChip(link, kindSk, kindEn) {
      var ref = link.source_ref || {};
      var id = link.document_id || ref.document_id;
      if (!id) return null;
      var day = (ref.date ? dayBoth(ref.date) : null);
      var at = typeof link.offset_s === 'number' ? exerciseClock(link.offset_s) : '';
      var chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'text-link exercise-source exercise-link-' + (link.is_confirmed ? 'confirmed' : 'proposed');
      chip.setAttribute('data-action', 'openExerciseSource|' + String(id) + '|@this');
      setI18n(chip,
        kindSk + (day ? ', ' + day[0] : '') + (at ? ', čas ' + at : '') + (link.is_confirmed ? '' : ' (návrh)'),
        kindEn + (day ? ', ' + day[1] : '') + (at ? ', at ' + at : '') + (link.is_confirmed ? '' : ' (proposed)'));
      return chip;
    }

    function renderExerciseItem(ex) {
      var li = document.createElement('li');
      li.className = 'exercise-item';
      li.id = 'exercise-' + String(ex.id);  // target of a document's back-link
      var head = document.createElement('div');
      head.className = 'exercise-head';
      var name = document.createElement('h4');
      name.className = 'exercise-name';
      var nm = ex.name || {};
      setI18n(name, nm.sk || ex.name_as_spoken || '', nm.en || ex.name_as_spoken || '');
      head.appendChild(name);
      head.appendChild(exerciseMark(ex));
      li.appendChild(head);
      if ((ex.unverified_reasons || []).indexOf('name_not_spoken') !== -1) {
        // #1353 v5: shown or dosed in the visit, but nobody said its name
        var unnamed = document.createElement('p');
        unnamed.className = 'exercise-meta';
        setI18n(unnamed, 'Názov nikto nevyslovil, toto je všeobecný návrh. Overte ho s terapeutom.',
          'Nobody said its name; this is a generic suggestion. Check it with the therapist.');
        li.appendChild(unnamed);
      }

      var parts = [[], []];
      if (ex.side_label) { parts[0].push(ex.side_label.sk); parts[1].push(ex.side_label.en); }
      EXERCISE_DOSE_FIELDS.forEach(function (f) {
        var v = (ex.dose || {})[f[0]];
        if (v == null) return;
        parts[0].push(f[1] + ': ' + exerciseNum(v) + f[3]);
        parts[1].push(f[2] + ': ' + String(v) + f[3]);
      });
      if (parts[0].length) {
        var dose = document.createElement('p');
        dose.className = 'exercise-dose';
        setI18n(dose, parts[0].join(', '), parts[1].join(', '));
        li.appendChild(dose);
      }
      var freq = ex.frequency || {};
      if (freq.text || freq.per_week != null) {
        var fp = document.createElement('p');
        fp.className = 'exercise-frequency';
        var sk = [], en = [];
        if (freq.per_week != null) { sk.push(exerciseNum(freq.per_week) + '-krát týždenne'); en.push(String(freq.per_week) + (Number(freq.per_week) === 1 ? ' time a week' : ' times a week')); }
        if (freq.text) { sk.push(freq.text); en.push(exerciseTwin(freq, 'text')); }
        setI18n(fp, 'Frekvencia: ' + sk.join(', '), 'Frequency: ' + en.join(', '));
        li.appendChild(fp);
      }
      [['position', 'Poloha', 'Position'], ['equipment', 'Pomôcky', 'Equipment']].forEach(function (f) {
        if (!ex[f[0]]) return;
        var p = document.createElement('p');
        p.className = 'exercise-meta';
        setI18n(p, f[1] + ': ' + ex[f[0]], f[2] + ': ' + exerciseTwin(ex, f[0]));
        li.appendChild(p);
      });
      if ((ex.instructions || []).length) li.appendChild(exerciseList('instructions', 'Pokyny', 'Instructions', ex.instructions, ex.instructions_en));
      if ((ex.mistakes || []).length) li.appendChild(exerciseList('mistakes', 'Chyby, ktorým sa vyhnúť', 'Mistakes to avoid', ex.mistakes, ex.mistakes_en));

      var sources = document.createElement('div');
      sources.className = 'exercise-sources';
      var actions = document.createElement('div');
      actions.className = 'exercise-actions';
      var chip = exerciseSourceChip(ex);
      if (chip) sources.appendChild(chip);
      (ex.videos || []).forEach(function (v) {
        var c = exerciseLinkChip(v, 'Video', 'Video');
        if (!c) return;
        sources.appendChild(c);
        if (!isAdminMode) {
          var un = exerciseButton('Odpojiť', 'Unlink', 'unlinkExerciseVideo|' + String(ex.id) + '|' + String(v.document_id));
          un.className = 'text-link exercise-unlink';
          sources.appendChild(un);
        }
      });
      (ex.transcripts || []).forEach(function (t) {
        if ((ex.source_ref || {}).document_id === t.document_id) return;  // already the source chip
        var c = exerciseLinkChip(t, 'Prepis', 'Transcript');
        if (c) sources.appendChild(c);
      });
      if (sources.firstChild) li.appendChild(sources);
      if (exerciseSpeechSupported()) {
        var speaking = exerciseSpeaking === ex.id;
        var read = speaking ? exerciseButton('Zastaviť', 'Stop', 'speakExercise|' + String(ex.id) + '|@this')
          : exerciseButton('Prečítať nahlas', 'Read aloud', 'speakExercise|' + String(ex.id) + '|@this');
        read.setAttribute('aria-pressed', speaking ? 'true' : 'false');
        actions.appendChild(read);
      }
      if (!isAdminMode) {
        if (ex.verification === 'unverified' || ex.verification === 'machine') {
          var confirm = exerciseButton('Potvrdiť cvik', 'Confirm exercise', 'confirmExercise|' + String(ex.id) + '|@this');
          confirm.setAttribute('data-armable', '');
          actions.appendChild(confirm);
        }
        actions.appendChild(exerciseButton('Upraviť', 'Edit', 'editExercise|' + String(ex.id)));
        if (exerciseVideoDocs().length) {
          actions.appendChild(exerciseButton('Pripojiť video', 'Link a video', 'openExerciseLink|' + String(ex.id)));
        }
      }
      li.appendChild(actions);
      if (!isAdminMode && exerciseLinking === ex.id) li.appendChild(exerciseLinkForm(ex));
      if (!isAdminMode && exerciseEditing === ex.id) li.appendChild(exerciseEditForm(ex));
      return li;
    }

    function renderExerciseProgram(data) {
      var card = document.getElementById('exercise-card');
      var box = document.getElementById('exercise-groups');
      if (!card || !box) return;
      exerciseData = data;
      if (!data || !data.count) { card.hidden = true; return; }
      clearEl(box);
      (data.groups || []).forEach(function (g) {
        var group = document.createElement('div');
        group.className = 'exercise-group';
        var h = document.createElement('h3');
        var lab = g.label || {};
        setI18n(h, lab.sk || '', lab.en || '');
        group.appendChild(h);
        var ul = document.createElement('ul');
        ul.className = 'exercise-list';
        (g.exercises || []).forEach(function (ex) { ul.appendChild(renderExerciseItem(ex)); });
        group.appendChild(ul);
        box.appendChild(group);
      });
      card.hidden = false;
    }

    async function loadExerciseProgram() {
      if (!document.getElementById('exercise-card')) return;
      if (isSharedMode || (!DEMO && !currentPatientId)) { hideExerciseCard(); return; }
      if (exerciseFor !== currentPatientId) {
        exerciseFor = currentPatientId;
        exerciseEditing = null;
        exerciseArmed = null;
        stopExerciseSpeech();
        exerciseStatus('', '');
      }
      // keep an open form: the 60 s refresh must not wipe what is being typed
      if (exerciseEditing !== null) return;
      try {
        renderExerciseProgram(await apiFetch('/api/exercise-program'));
      } catch (e) {
        hideExerciseCard();
      }
    }

    function rerenderExercises() { renderExerciseProgram(exerciseData); }

    // ── Visit brief (#1258) ──────────────────────────────────────────────
    // GET /api/visit-brief[?since=YYYY-MM-DD]: the visit_brief tool's answer
    // (what is new since the last visit, facts only, each item with its
    // source_ref). Loaded only when the person asks (never by the 60 s
    // refresh), caregiver and admin only (a #1173 viewer gets no card).
    // "Vytlačiť" clones the card into #brief-print and prints one A4 page:
    // the print stylesheet hides everything else and the source chips print
    // as text. Values carry no judgement words; a generic flag and an
    // unverified item say so in words and shape, never colour alone.
    var briefData = null;
    var briefFor = null;

    function briefStatus(sk, en) {
      var el = document.getElementById('brief-status');
      if (!el) return;
      if (!sk) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    var BRIEF_MONTHS_EN = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    // [sk, en] text of an ISO day ("28. 1. 2027" / "28 Jan 2027"); "YYYY-MM" stays a month
    function briefDay(value) {
      var s = value == null ? '' : String(value);
      var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s);
      if (m) {
        var d = Number(m[3]), mo = Number(m[2]);
        return [d + '. ' + mo + '. ' + m[1], d + ' ' + BRIEF_MONTHS_EN[mo - 1] + ' ' + m[1]];
      }
      var mm = /^(\d{4})-(\d{2})$/.exec(s);
      if (mm) return [Number(mm[2]) + '/' + mm[1], Number(mm[2]) + '/' + mm[1]];
      return ['–', '–'];
    }

    function briefNum(v) {
      if (v == null || v === '') return ['', ''];
      var s = String(v);
      return [typeof v === 'number' ? s.replace('.', ',') : s, s];
    }

    function briefText(tag, sk, en, cls) {
      var el = document.createElement(tag);
      if (cls) el.className = cls;
      setI18n(el, sk, en == null ? sk : en);
      return el;
    }

    function briefSection(sk, en) {
      var sec = document.createElement('section');
      sec.className = 'brief-section';
      sec.appendChild(briefText('h3', sk, en));
      return sec;
    }

    function briefMore(n, sk, en) {
      if (!n) return null;
      return briefText('p', sk.replace('{n}', n), en.replace('{n}', n), 'brief-more');
    }

    // #1645 U-015: only an exception carries a mark: the unverified ring + word
    // (a verified value is plain; its label is the link's tooltip)
    function briefMark() {
      var wrap = document.createElement('span');
      wrap.className = 'brief-mark';
      var mark = document.createElement('span');
      mark.className = 'state-mark progress';
      mark.setAttribute('aria-hidden', 'true');
      wrap.appendChild(mark);
      wrap.appendChild(setI18n(document.createElement('span'), 'neoverené', 'unverified'));
      return wrap;
    }

    // units as on the landing page: "10^9/L" -> "×10⁹/L"
    var BRIEF_SUP = { '0': '⁰', '1': '¹', '2': '²', '3': '³', '4': '⁴', '5': '⁵', '6': '⁶', '7': '⁷', '8': '⁸', '9': '⁹', '-': '⁻' };
    function briefUnit(unit) {
      var u = String(unit == null ? '' : unit);
      if (!/10\s*[\^*]\s*-?\d/.test(u)) return u;
      return u.replace(/(?:[×x*]\s*)?10\s*[\^*]\s*(-?\d+)/g, function (_m, exp) {
        return '×10' + exp.split('').map(function (c) { return BRIEF_SUP[c] || c; }).join('');
      }).replace(/\/l\b/, '/L');
    }

    // [sk, en] of the source in words: "laboratórne výsledky 17. 3. 2027, s. 1"
    function briefSourceWords(ref) {
      var label = ref.label || {};
      var day = briefDay(ref.date);
      var low = function (t) { return t ? t.charAt(0).toLowerCase() + t.slice(1) : t; };
      var hasDay = day[0] !== '–';
      var sk = low(label.sk || 'Dokument') + (hasDay ? ' ' + day[0] : '') + (Number(ref.page) > 0 ? ', s. ' + Number(ref.page) : '');
      var en = low(label.en || 'Document') + (hasDay ? ' ' + day[1] : '') + (Number(ref.page) > 0 ? ', p. ' + Number(ref.page) : '');
      return [sk, en];
    }

    // #1645 U-015: the value or date itself is the source link (a visible
    // underline as the cue); the print keeps the source in words next to it
    // `asText`: the link text already names the document (date, institution):
    // no source words beside it in the print
    function briefLink(ref, sk, en, vlabel, asText) {
      var frag = document.createDocumentFragment();
      var hasRef = ref && Number(ref.document_id) > 0;
      if (!hasRef) { frag.appendChild(briefText('span', sk, en)); return frag; }
      var words = briefSourceWords(ref);
      var link = document.createElement('button');
      link.type = 'button';
      link.className = 'text-link brief-link';
      link.setAttribute('data-action', 'openBriefSource|' + String(Number(ref.document_id)) + '|@this');
      setI18n(link, sk, en);
      var tip = dashLang === 'sk' ? 'Zdroj: ' + words[0] : 'Source: ' + words[1];
      if (vlabel && (vlabel.sk || vlabel.en)) tip += ' (' + (dashLang === 'sk' ? vlabel.sk : vlabel.en) + ')';
      link.setAttribute('title', tip);
      link.setAttribute('aria-label', (dashLang === 'sk' ? sk : en) + '. ' + tip);
      frag.appendChild(link);
      if (!asText) frag.appendChild(briefText('span', ' (' + words[0] + ')', ' (' + words[1] + ')', 'brief-source-text'));
      return frag;
    }

    function openBriefSource(id, btn) { openDocById(id, null, btn); }

    function briefWindowLine(data) {
      var day = briefDay(data.since);
      var start = briefDay(data.window_start);
      var src = data.since_source;
      if ((src === 'last_visit' || src === 'last_visit_institution') && data.last_visit) {
        var v = data.last_visit;
        var title = v.title || '';
        var titleEn = v.title_en || title;
        return briefText('p',
          'Od poslednej návštevy: ' + day[0] + (title ? ' (' + title + ')' : ''),
          'Since the last visit: ' + day[1] + (titleEn ? ' (' + titleEn + ')' : ''), 'brief-window');
      }
      if (src === 'argument') {
        return briefText('p', 'Od zvoleného dátumu: ' + start[0], 'Since the chosen date: ' + start[1], 'brief-window');
      }
      // #1645 U-057: a plain line, not an error
      return briefText('p', 'Od ' + start[0] + ' (posledných 90 dní). Ak bola posledná kontrola inokedy, zmeňte dátum vyššie.',
        'Since ' + start[1] + ' (the last 90 days). If your last visit was on another day, change the date above.', 'brief-window');
    }

    // #1645 U-057: one line per category, each document a tappable "date, institution"
    function briefDocuments(data) {
      var nd = data.new_documents || {};
      var sec = briefSection('Nové dokumenty (' + (nd.count || 0) + ')', 'New documents (' + (nd.count || 0) + ')');
      if (!nd.count) { sec.appendChild(briefText('p', 'Žiadne nové dokumenty.', 'No new documents.', 'brief-empty')); return sec; }
      (nd.by_category || []).forEach(function (g) {
        var lab = g.label || {};
        var line = document.createElement('p');
        line.className = 'brief-doc-line';
        line.appendChild(briefText('span', (lab.sk || g.category) + ': ', (lab.en || g.category) + ': ', 'brief-doc-cat'));
        (g.documents || []).forEach(function (doc, i) {
          if (i) line.appendChild(briefText('span', '; ', '; '));
          var day = briefDay((doc.source_ref || {}).date || doc.date);
          var inst = doc.institution || '';
          var instEn = doc.institution_en || inst;
          line.appendChild(briefLink(doc.source_ref, day[0] + (inst ? ', ' + inst : ''), day[1] + (instEn ? ', ' + instEn : ''), null, true));
        });
        if (g.omitted) line.appendChild(briefText('span', '; a ďalšie: ' + g.omitted, '; and ' + g.omitted + ' more'));
        sec.appendChild(line);
      });
      return sec;
    }

    function briefValue(p) {
      var span = document.createElement('span');
      span.className = 'brief-value';
      var num = briefNum(p.value);
      var unit = p.unit ? ' ' + briefUnit(p.unit) : '';
      var day = briefDay(p.at);
      var flagSk = '', flagEn = '';
      if (p.flag) {
        flagSk = ' [' + p.flag + (p.flag_source === 'generic' ? ', všeobecný rozsah' : '') + ']';
        flagEn = ' [' + p.flag + (p.flag_source === 'generic' ? ', generic range' : '') + ']';
      }
      var ref = p.source_ref || {};
      span.appendChild(briefLink(ref, num[0] + unit + flagSk + ' (' + day[0] + ')', num[1] + unit + flagEn + ' (' + day[1] + ')',
        p.verification_label || ref.verification_label));
      if (p.unverified) span.appendChild(briefMark());
      return span;
    }

    // #1645 U-015: one row per test: the latest value, the one before the
    // visit, older values of the window behind "More values (N)"
    function briefLabs(data) {
      var lv = data.lab_values || {};
      var codes = lv.codes || [];
      var sec = briefSection('Laboratórne hodnoty', 'Lab values');
      if (!codes.length) { sec.appendChild(briefText('p', 'Žiadne nové laboratórne hodnoty.', 'No new lab values.', 'brief-empty')); return sec; }
      var table = document.createElement('table');
      table.className = 'brief-table';
      var head = document.createElement('tr');
      head.appendChild(briefText('th', 'Ukazovateľ', 'Test'));
      head.appendChild(briefText('th', 'Posledná hodnota', 'Latest value'));
      head.appendChild(briefText('th', 'Predtým', 'Before'));
      var thead = document.createElement('thead');
      thead.appendChild(head);
      table.appendChild(thead);
      var tbody = document.createElement('tbody');
      codes.forEach(function (c) {
        var tr = document.createElement('tr');
        tr.appendChild(briefText('th', c.name_sk || c.code, c.name_en || c.code));
        var now = document.createElement('td');
        var values = c.values || [];
        if (values.length) now.appendChild(briefValue(values[0]));
        var older = values.slice(1);
        var more = older.length + (Number(c.values_omitted) || 0);
        if (more) {
          var det = document.createElement('details');
          det.className = 'brief-older';
          det.appendChild(briefText('summary', 'Ďalšie hodnoty (' + more + ')', 'More values (' + more + ')'));
          older.forEach(function (p) { det.appendChild(briefValue(p)); });
          var rest = briefMore(c.values_omitted, 'A ďalšie: {n}', 'And {n} more');
          if (rest) det.appendChild(rest);
          now.appendChild(det);
        }
        tr.appendChild(now);
        var prev = document.createElement('td');
        prev.appendChild(briefText('span', 'predtým: ', 'previously: ', 'brief-cell-label'));
        if (c.previous) prev.appendChild(briefValue(c.previous));
        else prev.appendChild(briefText('span', '–', '–'));
        tr.appendChild(prev);
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      sec.appendChild(table);
      var moreCodes = briefMore(lv.omitted, 'Ďalšie ukazovatele: {n}', 'More tests: {n}');
      if (moreCodes) sec.appendChild(moreCodes);
      return sec;
    }

    function briefImaging(data) {
      var ic = data.imaging_conclusions || {};
      var items = ic.items || [];
      var sec = briefSection('Závery zobrazovacích vyšetrení', 'Imaging conclusions');
      if (!items.length) { sec.appendChild(briefText('p', 'Žiadne nové závery.', 'No new conclusions.', 'brief-empty')); return sec; }
      var ul = document.createElement('ul');
      ul.className = 'brief-list';
      items.forEach(function (it) {
        var li = document.createElement('li');
        var day = briefDay(it.at);
        // #1645 U-027: the examination name only when it is a printed string
        var exam = typeof it.examination === 'string' ? it.examination : '';
        var head = document.createElement('div');
        head.appendChild(briefLink(it.source_ref, day[0] + (exam ? ', ' + exam : ''), day[1] + (exam ? ', ' + exam : ''),
          it.verification_label || (it.source_ref || {}).verification_label));
        if (it.unverified) head.appendChild(briefMark());
        li.appendChild(head);
        li.appendChild(briefText('p', '„' + (it.conclusion || '') + '“', '"' + (it.conclusion_en || it.conclusion || '') + '"', 'brief-quote'));
        ul.appendChild(li);
      });
      sec.appendChild(ul);
      var more = briefMore(ic.omitted, 'A ďalšie: {n}', 'And {n} more');
      if (more) sec.appendChild(more);
      return sec;
    }

    function briefPlanned(data) {
      var pl = data.planned || {};
      var items = pl.items || [];
      var sec = briefSection('Plánované termíny', 'Planned dates');
      if (!items.length) {
        sec.appendChild(briefText('p', 'V záznamoch nie je žiadny plánovaný termín od dnes.', 'The records hold no planned date from today on.', 'brief-empty'));
        return sec;
      }
      var ul = document.createElement('ul');
      ul.className = 'brief-list';
      items.forEach(function (it) {
        var li = document.createElement('li');
        var day = briefDay(it.at);
        var what = it.title || it.value || it.detail || '';
        var tail = (what ? ', ' + what : '') + (it.location ? ', ' + it.location : '');
        li.appendChild(briefLink(it.source_ref, day[0] + tail, day[1] + tail));
        if (it.unverified) li.appendChild(briefMark());
        ul.appendChild(li);
      });
      sec.appendChild(ul);
      var more = briefMore(pl.omitted, 'A ďalšie: {n}', 'And {n} more');
      if (more) sec.appendChild(more);
      return sec;
    }

    function briefReview(data) {
      var nr = data.needs_review || {};
      if (!nr.count) return null;
      var sec = briefSection('Vyžadujú pozornosť (' + nr.count + ')', 'Need attention (' + nr.count + ')');
      var ul = document.createElement('ul');
      ul.className = 'brief-list';
      (nr.items || []).forEach(function (it) {
        var li = document.createElement('li');
        var ref = it.source_ref || {};
        var label = ref.label || {};
        var day = briefDay(ref.date);
        li.appendChild(briefLink(ref, day[0] + ', ' + (label.sk || 'Dokument'), day[1] + ', ' + (label.en || 'Document'), null, true));
        ul.appendChild(li);
      });
      sec.appendChild(ul);
      var more = briefMore(nr.omitted, 'A ďalšie: {n}', 'And {n} more');
      if (more) sec.appendChild(more);
      return sec;
    }

    // #1674: a sick leave or another administrative period, dates as said; an
    // unknown date is named, a passed end is not called an end
    function briefAdmin(data) {
      var items = data.administrative || [];
      if (!items.length) return null;
      var sec = briefSection('Úradné veci', 'Administrative matters');
      var ul = document.createElement('ul');
      ul.className = 'brief-list';
      items.forEach(function (it) {
        var li = document.createElement('li');
        var label = it.label || {};
        var from = briefDay(it.valid_from);
        var until = briefDay(it.valid_until);
        var missing = it.missing || [];
        var passed = it.state === 'end_passed';
        var sk = [], en = [];
        if (it.valid_from) { sk.push('od ' + from[0]); en.push('from ' + from[1]); }
        else if (missing.indexOf('valid_from') >= 0) { sk.push('začiatok nepoznáme'); en.push('start date unknown'); }
        if (it.valid_until) {
          sk.push((passed ? 'platnosť uplynula ' : 'do ') + until[0]);
          en.push((passed ? 'validity ran out on ' : 'until ') + until[1]);
        } else if (missing.indexOf('valid_until') >= 0) { sk.push('koniec nepoznáme'); en.push('end date unknown'); }
        if (it.verification === 'unverified') { sk.push('neoverené'); en.push('not verified'); }
        setI18n(li, [(label.sk || '') + ':', sk.join(', ')].join(' '), [(label.en || '') + ':', en.join(', ')].join(' '));
        ul.appendChild(li);
      });
      sec.appendChild(ul);
      return sec;
    }

    function briefQuestions(data) {
      var sec = briefSection('Moje otázky', 'My questions');
      var qs = data.my_questions || [];
      if (qs.length) {
        var ol = document.createElement('ol');
        qs.forEach(function (q) {
          var li = document.createElement('li');
          var topic = q.topic ? q.topic + ': ' : '';
          var topicEn = (q.topic_en || q.topic) ? (q.topic_en || q.topic) + ': ' : '';
          setI18n(li, topic + (q.question || ''), topicEn + (q.question_en || q.question || ''));
          ol.appendChild(li);
        });
        sec.appendChild(ol);
      }
      // two writing lines, on paper only (#1645 U-057)
      var lines = document.createElement('div');
      lines.className = 'brief-blank-lines';
      for (var i = 0; i < 2; i++) {
        var line = document.createElement('div');
        line.className = 'brief-blank';
        line.setAttribute('aria-hidden', 'true');
        lines.appendChild(line);
      }
      sec.appendChild(lines);
      return sec;
    }

    // #1645 U-028: the printed page says whose it is, when and where it was made
    function briefPrintHead(data) {
      var p = chatCurrentPatient();
      var name = p ? String(p.display_name || '') : '';
      var nameEn = p ? String(p.display_name_en || name) : '';
      var day = briefDay(data.today);
      return briefText('p',
        (name ? name + ', ' : '') + 'pripravené ' + day[0] + ' v Zdravomate z dokumentov pacienta',
        (nameEn ? nameEn + ', ' : '') + 'prepared on ' + day[1] + ' in Oncofiles from the patient\'s documents',
        'brief-print-head');
    }

    // #1645 U-016: a fixed line in the page language (the tool's note stays for MCP)
    var BRIEF_NOTE = ['Len fakty zo záznamov, každý so zdrojom. Nič z toho nie je hodnotenie: hodnota stojí vedľa predchádzajúcej hodnoty toho istého ukazovateľa a príznaku laboratória. Hodnoty označené ako neoverené porovnajte so zdrojom.',
      'Facts from the records only, each with its source. Nothing here is an assessment: each value stands next to the previous value of the same test and the lab\'s own flag. Values marked unverified should be checked against their source.'];

    function renderVisitBrief(data) {
      var body = document.getElementById('brief-body');
      var printBtn = document.getElementById('brief-print-btn');
      if (!body) return;
      briefData = data;
      clearEl(body);
      body.appendChild(briefPrintHead(data));
      body.appendChild(briefWindowLine(data));
      // #1645 U-057: values first, the documents after them
      [briefLabs, briefImaging, briefPlanned, briefAdmin, briefReview, briefDocuments, briefQuestions].forEach(function (fn) {
        var sec = fn(data);
        if (sec) body.appendChild(sec);
      });
      body.appendChild(briefText('p', BRIEF_NOTE[0], BRIEF_NOTE[1], 'brief-note'));
      body.hidden = false;
      if (printBtn) printBtn.hidden = false;
    }

    function clearVisitBrief() {
      var body = document.getElementById('brief-body');
      var printBtn = document.getElementById('brief-print-btn');
      if (body) { clearEl(body); body.hidden = true; }
      if (printBtn) printBtn.hidden = true;
      briefData = null;
      briefStatus('', '');
    }

    // called by refresh(): hides the card for a viewer and forgets another patient's brief
    function syncVisitBrief() {
      var card = document.getElementById('visit-brief-card');
      if (!card) return;
      card.hidden = !!isSharedMode || (!DEMO && !currentPatientId);
      if (briefFor !== currentPatientId) { briefFor = currentPatientId; clearVisitBrief(); }
    }

    async function loadVisitBrief() {
      syncVisitBrief();
      var input = document.getElementById('brief-since');
      var since = input && input.value ? input.value : '';
      if (since && !/^\d{4}-\d{2}-\d{2}$/.test(since)) {
        briefStatus('Dátum zadajte ako deň.', 'Enter the date as a day.');
        return;
      }
      briefStatus('Načítavam…', 'Loading…');
      try {
        var data = await apiFetch('/api/visit-brief' + (since ? '?since=' + encodeURIComponent(since) : ''));
        if (!data || data.error) throw new Error((data && data.error) || 'no data');
        briefStatus('', '');
        renderVisitBrief(data);
      } catch (e) {
        briefStatus('Prehľad sa nepodarilo načítať. Skúste to znova.', 'The brief could not be loaded. Please try again.');
      }
    }

    function printVisitBrief() {
      var card = document.getElementById('visit-brief-card');
      if (!card || !briefData) return;
      var old = document.getElementById('brief-print');
      if (old) old.remove();
      var holder = document.createElement('div');
      holder.id = 'brief-print';
      var copy = card.cloneNode(true);
      copy.removeAttribute('id');
      copy.querySelectorAll('[id]').forEach(function (el) { el.removeAttribute('id'); });
      holder.appendChild(copy);
      document.body.appendChild(holder);
      document.body.classList.add('print-brief');
      var done = function () {
        document.body.classList.remove('print-brief');
        holder.remove();
        window.removeEventListener('afterprint', done);
      };
      window.addEventListener('afterprint', done);
      window.print();
    }

    // ── Consumer DNA test results (#1459, personal use only) ──────────────
    // GET /api/genetics (owner only; asked only for ids in /api/patients
    // genetics_patients, never in an admin's read-only view or for a viewer):
    // items = the genetic_predispositions tool's fields (printed title and
    // status, category, capture dates, new / changed since the last import).
    // Status by shape, never colour alone: variant found = filled disc, not
    // found = hollow ring, other = dash. Groups collapse through the
    // dispatcher (toggleGeneticsGroup). No import button here (operator side).
    var geneticsPatientIds = new Set();
    var geneticsData = null;
    var geneticsCollapsed = {};
    var GENETICS_CATEGORY_TEXT = {
      health_risk: ['Zdravotné predispozície', 'Health predispositions'],
      carrier_status: ['Nosičstvo', 'Carrier status'],
      drug_response: ['Reakcia na lieky', 'Drug response'],
      traits: ['Vlastnosti', 'Traits'],
      wellness: ['Životný štýl', 'Wellness'],
      ancestry: ['Pôvod', 'Ancestry'],
      other: ['Iné', 'Other']
    };
    var GENETICS_CATEGORY_ORDER = ['health_risk', 'carrier_status', 'drug_response', 'traits', 'wellness', 'ancestry', 'other'];
    var GENETICS_STATUS_MARK = { variant_found: 'found', variant_not_found: 'not-found', other: 'other' };
    var GENETICS_STATUS_TEXT = {
      variant_found: ['Variant nájdený', 'Variant found'],
      variant_not_found: ['Variant nenájdený', 'Variant not found'],
      other: ['Iný výsledok', 'Other result']
    };

    function hideGeneticsCard() {
      var card = document.getElementById('genetics-card');
      if (card) card.hidden = true;
      geneticsData = null;
    }

    function geneticsBadge(kind, sk, en) {
      var b = document.createElement('span');
      b.className = 'genetics-badge ' + kind;
      setI18n(b, sk, en);
      return b;
    }

    function renderGeneticsItem(item) {
      var li = document.createElement('li');
      li.className = 'genetics-item';
      var mark = document.createElement('span');
      mark.className = 'genetics-mark ' + (GENETICS_STATUS_MARK[item.status] || 'other');
      mark.setAttribute('aria-hidden', 'true');
      li.appendChild(mark);
      var title = document.createElement('span');
      title.className = 'genetics-title';
      if (item.title_printed) title.textContent = item.title_printed;
      else setI18n(title, 'Bez názvu (' + item.provider_code + ')', 'No title (' + item.provider_code + ')');
      li.appendChild(title);
      var status = document.createElement('span');
      status.className = 'genetics-status';
      var st = GENETICS_STATUS_TEXT[item.status] || GENETICS_STATUS_TEXT.other;
      if (item.status === 'other' && item.status_printed) status.textContent = item.status_printed;
      else setI18n(status, st[0], st[1]);
      li.appendChild(status);
      if (item.new_since_last_import) li.appendChild(geneticsBadge('new', 'Nové', 'New'));
      if (item.changed_since_last_import) li.appendChild(geneticsBadge('changed', 'Zmenené', 'Changed'));
      var dates = document.createElement('span');
      dates.className = 'genetics-dates';
      var first = dayBoth(item.first_seen);
      var last = dayBoth(item.last_seen);
      if (item.missing_in_last_import) {
        setI18n(dates, 'naposledy v správe z ' + last[0] + ', v novšej chýba', 'last in the report of ' + last[1] + ', missing in a newer one');
      } else if (first[0] === last[0]) {
        setI18n(dates, 'v správe od ' + first[0], 'in the report since ' + first[1]);
      } else {
        setI18n(dates, 'od ' + first[0] + ', naposledy ' + last[0], 'since ' + first[1] + ', last ' + last[1]);
      }
      li.appendChild(dates);
      return li;
    }

    function renderGenetics(data) {
      var card = document.getElementById('genetics-card');
      var box = document.getElementById('genetics-groups');
      if (!card || !box) return;
      if (!data || !data.available || !(data.items || []).length) { hideGeneticsCard(); return; }
      geneticsData = data;
      var meta = document.getElementById('genetics-meta');
      if (meta) {
        var last = data.last_snapshot || {};
        var sk = 'Posledný import: ' + fmtDate(last.imported_at, 'sk') + ' (správa z ' + fmtDate(last.captured_at, 'sk') + ')';
        var en = 'Last import: ' + fmtDate(last.imported_at, 'en') + ' (report of ' + fmtDate(last.captured_at, 'en') + ')';
        if (data.new_count) { sk += ', nové: ' + data.new_count; en += ', new: ' + data.new_count; }
        if (data.changed_count) { sk += ', zmenené: ' + data.changed_count; en += ', changed: ' + data.changed_count; }
        setI18n(meta, sk, en);
      }
      var groups = {};
      (data.items || []).forEach(function (item) {
        var cat = GENETICS_CATEGORY_TEXT[item.category] ? item.category : 'other';
        (groups[cat] = groups[cat] || []).push(item);
      });
      clearEl(box);
      GENETICS_CATEGORY_ORDER.forEach(function (cat) {
        var list = groups[cat];
        if (!list) return;
        var collapsed = !!geneticsCollapsed[cat];
        var group = document.createElement('div');
        group.className = 'genetics-group';
        var toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'genetics-group-toggle';
        toggle.setAttribute('data-action', 'toggleGeneticsGroup|' + cat);
        toggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
        toggle.setAttribute('aria-controls', 'genetics-list-' + cat);
        var label = document.createElement('span');
        var lab = GENETICS_CATEGORY_TEXT[cat];
        setI18n(label, lab[0], lab[1]);
        toggle.appendChild(label);
        var count = document.createElement('span');
        count.className = 'genetics-count';
        count.textContent = '(' + list.length + ')';
        toggle.appendChild(count);
        var chevron = document.createElement('span');
        chevron.className = 'chevron';
        chevron.setAttribute('aria-hidden', 'true');
        toggle.appendChild(chevron);
        group.appendChild(toggle);
        var ul = document.createElement('ul');
        ul.className = 'genetics-list';
        ul.id = 'genetics-list-' + cat;
        ul.hidden = collapsed;
        list.forEach(function (item) { ul.appendChild(renderGeneticsItem(item)); });
        group.appendChild(ul);
        box.appendChild(group);
      });
      card.hidden = false;
    }

    function toggleGeneticsGroup(cat) {
      geneticsCollapsed[cat] = !geneticsCollapsed[cat];
      renderGenetics(geneticsData);
    }

    async function loadGenetics() {
      if (!document.getElementById('genetics-card')) return;
      if (!DEMO && (isAdminMode || isSharedMode || !currentPatientId || !geneticsPatientIds.has(currentPatientId))) {
        hideGeneticsCard();
        return;
      }
      try {
        renderGenetics(await apiFetch('/api/genetics'));
      } catch (e) {
        hideGeneticsCard();
      }
    }

    // ── Apps and artifacts (#1408) ────────────────────────────────────────
    // GET /api/artifacts: the builder's registered artifacts ({"enabled": false}
    // while ARTIFACT_REGISTRY_ENABLED is off). Read-only list; archiving is the
    // one write (POST /api/artifacts/archive, armed second click, owner only).
    var artifactsArmed = null;

    var ARTIFACT_CLIENT_TEXT = {
      claude: ['Claude', 'Claude'],
      chatgpt: ['ChatGPT', 'ChatGPT'],
      loopback: ['Aplikácia na počítači', 'App on this computer'],
      bearer: ['Token', 'Bearer token'],
      stdio: ['Lokálne', 'Local'],
      other: ['Iný klient', 'Other client']
    };

    function artifactsStatus(sk, en) {
      var el = document.getElementById('artifacts-status');
      if (!el) return;
      if (!sk && !en) { el.hidden = true; el.textContent = ''; return; }
      setI18n(el, sk, en);
      el.hidden = false;
    }

    // #1618: a link an assistant stored is never a plain link: the person first
    // sees where it leads. Use assistantLink() wherever such a link is shown.

    /** The parsed URL of a stored link, or null when it may not be opened. */
    function safeAssistantUrl(value) {
      try {
        var u = new URL(String(value || ''));
        return u.protocol === 'https:' && u.hostname && !u.username && !u.password ? u : null;
      } catch (e) { return null; }
    }

    /** A button that asks before it opens the link; null = show plain text. */
    function assistantLink(value) {
      var url = safeAssistantUrl(value);
      if (!url) return null;
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'assistant-link';
      btn.setAttribute('data-link', url.href);
      btn.setAttribute('data-action', 'openAssistantLink|@this');
      return btn;
    }

    function openAssistantLink(btn) {
      var url = safeAssistantUrl(btn.getAttribute('data-link'));
      if (!url) return;
      // the host as the browser resolves it: look-alike letters show as xn--…
      document.getElementById('assistant-link-host').textContent = url.host;
      document.getElementById('assistant-link-open').href = url.href;
      openDialog('assistant-link-overlay');
    }

    function closeAssistantLink() { closeDialog('assistant-link-overlay'); }

    function hideArtifactsCard() {
      var card = document.getElementById('artifacts-card');
      if (card) card.hidden = true;
    }

    function renderArtifacts(data) {
      var card = document.getElementById('artifacts-card');
      var list = document.getElementById('artifacts-list');
      if (!card || !list) return;
      var items = (data && data.enabled && data.artifacts) || [];
      if (!items.length) { card.hidden = true; return; }
      clearEl(list);
      items.forEach(function (a) {
        var li = document.createElement('li');
        li.className = 'artifacts-row';
        var name = document.createElement('span');
        name.className = 'artifacts-title';
        var link = assistantLink(a.url);
        setI18n(link || name, String(a.title || ''), demoEn(a.title));
        if (link) name.appendChild(link);
        li.appendChild(name);
        var meta = document.createElement('span');
        meta.className = 'artifacts-meta';
        var client = ARTIFACT_CLIENT_TEXT[a.client_kind] || ARTIFACT_CLIENT_TEXT.other;
        var day = dayBoth(a.last_version_at || a.updated_at);
        var v = String(a.version || 1);
        setI18n(meta, client[0] + ', verzia ' + v + ', ' + day[0], client[1] + ', version ' + v + ', ' + day[1]);
        li.appendChild(meta);
        if (!isAdminMode && a.status === 'active') {
          var btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'btn';
          btn.setAttribute('data-action', 'archiveArtifact|' + String(a.artifact_id) + '|@this');
          btn.setAttribute('data-armable', '');
          setI18n(btn, 'Archivovať', 'Archive');
          li.appendChild(btn);
        }
        list.appendChild(li);
      });
      card.hidden = false;
    }

    async function loadArtifacts() {
      if (!document.getElementById('artifacts-card')) return;
      if (isSharedMode || (!DEMO && !currentPatientId)) { hideArtifactsCard(); return; }
      try {
        renderArtifacts(await apiFetch('/api/artifacts'));
      } catch (e) {
        hideArtifactsCard();
      }
    }

    async function archiveArtifact(id, btn) {
      if (isAdminMode || !currentPatientId) return;
      var key = currentPatientId + ':' + String(id);
      if (artifactsArmed !== key) {
        artifactsArmed = key;
        armButton(btn);
        setTimeout(function () {
          if (artifactsArmed !== key) return;
          artifactsArmed = null;
          disarmButton(btn, 'Archivovať', 'Archive');
        }, 6000);
        return;
      }
      artifactsArmed = null;
      if (btn) { btn.classList.remove('armed'); btn.disabled = true; }
      try {
        var res = await postMembers('/api/artifacts/archive', { artifact_id: String(id) });
        if (!res) return;
        if (!res.ok) { artifactsStatus('Archivovanie sa nepodarilo.', 'Archiving failed.'); return; }
        artifactsStatus('Archivované.', 'Archived.');
        await loadArtifacts();
      } catch (e) {
        artifactsStatus('Archivovanie sa nepodarilo.', 'Archiving failed.');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    function openExerciseSource(id, btn) { openDocById(id, null, btn); }

    /** From a document's detail to its exercise in the card (#1353 back-link). */
    function showExercise(id) {
      var li = document.getElementById('exercise-' + String(id));
      if (!li) return;
      if (quickLook.id !== null) closeQuickLook();
      li.scrollIntoView({ block: 'center', behavior: demoReducedMotion() ? 'auto' : 'smooth' });
      li.classList.add('exercise-flash');
      setTimeout(function () { li.classList.remove('exercise-flash'); }, 2000);
    }

    /** The "In the exercise program" box of a transcript / video detail. */
    // #1137: the automatic extraction gave up on this document's values.
    // One plain line; the document itself stays stored and "Ready".
    /** #1645 U-068: the one status line of a ready document. */
    function buildReadyLine() {
      var p = document.createElement('p');
      p.className = 'detail-ready';
      p.appendChild(stateMark('ready'));
      p.appendChild(setI18n(document.createElement('span'),
        'Pripravené: dokument je spracovaný a váš AI asistent v ňom vie hľadať.',
        'Ready: the document is processed and your AI assistant can search it.'));
      return p;
    }

    /** #1645 U-068: the values read from this document (name, value, unit,
        flag, verification). Unverified values say so in a shape and a word;
        a flag against a generic range says so too. */
    function buildDocValues(data) {
      var list = (data && data.values) || [];
      if (!list.length) return null;
      var box = document.createElement('section');
      box.className = 'doc-values';
      box.appendChild(setI18n(document.createElement('h4'), 'Hodnoty z tejto správy', 'Values in this report'));
      var table = document.createElement('table');
      table.className = 'doc-values-table';
      var tbody = document.createElement('tbody');
      list.forEach(function (v) {
        var tr = document.createElement('tr');
        var label = String(v.label || v.code || '');
        tr.appendChild(setI18n(document.createElement('th'), label, v.label_en || label));
        var num = v.value == null ? '' : String(v.value);
        var numSk = typeof v.value === 'number' ? num.replace('.', ',') : num;
        var unit = v.unit ? ' ' + briefUnit(v.unit) : '';
        var flagSk = '', flagEn = '';
        if (v.flag) {
          flagSk = ' [' + v.flag + (v.flag_source === 'generic' ? ', všeobecný rozsah' : '') + ']';
          flagEn = ' [' + v.flag + (v.flag_source === 'generic' ? ', generic range' : '') + ']';
        }
        tr.appendChild(setI18n(document.createElement('td'), numSk + unit + flagSk, num + unit + flagEn));
        var state = document.createElement('td');
        var unverified = v.verification === 'unverified';
        var mark = document.createElement('span');
        mark.className = 'state-mark ' + (unverified ? 'progress' : 'ready');
        mark.setAttribute('aria-hidden', 'true');
        state.appendChild(mark);
        var vl = v.verification_label || {};
        state.appendChild(setI18n(document.createElement('span'),
          unverified ? 'neoverené' : (vl.sk || 'overené'), unverified ? 'unverified' : (vl.en || 'verified')));
        tr.appendChild(state);
        if (Number(v.page) > 0) {
          tr.appendChild(setI18n(document.createElement('td'), 'strana ' + Number(v.page), 'page ' + Number(v.page)));
        } else {
          tr.appendChild(document.createElement('td'));
        }
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      box.appendChild(table);
      return box;
    }

    function buildValuesNote(data) {
      if (!data || data.values_state !== 'gave_up') return null;
      var p = document.createElement('p');
      p.className = 'doc-values-note';
      setI18n(p,
        'Hodnoty z tohto dokumentu sa nepodarilo prečítať automaticky. Dokument je uložený a dá sa otvoriť.',
        'Values from this document could not be read automatically. The document is stored and can be opened.');
      return p;
    }

    // #1618: this file was filed by approving a mail from an unverified
    // sender in the quarantine card. One plain line, codes from the server.
    function buildOriginNote(data) {
      var o = data && data.origin;
      if (!o || o.kind !== 'quarantine_approved') return null;
      var p = document.createElement('p');
      p.className = 'doc-values-note doc-origin-note';
      var day = o.approved_at ? dayBoth(o.approved_at) : null;
      var forged = o.reason === 'auth_failed';
      setI18n(p,
        (forged
          ? 'Súbor prišiel e-mailom, ktorý sa vydával za vašu adresu, ale nebol podpísaný vaším poskytovateľom pošty.'
          : 'Súbor prišiel e-mailom od neovereného odosielateľa.')
          + ' Do záznamov ste ho pridali schválením v časti Čaká na vaše schválenie' + (day ? ' (' + day[0] + ')' : '') + '.',
        (forged
          ? 'This file came by an e-mail that claimed your address but was not signed by your mail provider.'
          : 'This file came by e-mail from an unverified sender.')
          + ' You added it by approving it under Waiting for your approval' + (day ? ' (' + day[1] + ')' : '') + '.');
      return p;
    }

    function buildExerciseBackLinks(data) {
      var list = (data && data.exercises) || [];
      if (!list.length || isSharedMode) return null;
      var box = document.createElement('div');
      box.className = 'doc-exercises';
      var h = document.createElement('p');
      h.className = 'doc-exercises-title';
      setI18n(h, 'V cvičebnom programe', 'In the exercise program');
      box.appendChild(h);
      list.forEach(function (ex) {
        var nm = ex.name || {};
        var at = typeof ex.offset_s === 'number' ? exerciseClock(ex.offset_s) : '';
        var b = document.createElement('button');
        b.type = 'button';
        b.className = 'btn';
        b.setAttribute('data-action', 'showExercise|' + String(ex.id));
        setI18n(b, (nm.sk || '') + (at ? ', čas ' + at : '') + (ex.is_confirmed ? '' : ' (návrh)'),
          (nm.en || nm.sk || '') + (at ? ', at ' + at : '') + (ex.is_confirmed ? '' : ' (proposed)'));
        box.appendChild(b);
      });
      return box;
    }

    function stopExerciseSpeech() {
      exerciseSpeaking = null;
      if (exerciseSpeechSupported()) window.speechSynthesis.cancel();
    }

    function speakExercise(id) {
      if (!exerciseSpeechSupported()) return;
      var ex = exerciseFind(id);
      if (!ex) return;
      var wasThis = exerciseSpeaking === ex.id;
      stopExerciseSpeech();
      if (!wasThis) {
        var text = (ex.speakable || {})[dashLang] || (ex.speakable || {}).en || '';
        if (text) {
          var u = new window.SpeechSynthesisUtterance(text);
          u.lang = dashLang === 'sk' ? 'sk-SK' : 'en-GB';
          u.onend = u.onerror = function () {
            if (exerciseSpeaking === ex.id) { exerciseSpeaking = null; rerenderExercises(); }
          };
          exerciseSpeaking = ex.id;
          window.speechSynthesis.speak(u);
        }
      }
      rerenderExercises();
    }

    /** The patient's videos in the document list, newest first (#1353 manual links). */
    function exerciseVideoDocs() {
      return (docsData || []).filter(function (d) { return d && d.category === 'video' && /^\d+$/.test(String(d.id)); })
        .slice().sort(function (a, b) { return String(b.date || '').localeCompare(String(a.date || '')); });
    }

    function exerciseLinkForm(ex) {
      var form = document.createElement('div');
      form.className = 'exercise-edit';
      form.id = 'exercise-link-' + String(ex.id);
      var label = document.createElement('label');
      var span = document.createElement('span');
      setI18n(span, 'Video', 'Video');
      label.appendChild(span);
      var sel = document.createElement('select');
      sel.id = 'exercise-link-select-' + String(ex.id);
      var linked = {};
      (ex.videos || []).forEach(function (v) { linked[String(v.document_id)] = true; });
      exerciseVideoDocs().forEach(function (d) {
        if (linked[String(d.id)]) return;
        var o = document.createElement('option');
        o.value = String(d.id);
        o.textContent = fmtDate(d.date) + ', ' + String(loc(d, 'filename') || '').slice(0, 60);
        sel.appendChild(o);
      });
      label.appendChild(sel);
      form.appendChild(label);
      form.appendChild(exerciseButton('Pripojiť', 'Link', 'saveExerciseLink|' + String(ex.id) + '|@this'));
      form.appendChild(exerciseButton('Zrušiť', 'Cancel', 'cancelExerciseLink'));
      return form;
    }

    function openExerciseLink(id) {
      if (isAdminMode) return;
      exerciseLinking = Number(id);
      exerciseStatus('', '');
      rerenderExercises();
      var sel = document.getElementById('exercise-link-select-' + String(exerciseLinking));
      if (sel) sel.focus();
    }

    function cancelExerciseLink() {
      exerciseLinking = null;
      rerenderExercises();
    }

    async function postExerciseLink(payload) {
      payload.patient_id = currentPatientId;
      var resp = await fetch('/api/exercise-program/link', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (resp.status === 401) { logout(); return null; }
      return { ok: resp.ok, status: resp.status };
    }

    async function saveExerciseLink(id, btn) {
      if (isAdminMode || !currentPatientId) return;
      var sel = document.getElementById('exercise-link-select-' + String(id));
      var docId = sel ? Number(sel.value) : 0;
      if (!docId) { exerciseStatus('Vyberte video.', 'Choose a video.'); return; }
      if (btn) btn.disabled = true;
      try {
        var res = await postExerciseLink({ prescription_id: Number(id), document_id: docId });
        if (!res) return;
        if (!res.ok) { exerciseStatus('Pripojenie sa nepodarilo.', 'Linking failed.'); return; }
        exerciseLinking = null;
        exerciseStatus('Video je pripojené k cviku.', 'The video is linked to the exercise.');
        await loadExerciseProgram();
      } catch (e) {
        exerciseStatus('Pripojenie sa nepodarilo.', 'Linking failed.');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function unlinkExerciseVideo(id, docId) {
      if (isAdminMode || !currentPatientId) return;
      try {
        var res = await postExerciseLink({ prescription_id: Number(id), document_id: Number(docId), unlink: true });
        if (!res) return;
        if (!res.ok) { exerciseStatus('Odpojenie sa nepodarilo.', 'Unlinking failed.'); return; }
        exerciseStatus('Video je odpojené.', 'The video is unlinked.');
        await loadExerciseProgram();
      } catch (e) {
        exerciseStatus('Odpojenie sa nepodarilo.', 'Unlinking failed.');
      }
    }

    async function postExercise(payload) {
      payload.patient_id = currentPatientId;
      var resp = await fetch('/api/exercise-program/confirm', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (resp.status === 401) { logout(); return null; }
      var data = null;
      try { data = await resp.json(); } catch (e) { data = null; }
      return { ok: resp.ok, status: resp.status, data: data };
    }

    async function exerciseAfterPost(res, okSk, okEn) {
      if (!res) return;
      if (res.status === 409) {
        exerciseEditing = null;
        exerciseStatus('Položka sa medzitým zmenila; zobrazuje sa aktuálna verzia.',
          'The item changed in the meantime; the current version is shown.');
      } else if (!res.ok) {
        exerciseStatus('Uloženie sa nepodarilo. Skontrolujte hodnoty.', 'Saving failed. Check the values.');
        return;
      } else {
        exerciseEditing = null;
        exerciseStatus(okSk, okEn);
      }
      await loadExerciseProgram();
    }

    async function confirmExercise(id, btn) {
      if (isAdminMode || !currentPatientId) return;
      var ex = exerciseFind(id);
      if (!ex) return;
      var key = currentPatientId + ':' + String(ex.id);
      if (exerciseArmed !== key) {
        exerciseArmed = key;
        armButton(btn);
        exerciseStatus('Súhlasí s terapeutom?', 'Matches the therapist?');
        setTimeout(function () {
          if (exerciseArmed !== key) return;
          exerciseArmed = null;
          disarmButton(btn, 'Potvrdiť cvik', 'Confirm exercise');
          exerciseStatus('', '');
        }, 6000);
        return;
      }
      exerciseArmed = null;
      if (btn) { btn.classList.remove('armed'); btn.disabled = true; }
      try {
        var res = await postExercise({ prescription_id: ex.id, expected_version: ex.version });
        await exerciseAfterPost(res, 'Cvik je potvrdený.', 'The exercise is confirmed.');
      } catch (e) {
        exerciseStatus('Potvrdenie sa nepodarilo.', 'Confirming failed.');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    function editExercise(id) {
      if (isAdminMode) return;
      exerciseEditing = Number(id);
      exerciseStatus('', '');
      rerenderExercises();
      var form = document.getElementById('exercise-edit-' + String(exerciseEditing));
      var first = form ? form.querySelector('input') : null;
      if (first) first.focus();
    }

    function cancelExerciseEdit() {
      exerciseEditing = null;
      rerenderExercises();
    }

    async function saveExerciseCorrection(id, btn) {
      if (isAdminMode || !currentPatientId) return;
      var ex = exerciseFind(id);
      var form = document.getElementById('exercise-edit-' + String(id));
      if (!ex || !form) return;
      var corrections = {};
      var bad = false;
      form.querySelectorAll('input[data-field]').forEach(function (input) {
        var raw = String(input.value || '').trim();
        if (raw === input.getAttribute('data-initial')) return;
        var field = input.getAttribute('data-field');
        if (raw === '') { corrections[field] = null; return; }
        if (field === 'frequency_text') { corrections[field] = raw; return; }
        var n = Number(raw.replace(',', '.'));
        if (!isFinite(n)) { bad = true; return; }
        corrections[field] = n;
      });
      if (bad) { exerciseStatus('Zadajte číslo.', 'Enter a number.'); return; }
      if (!Object.keys(corrections).length) {
        exerciseStatus('Nič sa nezmenilo.', 'Nothing changed.');
        return;
      }
      if (btn) btn.disabled = true;
      try {
        var res = await postExercise({ prescription_id: ex.id, expected_version: ex.version, corrections: corrections });
        await exerciseAfterPost(res, 'Úprava je uložená.', 'The correction is saved.');
      } catch (e) {
        exerciseStatus('Uloženie sa nepodarilo.', 'Saving failed.');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    function hasActivePatient() {
      if (DEMO) return true;
      return !!currentPatientId && patientsCache.some(function(p) {
        return p.patient_id === currentPatientId;
      });
    }

    /** #1657: Google offers the account it remembers after a sign-out. An account
     *  without any patient names itself (empty page, wizard step 1), so nobody
     *  creates a second patient by mistake. */
    function syncAccountNote() {
      var email = sessionStorage.getItem('oncofiles_email') || '';
      var show = !DEMO && !!email && patientsListOk && patientsCache.length === 0;
      document.querySelectorAll('.account-note').forEach(function (box) {
        box.hidden = !show;
        if (!show) return;
        setI18n(box.querySelector('p'), 'Prihlásenie účtom ' + email + '. Čakali ste tu svoje záznamy?',
          'You are signed in as ' + email + '. Expected your records?');
      });
    }

    function useAnotherAccount() {
      hideOnboarding();
      logout();
    }

    /** Nobody to show: "Create patient" (or the sharing offer above it), never
     *  an empty table. A list that never answered is an error, not "no patient". */
    function showNoPatientState() {
      var content = document.getElementById('patient-content');
      if (content) content.hidden = true;
      var empty = document.getElementById('no-patient');
      if (empty) empty.hidden = !patientsListOk;
      pageWanted = 'docs';
      syncPageTabs();
      syncAccountNote();
      document.querySelectorAll('header .connect-btn').forEach(function (b) { b.hidden = true; });
      if (!patientsListOk) showRefreshFailed();
      revealPage();
    }

    function hideNoPatientState() {
      var content = document.getElementById('patient-content');
      if (content) content.hidden = false;
      var empty = document.getElementById('no-patient');
      if (empty) empty.hidden = true;
      document.querySelectorAll('header .connect-btn').forEach(function (b) { b.hidden = false; });
    }

    /** U-001: the only word about the connection, and only when a refresh failed. */
    function showRefreshFailed() {
      showError(dashLang === 'sk' ? 'Údaje sa nepodarilo obnoviť. Skúsime to znova o minútu.'
        : 'Could not refresh. Trying again in a minute.');
    }

    async function refresh() {
      if (ADMIN_PAGE) { await refreshAdminPage(); return; }
      hideError();
      if (!hasActivePatient()) {
        // /api/patients is not patient-scoped: retry it only when it never answered.
        if (!patientsListOk) await loadPatients();
        if (!hasActivePatient()) { showNoPatientState(); return; }
      }
      hideNoPatientState();

      // Stale-while-revalidate: draw the last known state before the fetch, so
      // a slow or failed answer still has something to show (#469 Phase 5).
      _hydrateFromSwrCache();

      var anyOk = false;
      var errors = [];
      // First 503 wins — we show one friendly banner + auto-retry at Retry-After
      // instead of the red "Partial load failure" cascade. See #469.
      var breakerError = null;
      function trackBreaker(e) {
        if (e && e.status === 503 && e.retryAfterMs) {
          if (!breakerError) breakerError = e;
          return true;
        }
        return false;
      }
      // Sequential fetches: the server holds one DB connection.
      // Each section is independent: one failure doesn't block the others.
      try {
        var status = await apiFetch('/status');
        renderStatus(status);
        _swrSet('status', status);
        anyOk = true;
      } catch (e) {
        if (e.message === 'Unauthorized') return;
        if (!trackBreaker(e)) errors.push('status: ' + e.message);
      }
      try {
        // The whole list in one call (the per-patient cap is far below 2000);
        // tiles, search and sorting then work in the browser without a round trip.
        var docs = await apiFetch('/api/documents?filter=all&limit=2000');
        renderDocs(docs);
        _swrSet('documents', docs);
        anyOk = true;
        openPendingDeepLink();  // #1051: /dashboard#doc=<id>, once the list is there
      } catch (e) {
        if (!trackBreaker(e)) errors.push('documents: ' + e.message);
      }
      try {
        var activity = await apiFetch('/api/activity?limit=30');
        renderActivity(activity);
        _swrSet('activity', activity);
        anyOk = true;
      } catch (e) {
        if (!trackBreaker(e)) { console.warn('Activity fetch failed:', e); renderActivity(null); }
      }
      // Everything above the list, then the page shows at once (revealPage).
      // #950: the document e-mail address (once per patient; hides itself on any
      // error); the first step offers it, so it comes before the steps.
      await loadInboundAddress(false);
      // #1172: first steps (incl. the #950 trial lines); steps change as documents are read.
      await loadOnboarding();
      if (DEMO) await loadChat();  // the demo opens on it, above the list
      // #950 quarantine: attachments from other senders waiting for approval.
      await loadQuarantine();
      // #1562: health facts an assistant saved, waiting for the owner (hidden while empty / off / viewer / admin view).
      await loadHealthFactsCard();
      // Rules an assistant proposed, waiting for the caregiver (hidden while none / viewer / admin view).
      await loadRulesCard();
      syncDrivePrompt();
      syncDriveDisconnect();
      syncVisitBrief();
      syncPageTabs();
      revealPage();
      openPendingSettings(false);
      // Below the list. #1023: the chat's suggested questions (once per patient; no model call).
      await loadChat();
      // #1353: the exercise program (hidden while empty or for a viewer).
      await loadExerciseProgram();
      // #1459: consumer DNA test results (listed patients, owner only; hides itself otherwise).
      await loadGenetics();
      syncPageTabs();
      // Settings and connections. #1318: data sources (owner only; hides itself otherwise).
      await loadSources();
      // #1305: Apple Health (owner only; hides itself otherwise).
      await loadAppleHealth();
      // #1306: Withings (listed patients only; hides itself otherwise).
      await loadWithings();
      // #1562: connected assistants of the account (fetched once per page; hidden for a viewer / admin view).
      await loadConnectedAssistants(false);
      syncRecordCard();
      // #1173: people with read-only access (owner only; hides itself otherwise).
      await loadMembers();
      // #1386: apps and keys (owner only; hides itself otherwise).
      await loadBuilderKeys();
      // #1408: the registered apps and artifacts (hidden while off, empty or for a viewer).
      await loadArtifacts();
      openPendingSettings(true);
      // Budget pill (#442) — fire-and-forget, hides itself when tier is admin/paid_*.
      updateBudgetPill();
      updateAccountAdmin();

      // 503 — show friendly SK/EN countdown + auto-retry instead of a
      // red cascade. Any data we DID render during the partial load stays visible.
      if (breakerError) {
        showBreakerBanner(breakerError.retryAfterMs);
        return;
      }

      if (errors.length) {
        // #1645 U-073: plain words; the failing request is in the console only
        console.warn('Dashboard refresh failed:', errors.join('; '));
        if (!anyOk) showRefreshFailed();
        else showError(dashLang === 'sk' ? 'Časť údajov sa nepodarilo načítať. Skúsime to znova o minútu.'
          : 'Some data could not be loaded. We will try again in a minute.');
      }
    }

    // ── Renderers ────────────────────────────────────────────────────────

    function fmtUptime(sec) {
      if (!sec || sec <= 0) return '-';
      var days = Math.floor(sec / 86400);
      var hours = Math.floor((sec % 86400) / 3600);
      var mins = Math.floor((sec % 3600) / 60);
      return days > 0 ? days + 'd ' + hours + 'h' : hours > 0 ? hours + 'h ' + mins + 'm' : mins + 'm';
    }

    function renderStatus(s) {
      window._lastStatus = s;
      var versionEl = document.getElementById('version-label');
      if (versionEl) versionEl.textContent = 'v' + (s.version || '?');

      var gs = s.google_services || {};
      // #1645 U-042: Gmail and Calendar exist only while their switch is on
      var gcOn = !!gs.gmail_calendar_enabled;
      ['ip-gmail-row', 'ip-cal-row'].forEach(function(id) {
        var row = document.getElementById(id);
        if (row) row.hidden = !gcOn;
      });
      // The selected patient's Google connection (the admin page only)
      var ipEmail = document.getElementById('ip-email');
      if (ipEmail) ipEmail.textContent = gs.owner_email || '–';
      [['drive', 'drive'], ['gmail', 'gmail'], ['cal', 'calendar']].forEach(function(pair) {
        var dot = document.getElementById('ip-' + pair[0] + '-dot');
        var txt = document.getElementById('ip-' + pair[0] + '-text');
        var on = !!gs[pair[1]];
        if (dot) dot.className = 'ip-status ' + (on ? 'on' : 'off');
        if (txt) setI18n(txt, on ? 'pripojené' : 'nepripojené', on ? 'connected' : 'not connected');
      });
      // Per-service last sync times (#276)
      var sst = s.service_sync_times || {};
      ['drive', 'gmail', 'cal'].forEach(function(key) {
        var el = document.getElementById('ip-' + key + '-sync');
        if (!el) return;
        var t = sst[key === 'cal' ? 'calendar' : key];
        el.textContent = t ? new Date(t).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
      });
      var ipFolder = document.getElementById('ip-folder');
      if (ipFolder) {
        ipFolder.textContent = '';
        var folderName = loc(gs, 'folder_name');
        if (gs.folder_id) {
          var folderLink = document.createElement('a');
          folderLink.href = 'https://drive.google.com/drive/folders/' + encodeURIComponent(gs.folder_id);
          folderLink.target = '_blank';
          folderLink.rel = 'noopener';
          folderLink.title = folderName || gs.folder_id;
          folderLink.textContent = folderName || (gs.folder_id.substring(0, 12) + '…');
          ipFolder.appendChild(folderLink);
        } else {
          ipFolder.textContent = folderName || '–';
        }
      }
      var folderBtn = document.getElementById('ip-folder-btn');
      if (folderBtn) folderBtn.hidden = !driveConnected();

      var serverLine = document.getElementById('admin-server-line');
      if (serverLine) {
        setI18n(serverLine,
          'Server beží ' + fmtUptime(s.uptime_s) + ', verzia ' + (s.version || '?') + ', pamäť ' + (s.memory_rss_mb || '?') + ' MB. Panely nižšie sa načítajú až po rozbalení.',
          'Server up ' + fmtUptime(s.uptime_s) + ', version ' + (s.version || '?') + ', memory ' + (s.memory_rss_mb || '?') + ' MB. The panels below load when opened.');
      }
    }

    // ── Documents: one status per document ───────────────────────────────

    var docFilter = 'all';           // all | ready | in_progress | attention (the tiles)
    var docsSignature = '';          // skip a re-render when a refresh brought nothing new

    var STAGE_RANK = { attention: 0, in_inbox: 1, waiting_text: 2, waiting_name: 3, waiting_filing: 4, ready: 5 };
    var STAGE_TEXT = {
      ready: ['Pripravené', 'Ready'],
      in_inbox: ['Čaká na spracovanie', 'Waiting to be processed'],
      waiting_text: ['Čaká na prečítanie', 'Waiting to be read'],
      waiting_name: ['Čaká na pomenovanie', 'Waiting to be named'],
      waiting_filing: ['Čaká na zaradenie', 'Waiting to be filed'],
      attention: ['Vyžaduje pozornosť', 'Needs attention']
    };
    var ATTENTION_TEXT = {
      review_needed: ['Čaká na vaše potvrdenie', 'Needs your review'],
      missing_in_drive: ['Súbor chýba na Drive', 'File missing in Drive'],
      outside_folder: ['Súbor je mimo priečinka pacienta', 'File is outside the patient folder'],
      missing_date: ['Nenašiel sa dátum dokumentu', 'No document date found']
    };
    var ATTENTION_HELP = {
      review_needed: ['Pri čítaní si systém nebol istý (napríklad rukopis alebo otočená strana). Porovnajte prečítaný text a údaje s originálom.', 'The system was not sure when reading it (for example handwriting or a rotated page). Compare the text and data read with the original.'],
      missing_in_drive: ['Súbor sa na Google Drive už nenašiel. Ak ste ho presunuli alebo zmazali, obnovte ho z koša Drive.', 'The file is no longer found on Google Drive. If you moved or deleted it, restore it from the Drive trash.'],
      outside_folder: ['Súbor existuje, ale nie je v priečinku tohto pacienta. Presuňte ho späť do priečinka pacienta.', 'The file exists but is not in this patient\'s folder. Move it back into the patient folder.'],
      missing_date: ['Text je prečítaný, ale nie je v ňom vytlačený dátum dokumentu, preto ho nevieme zaradiť na časovú os.', 'The text has been read, but no document date is printed in it, so it cannot be placed on the timeline.']
    };
    // #919: concrete help per review reason code (`review_reasons` on a row,
    // codes only); an unknown code falls back to ATTENTION_HELP.review_needed.
    var REVIEW_REASON_HELP = {
      name_not_standard: ['Z prečítaných údajov sa nedal zostaviť štandardný názov súboru. Skontrolujte dátum, typ a inštitúciu.', 'A standard file name could not be built from the data read. Check the date, type and institution.'],
      no_date: ['V texte sa nenašiel dátum vyšetrenia alebo správy. Doplňte ho, ak je na origináli vytlačený.', 'No exam or report date was found in the text. Add it if it is printed on the original.'],
      birth_date: ['Jediný nájdený dátum je dátum narodenia, nie dátum dokumentu.', 'The only date found is the date of birth, not the document date.'],
      future_date: ['Prečítaný dátum je v budúcnosti. Porovnajte ho s originálom.', 'The date read is in the future. Compare it with the original.'],
      implausible_date: ['Prečítaný dátum nie je možný. Porovnajte ho s originálom.', 'The date read is not plausible. Compare it with the original.'],
      date_not_printed: ['Navrhnutý dátum nie je v texte dokumentu vytlačený. Porovnajte ho s originálom.', 'The proposed date is not printed in the document text. Compare it with the original.'],
      date_too_old: ['Dátum je veľmi starý; mohol byť prečítaný z inej časti strany. Overte ho.', 'The date is very old; it may have been read from another part of the page. Check it.'],
      unknown_type: ['Typ dokumentu sa nepodarilo určiť. Zvoľte správny typ.', 'The document type could not be determined. Choose the right type.'],
      institution_unknown: ['Inštitúcia sa v texte nenašla.', 'The institution was not found in the text.'],
      new_vocabulary: ['Dokument uvádza novú inštitúciu alebo lekára. Potvrďte, či je zápis správny.', 'The document names a new institution or doctor. Confirm that the spelling is correct.'],
      near_vocabulary: ['Nová inštitúcia alebo lekár sa podobá na už známy záznam. Potvrďte, či ide o ten istý.', 'A new institution or doctor looks like a known entry. Confirm whether it is the same.'],
      split_needed: ['Súbor zrejme obsahuje viac dokumentov. Treba ho rozdeliť.', 'The file seems to hold several documents. It needs to be split.'],
      low_confidence: ['Model si pri zaradení nebol istý. Porovnajte údaje s originálom.', 'The model was not sure about the filing. Compare the data with the original.'],
      other_person: ['Dokument zrejme patrí inej osobe s rovnakým priezviskom. Overte, komu patrí.', 'The document seems to belong to another person with the same surname. Check whose it is.'],
      chart_page: ['Na strane je graf; jeho hodnoty sa ako údaje nečítajú. Overte text s originálom.', 'A page holds a chart; its values are never read as data. Check the text against the original.'],
      rotated_region: ['Časť strany je otočená a neprečítala sa. Overte text s originálom.', 'Part of a page is rotated and was not read. Check the text against the original.'],
      orientation_unsure: ['Nebolo isté, ako je strana otočená. Overte text s originálom.', 'It was not certain how the page is turned. Check the text against the original.'],
      archive_not_opened: ['Archív (napríklad ZIP) sa neotvára. Rozbaľte ho a vložte súbory po jednom.', 'An archive (for example a ZIP) is not opened. Unpack it and add the files one by one.'],
      extraction_failed: ['Text sa nepodarilo prečítať. Systém to skúsi znova.', 'The text could not be read. The system will try again.'],
      classification_failed: ['Zaradenie zlyhalo technicky. Systém to skúsi znova.', 'Filing failed for a technical reason. The system will try again.'],
      no_text: ['V súbore sa nenašiel žiadny text.', 'No text was found in the file.'],
      raw_genotype_excluded: ['Surové genetické dáta sa modelu neposielajú; súbor zaraďte ručne.', 'Raw genetic data is never sent to the model; file it by hand.'],
      target_folder_missing: ['Cieľový priečinok pre tento typ chýba.', 'The target folder for this type is missing.'],
      transcript_no_folder: ['Súbor je prepis návštevy, ale README nemá priečinok Transcript. Doplňte ho do README (časť 2); ďalší beh ho potom zaradí sám.', 'The file is a visit transcript, but the README has no Transcript folder. Add it to the README (section 2); the next run then files it.'],
      transcript_no_date: ['Prepis návštevy nemá jednoznačný dátum. Dajte dátum do názvu súboru (RRRRMMDD) alebo na jeho prvý riadok.', 'The visit transcript has no clear date. Put the date in the file name (YYYYMMDD) or on its first line.'],
      video_no_folder: ['Súbor je video cvičení, ale README nemá priečinok Video. Doplňte ho do README (časť 2); ďalší beh ho potom zaradí sám.', 'The file is an exercise video, but the README has no Video folder. Add it to the README (section 2); the next run then files it.'],
      video_no_date: ['Video nemá jednoznačný dátum nahrávania. Dajte dátum do názvu súboru (RRRRMMDD).', 'The video has no clear recording date. Put the date in the file name (YYYYMMDD).'],
      video_too_large: ['Video je príliš veľké na spracovanie. Nahrajte kratšie video alebo menšiu kvalitu.', 'The video is too large to process. Upload a shorter video or a lower quality.'],
      video_unreadable: ['Súbor sa nedá prečítať ako video MP4 / QuickTime.', 'The file cannot be read as an MP4 / QuickTime video.']
    };
    function attentionHelp(doc) {
      if (doc.attention_reason === 'review_needed' && Array.isArray(doc.review_reasons)) {
        var sk = [], en = [];
        doc.review_reasons.forEach(function (code) {
          var t = REVIEW_REASON_HELP[code];
          if (t && sk.indexOf(t[0]) === -1) { sk.push(t[0]); en.push(t[1]); }
        });
        if (sk.length) return [sk.join(' '), en.join(' ')];
      }
      return ATTENTION_HELP[doc.attention_reason] || null;
    }
    // #1645 U-045: the step names in plain words
    var STEP_TEXT = {
      extracted: ['Prečítaný', 'Read'],
      named: ['Pomenovaný', 'Named'],
      filed: ['V priečinku', 'In the folder']
    };
    // every sub-state of "in progress" shows the tile's own label on a row
    var IN_PROGRESS_TEXT = ['Spracúva sa', 'In progress'];
    // #1645 U-036: the per-document labels; equal to source_refs.DOCUMENT_LABELS (test)
    var CATEGORY_TEXT = {
      labs: ['Laboratórne výsledky', 'Lab results'], report: ['Lekárska správa', 'Medical report'],
      imaging: ['Zobrazovacie vyšetrenie', 'Imaging'], pathology: ['Patológia', 'Pathology'],
      genetics: ['Genetické vyšetrenie', 'Genetic test'], hereditary_genetics: ['Dedičná genetika', 'Hereditary genetics'],
      surgery: ['Operácia', 'Surgery'], surgical_report: ['Operačný protokol', 'Surgical report'],
      consultation: ['Konzultácia', 'Consultation'], prescription: ['Recept', 'Prescription'],
      referral: ['Odporúčanie', 'Referral'], discharge: ['Prepúšťacia správa', 'Discharge summary'],
      discharge_summary: ['Prepúšťacia správa', 'Discharge summary'], chemo_sheet: ['Chemoterapia', 'Chemotherapy'],
      reference: ['Referenčný materiál', 'Reference'], advocate: ['Poznámky', 'Notes'],
      vaccination: ['Očkovanie', 'Vaccination'], dental: ['Zubný záznam', 'Dental record'],
      preventive: ['Preventívna prehliadka', 'Preventive check-up'], transcript: ['Prepis návštevy', 'Visit transcript'],
      video: ['Video (cvičenia, rehabilitácia)', 'Video (exercises, rehabilitation)'],
      admin: ['Administratívny doklad', 'Administrative document'], other: ['Iné', 'Other']
    };

    /** Demo rows carry an English twin of a few text fields (`*_en`); real rows never do. */
    function loc(obj, key) {
      if (!obj) return '';
      if (dashLang === 'en' && obj[key + '_en']) return obj[key + '_en'];
      return obj[key] == null ? '' : obj[key];
    }

    // #1591: an invented label of the demo (an artifact's title, a link's
    // label, a Gmail label …) has its English twin in the demo payload
    // (dashboard.text_en). Outside the demo a stored text is shown as it is.
    function demoEn(text) {
      var s = String(text == null ? '' : text);
      var map = DEMO && demoData && demoData.dashboard && demoData.dashboard.text_en;
      return map && Object.prototype.hasOwnProperty.call(map, s) ? String(map[s]) : s;
    }

    function parseTs(value) {
      if (!value) return null;
      var s = String(value);
      // SQLite timestamps are UTC without a zone marker
      if (s.length > 10 && s.indexOf('T') === -1) s = s.replace(' ', 'T');
      if (s.length > 10 && !/[zZ]|[+-]\d\d:?\d\d$/.test(s)) s += 'Z';
      var d = new Date(s.length === 10 ? s + 'T00:00:00' : s);
      return isNaN(d.getTime()) ? null : d;
    }

    /** A day in the page's language, or in the given one: "14 Apr 2027" / "14. 4. 2027". */
    function fmtDate(value, lang) {
      // #919: a document dated by month only comes as "YYYY-MM": show "03/2027", never a day
      var month = /^(\d{4})-(\d{2})$/.exec(value == null ? '' : String(value));
      if (month) return month[2] + '/' + month[1];
      var d = parseTs(value);
      if (!d) return '–';
      return (lang || dashLang) === 'sk'
        ? d.toLocaleDateString('sk-SK', { day: 'numeric', month: 'numeric', year: 'numeric' })
        : d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' });
    }

    /** The same with the local time, never seconds nor a zone: "14 Apr 2027, 10:12". */
    function fmtDateTime(value, lang) {
      var d = parseTs(value);
      if (!d) return '–';
      var sk = (lang || dashLang) === 'sk';
      return fmtDate(value, lang) + ', ' +
        d.toLocaleTimeString(sk ? 'sk-SK' : 'en-GB', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    }

    /** [sk, en] of a day / of a time, for setI18n: both languages at once. */
    function dayBoth(value) { return [fmtDate(value, 'sk'), fmtDate(value, 'en')]; }
    function timeBoth(value) { return [fmtDateTime(value, 'sk'), fmtDateTime(value, 'en')]; }

    function stateMark(kind) {
      var m = document.createElement('span');
      m.className = 'state-mark ' + kind;
      m.setAttribute('aria-hidden', 'true');
      return m;
    }

    function stageKind(d) {
      return d.stage === 'ready' ? 'ready' : d.stage === 'attention' ? 'attention' : 'progress';
    }

    function stageLabel(d) {
      if (d.stage === 'attention' && ATTENTION_TEXT[d.attention_reason]) return ATTENTION_TEXT[d.attention_reason];
      if (d.stage === 'ready' || d.stage === 'attention') return STAGE_TEXT[d.stage];
      return IN_PROGRESS_TEXT;
    }

    /** The exact sub-state of a document in progress (the chip's tooltip). */
    function stageDetail(d) {
      return STAGE_TEXT[d.stage] || STAGE_TEXT.waiting_text;
    }

    function matchesFilter(d) {
      if (docFilter === 'all') return true;
      if (docFilter === 'ready') return d.stage === 'ready';
      if (docFilter === 'attention') return d.stage === 'attention';
      return d.stage !== 'ready' && d.stage !== 'attention';
    }

    // A new patient starts on the full list: no tile filter, no search, no quick
    // look, and none of the previous patient's previews.
    function resetDocView() {
      closeQuickLook();
      resetThumbs();
      docsSignature = '';
      var search = document.getElementById('doc-search');
      if (search) search.value = '';
      setDocFilter('all');
    }

    function setDocFilter(filter) {
      docFilter = filter;
      syncFilterTiles();
      renderTable();
      writeViewHash();
    }

    function syncFilterTiles() {
      document.querySelectorAll('#summary-cards .card').forEach(function(card) {
        var on = card.dataset.filter === docFilter;
        card.classList.toggle('is-active', on);
        card.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
    }

    var FILTER_TEXT = {
      all: ['Všetky dokumenty', 'All documents'],
      ready: ['Pripravené na použitie', 'Ready to use'],
      in_progress: ['Spracúvajú sa', 'In progress'],
      attention: ['Vyžadujú pozornosť', 'Need attention']
    };

    /** After a click on a tile: say what the list shows and keep the list in view (U-003). */
    function showDocList() {
      showPage('docs');
      var n = docsData.filter(matchesFilter).length;
      var t = FILTER_TEXT[docFilter] || FILTER_TEXT.all;
      var status = document.getElementById('docs-status');
      if (status) setI18n(status, 'Zobrazené: ' + t[0] + ' (' + n + ')', 'Showing: ' + t[1] + ' (' + n + ')');
      var bar = document.getElementById('docs-toolbar');
      if (!bar || !bar.getBoundingClientRect) return;
      var top = bar.getBoundingClientRect().top;
      if (top < 0 || top > window.innerHeight * 0.6) bar.scrollIntoView({ block: 'start' });
    }

    // ── The list's state in the URL: #filter=…&view=…&sort=…&q=… (U-072) ──
    // The fragment never reaches a server. Only what differs from the default is
    // written; a mail links to #filter=attention. `-date` sorts newest first.
    var DOC_SORT_COLS = ['filename', 'category', 'institution', 'date', 'uploaded_at', 'stage_rank'];
    var VIEW_HASH_Q_MAX = 100;

    function parseViewHash(hash) {
      var out = {};
      String(hash || '').replace(/^#/, '').split('&').forEach(function (part) {
        var i = part.indexOf('=');
        if (i < 1) return;
        var value;
        try { value = decodeURIComponent(part.slice(i + 1).replace(/\+/g, ' ')); } catch (e) { return; }
        var key = part.slice(0, i);
        if (key === 'filter' && Object.prototype.hasOwnProperty.call(FILTER_TEXT, value)) out.filter = value;
        else if (key === 'view' && (value === 'list' || value === 'grid')) out.view = value;
        else if (key === 'sort' && DOC_SORT_COLS.indexOf(value.replace(/^-/, '')) !== -1) out.sort = value;
        else if (key === 'q') out.q = value.slice(0, VIEW_HASH_Q_MAX);
      });
      return Object.keys(out).length ? out : null;
    }

    function viewHash() {
      if (pageShown !== 'docs') return '#' + pageShown;
      var parts = [];
      var search = document.getElementById('doc-search');
      var q = search ? String(search.value || '').trim().slice(0, VIEW_HASH_Q_MAX) : '';
      if (docFilter !== 'all') parts.push('filter=' + docFilter);
      if (docView !== 'grid') parts.push('view=' + docView);
      if (sortCol !== 'uploaded_at' || sortAsc) parts.push('sort=' + (sortAsc ? '' : '-') + sortCol);
      if (q) parts.push('q=' + encodeURIComponent(q));
      return parts.length ? '#' + parts.join('&') : '';
    }

    function writeViewHash() {
      if (ADMIN_PAGE) return;
      try { history.replaceState(null, '', location.pathname + location.search + viewHash()); } catch (e) { /* sandboxed */ }
    }

    /** A reload keeps the browser's own scroll position. */
    function pageReloaded() {
      try { return performance.getEntriesByType('navigation')[0].type === 'reload'; } catch (e) { return false; }
    }

    /** Apply a list state from the URL; false when the hash holds none. */
    function applyViewHash(hash) {
      var v = parseViewHash(hash);
      if (!v) return false;
      if (v.filter) docFilter = v.filter;
      if (v.view) docView = v.view;
      if (v.sort) { sortCol = v.sort.replace(/^-/, ''); sortAsc = v.sort.charAt(0) !== '-'; }
      var search = document.getElementById('doc-search');
      if (search && v.q !== undefined) search.value = v.q;
      syncFilterTiles();
      updateDocViewControls();
      syncSortHeaders();
      renderTable();
      return true;
    }

    function searchDocs() {
      renderTable();
      writeViewHash();
    }

    function renderDocs(data) {
      var summary = data.summary || {};
      var rows = data.documents || [];
      var total = summary.total != null ? summary.total : rows.length;
      var ready = summary.ready != null ? summary.ready : rows.filter(function(d) { return d.stage === 'ready'; }).length;
      var attention = summary.attention != null ? summary.attention : rows.filter(function(d) { return d.stage === 'attention'; }).length;
      var progress = summary.in_progress != null ? summary.in_progress : Math.max(0, total - ready - attention);
      document.getElementById('card-total').textContent = total;
      document.getElementById('card-ready').textContent = ready;
      document.getElementById('card-progress').textContent = progress;
      document.getElementById('card-attention').textContent = attention;
      var attentionTile = document.querySelector('#summary-cards .card[data-filter="attention"]');
      if (attentionTile) attentionTile.classList.toggle('has-items', attention > 0);
      var progressNote = document.getElementById('progress-note');
      if (progressNote) progressNote.hidden = !(progress > 0);
      // the documents that wait for the person (not for someone reading a shared record)
      var reviewRow = document.getElementById('review-row');
      if (reviewRow) {
        reviewRow.hidden = !(attention > 0) || isSharedMode;
        setI18n(document.getElementById('review-row-text'),
          'Dokumenty, ktoré vyžadujú pozornosť: ' + attention, 'Documents that need attention: ' + attention);
      }

      // An unchanged list draws nothing again: no flicker, no preview asked twice.
      var signature = JSON.stringify(rows);
      if (signature === docsSignature && docsDrawn()) return;
      docsSignature = signature;
      docsData = rows.map(function(d) {
        d.stage_rank = STAGE_RANK[d.stage] !== undefined ? STAGE_RANK[d.stage] : STAGE_RANK.waiting_text;
        return d;
      });
      renderTable();
    }

    /** Whether the visible view (list or grid) already shows documents. */
    function docsDrawn() {
      return !!document.querySelector(docView === 'grid' ? '#doc-grid .doc-card' : '#doc-tbody .doc-row');
    }

    function tableMessage(sk, en) {
      var tbody = document.getElementById('doc-tbody');
      clearEl(tbody);
      var tr = document.createElement('tr');
      var td = document.createElement('td');
      td.setAttribute('colspan', '7');
      td.className = 'table-empty';
      setI18n(td, sk, en);
      tr.appendChild(td);
      tbody.appendChild(tr);
      var grid = document.getElementById('doc-grid');
      if (grid) {
        clearEl(grid);
        var li = document.createElement('li');
        li.className = 'grid-empty';
        grid.appendChild(setI18n(li, sk, en));
      }
    }

    /** The documents the tiles and the search let through, in the current sort order
        (one list for the table, the grid and the quick look's previous / next). */
    function docListView() {
      var searchEl = document.getElementById('doc-search');
      var query = (searchEl ? searchEl.value : '').toLowerCase().trim();
      var filtered = docsData.filter(matchesFilter);
      if (query) {
        filtered = filtered.filter(function(d) {
          var cat = CATEGORY_TEXT[d.category] || [d.category || '', d.category || ''];
          return [loc(d, 'filename'), d.category, cat[0], cat[1], loc(d, 'institution'), d.date, fmtDate(d.date)]
            .join(' ').toLowerCase().indexOf(query) !== -1;
        });
      }
      // Missing values always sort last, whatever the direction.
      var sorted = filtered.slice().sort(function(a, b) {
        var va = sortCol === 'filename' ? loc(a, 'filename') : sortCol === 'institution' ? loc(a, 'institution') : a[sortCol];
        var vb = sortCol === 'filename' ? loc(b, 'filename') : sortCol === 'institution' ? loc(b, 'institution') : b[sortCol];
        var ea = va == null || va === '';
        var eb = vb == null || vb === '';
        if (ea || eb) return ea && eb ? 0 : ea ? 1 : -1;
        if (typeof va === 'string') va = va.toLowerCase();
        if (typeof vb === 'string') vb = vb.toLowerCase();
        if (va < vb) return sortAsc ? -1 : 1;
        if (va > vb) return sortAsc ? 1 : -1;
        return 0;
      });
      return { query: query, filtered: filtered, sorted: sorted };
    }

    function renderTable() {
      var tbody = document.getElementById('doc-tbody');
      var countEl = document.getElementById('docs-count');
      var view = docListView();
      var query = view.query;
      var filtered = view.filtered;
      // the previous tiles are gone: watch only the ones drawn now
      resetThumbObserver();
      if (quickLook.id !== null) renderQuickLookNav();
      if (countEl) {
        // U-071: only while a filter or a search hides something
        if (docsData.length === 0 || (docFilter === 'all' && !query)) {
          countEl.removeAttribute('data-sk'); countEl.removeAttribute('data-en'); countEl.textContent = '';
        } else setI18n(countEl, filtered.length + ' z ' + docsData.length, filtered.length + ' of ' + docsData.length);
      }

      if (docsData.length === 0) {
        tableMessage('Zatiaľ tu nie sú žiadne dokumenty. Pridajte ich tlačidlom „Pridať dokumenty“ alebo ich nahrajte do priečinka pacienta na Google Drive a Zdravomat ich spracuje.',
          'No documents yet. Add them with “Add documents” or put files into the patient folder on Google Drive and Oncofiles will process them.');
        return;
      }
      if (filtered.length === 0) {
        tableMessage(query ? 'Hľadaniu nezodpovedá žiadny dokument.' : 'V tomto stave nie je žiadny dokument.',
          query ? 'No document matches the search.' : 'No document is in this state.');
        return;
      }

      if (docView === 'grid') { renderGrid(view.sorted); return; }

      clearEl(tbody);
      view.sorted.forEach(function(d) {
        tbody.appendChild(buildDocRow(d));
      });
    }

    /** What a filed document is: its category; null while only a file name is known. */
    function docWhat(d) {
      return d.category && !d.inbox && d.is_standard_name !== false ? CATEGORY_TEXT[d.category] || null : null;
    }

    /** Its institution and date; the date never breaks in the middle. */
    function docWhere(d) {
      return [loc(d, 'institution'), d.date ? fmtDate(d.date).replace(/ /g, '\u00a0') : '']
        .filter(function (x) { return x && x !== '–'; }).join(', ');
    }

    function buildDocRow(d) {
      var tr = document.createElement('tr');
      tr.className = 'doc-row';

      // #948: the preview; a mouse shortcut to what the file name opens
      var tdThumb = document.createElement('td');
      tdThumb.className = 'col-thumb';
      var thumbBtn = document.createElement('button');
      thumbBtn.type = 'button';
      thumbBtn.className = 'thumb-btn';
      thumbBtn.setAttribute('data-doc-id', String(d.id));
      thumbBtn.setAttribute('aria-haspopup', 'dialog');
      thumbBtn.tabIndex = -1;  // the name next to it is the one stop for the keyboard
      thumbBtn.appendChild(buildThumb(d));
      var thumbLabel = document.createElement('span');
      thumbLabel.className = 'sr-only';
      thumbBtn.appendChild(setI18n(thumbLabel, 'Zväčšený náhľad', 'Large preview'));
      thumbBtn.addEventListener('click', function(e) { e.stopPropagation(); openQuickLook(d.id, thumbBtn); });
      tdThumb.appendChild(thumbBtn);
      tr.appendChild(tdThumb);

      var name = loc(d, 'filename');
      var tdFn = document.createElement('td');
      tdFn.className = 'filename';
      var openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'row-open';
      openBtn.setAttribute('data-doc-id', String(d.id));
      openBtn.setAttribute('aria-haspopup', 'dialog');
      openBtn.appendChild(filenameText(name, 'filename-text'));
      // on a phone a standard name does not fit: say what the document is and
      // its date, like the grid card (the CSS shows one of the two)
      var cat = docWhat(d);
      if (cat) {
        openBtn.classList.add('has-what');
        var what = setI18n(document.createElement('span'), cat[0], cat[1]);
        what.className = 'row-what';
        openBtn.appendChild(what);
        var where = document.createElement('span');
        where.className = 'row-where';
        where.textContent = d.date ? fmtDate(d.date).replace(/ /g, '\u00a0') : '';
        openBtn.appendChild(where);
      }
      tdFn.appendChild(openBtn);
      tr.appendChild(tdFn);

      var tdCat = document.createElement('td');
      tdCat.className = 'col-cat';
      if (d.category) tdCat.appendChild(categoryBadge(d.category));
      else tdCat.appendChild(noCategoryMark());  // an inbox file is not classified yet
      tr.appendChild(tdCat);

      var tdInst = document.createElement('td');
      tdInst.className = 'col-inst cell-inst';
      tdInst.textContent = loc(d, 'institution') || '–';
      tr.appendChild(tdInst);

      var tdDate = document.createElement('td');
      tdDate.className = 'col-date cell-date';
      tdDate.textContent = fmtDate(d.date);
      tr.appendChild(tdDate);

      var tdUp = document.createElement('td');
      tdUp.className = 'cell-date';
      tdUp.textContent = fmtDate(d.uploaded_at);
      if (d.uploaded_at) tdUp.title = fmtDateTime(d.uploaded_at);
      tr.appendChild(tdUp);

      var tdStage = document.createElement('td');
      tdStage.className = 'cell-stage';
      var stageBox = document.createElement('div');
      stageBox.className = 'stage-box';
      stageBox.appendChild(stageChip(d));
      // #1645 U-045: step bars only where a step is still open
      if (d.stage !== 'ready') stageBox.appendChild(buildStepTrack(d));
      tdStage.appendChild(stageBox);
      tr.appendChild(tdStage);

      // #1645 U-068: one component for one thing: a row opens the quick look
      // (the page beside its detail), like its preview and the grid card
      // (a click on the name bubbles here; the keyboard uses the name button)
      tr.addEventListener('click', function() { openQuickLook(d.id, openBtn); });
      return tr;
    }

    /** A file name that may break after _ and - (standard names have no spaces). */
    function filenameText(name, cls) {
      var span = document.createElement('span');
      span.className = cls;
      String(name).split(/(?<=[_-])/).forEach(function(part, i) {
        if (i) span.appendChild(document.createElement('wbr'));
        span.appendChild(document.createTextNode(part));
      });
      return span;
    }

    function categoryBadge(category) {
      var badge = document.createElement('span');
      badge.className = 'category-badge';
      var cat = CATEGORY_TEXT[category] || [category || '', category || ''];
      return setI18n(badge, cat[0], cat[1]);
    }

    /** In place of a category badge: an inbox file is not classified yet. */
    function noCategoryMark() {
      var dash = document.createElement('span');
      dash.className = 'category-none';
      dash.textContent = '–';
      return dash;
    }

    /** An inbox row (`inbox:<drive id>`) has no document behind it, so no preview to ask for. */
    function hasPreview(d) { return !!d && !d.inbox && /^\d+$/.test(String(d.id)); }

    /** The tile or card of one document; ids are compared as text, never put into a selector. */
    function findById(selector, attr, id) {
      var want = String(id);
      var found = null;
      document.querySelectorAll(selector).forEach(function (el) {
        if (!found && el.getAttribute(attr) === want) found = el;
      });
      return found;
    }

    /** The status as a shape plus a label (never colour alone); `short` for the grid cards. */
    function stageChip(d, short) {
      var kind = stageKind(d);
      var chip = document.createElement('span');
      chip.className = 'stage-chip ' + kind;
      chip.appendChild(stateMark(kind));
      var label = stageLabel(d);
      chip.appendChild(setI18n(document.createElement('span'), label[0], label[1]));
      if (kind === 'progress') chip.title = stageDetail(d)[dashLang === 'sk' ? 0 : 1];
      return chip;
    }

    /** Three small marks, one per step: filled = done, hollow = waiting. */
    function buildStepTrack(d) {
      var steps = d.steps || {};
      var track = document.createElement('span');
      track.className = 'step-track';
      var done = 0;
      ['extracted', 'named', 'filed'].forEach(function(key, i) {
        var mark = document.createElement('span');
        mark.className = 'step-mark' + (steps[key] ? ' done' : '');
        mark.title = (i + 1) + '. ' + STEP_TEXT[key][dashLang === 'sk' ? 0 : 1];
        if (steps[key]) done += 1;
        track.appendChild(mark);
      });
      track.setAttribute('role', 'img');
      track.setAttribute('aria-label', (dashLang === 'sk' ? 'Hotové kroky: ' : 'Steps done: ') + done + ' / 3');
      return track;
    }

    /** The five-step explanation at the top of the detail. */
    function buildStepList(doc, data) {
      var steps = doc.steps || {};
      var pages = (data.pages || []).length;
      var box = document.createElement('div');
      box.className = 'detail-steps';
      box.appendChild(setI18n(document.createElement('h4'), 'Stav spracovania', 'Processing status'));
      var list = document.createElement('ol');
      list.className = 'step-list';

      function add(done, title, text, extraClass) {
        var li = document.createElement('li');
        li.className = (done ? 'done' : 'todo') + (extraClass ? ' ' + extraClass : '');
        var mark = document.createElement('span');
        mark.className = 'step-mark' + (done ? ' done' : '');
        mark.setAttribute('aria-hidden', 'true');
        li.appendChild(mark);
        var body = document.createElement('span');
        body.appendChild(setI18n(document.createElement('strong'), title[0], title[1]));
        body.appendChild(document.createTextNode(text[0] ? ': ' : ''));
        body.appendChild(setI18n(document.createElement('span'), text[0], text[1]));
        li.appendChild(body);
        list.appendChild(li);
      }

      var up = doc.uploaded_at ? dayBoth(doc.uploaded_at) : null;
      add(true, ['Nahratý', 'Uploaded'],
        up ? ['Zdravomat o dokumente vie od ' + up[0] + '.', 'Oncofiles has known the document since ' + up[1] + '.']
           : ['Zdravomat o dokumente vie.', 'Oncofiles knows the document.']);
      add(!!steps.extracted, STEP_TEXT.extracted,
        steps.extracted
          ? (pages ? ['text je prečítaný (strán: ' + pages + ').', 'the text has been read (pages: ' + pages + ').'] : ['pri tomto type súboru sa text nečíta.', 'no text is read for this file type.'])
          : ['čaká, kým text prečíta model na našom serveri.', 'waiting for the model on our server to read the text.']);
      add(!!steps.named, STEP_TEXT.named,
        steps.named ? ['názov súboru zodpovedá štandardu.', 'the file name follows the standard.']
                    : ['súbor ešte nemá štandardný názov.', 'the file does not have the standard name yet.']);
      add(!!steps.filed, STEP_TEXT.filed,
        steps.filed ? ['je v priečinku pacienta na Google Drive.', 'it sits in the patient folder on Google Drive.']
                    : ['ešte nie je zaradený v priečinku na Google Drive.', 'it is not filed in the Google Drive folder yet.']);
      if (doc.stage === 'attention') {
        var help = attentionHelp(doc);
        add(false, ATTENTION_TEXT[doc.attention_reason] || STAGE_TEXT.attention,
          help ? help : ['', ''], 'final attention');
      } else {
        add(doc.stage === 'ready', STAGE_TEXT.ready,
          doc.stage === 'ready' ? ['dokument je spracovaný a váš AI asistent v ňom vie hľadať.', 'the document is processed and your AI assistant can search it.']
                                : ['bude po dokončení krokov vyššie.', 'once the steps above are done.'], 'final');
      }
      box.appendChild(list);
      return box;
    }

    // #919: the caregiver confirms a filed document in review "as is". Only for
    // soft reason codes (same list as curated/confirm_review.CONFIRMABLE_CODES);
    // anything else must be fixed in Drive. Hidden in an admin's read-only view.
    var CONFIRMABLE_REVIEW_CODES = ['no_date', 'low_confidence', 'rotated_region', 'orientation_unsure', 'chart_page'];
    var CONFIRM_REVIEW_ERRORS = {
      busy: ['Práve prebieha spracovanie priečinka. Skúste to o niekoľko minút znova.', 'The folder is being processed right now. Try again in a few minutes.'],
      hard_check: ['Tento dôvod kontroly sa nedá len potvrdiť; dokument treba opraviť v Google Drive.', 'This review reason cannot just be confirmed; the document needs to be fixed in Google Drive.'],
      override_blocked: ['Skoršie potvrdenie zablokovala kontrola; dokument treba opraviť v Google Drive.', 'An earlier confirmation was blocked by a check; the document needs to be fixed in Google Drive.'],
      override_present: ['Prepis už obsahuje rozhodnutie o kontrole; skontrolujte ho v Google Drive.', 'The transcript already holds a review decision; check it in Google Drive.'],
      no_sidecar: ['Tento dokument nemá prepis, do ktorého by sa potvrdenie zapísalo.', 'This document has no transcript to record the confirmation in.'],
      no_front_matter: ['Prepis dokumentu nemá očakávanú hlavičku; potvrdenie sa nezapísalo.', 'The document transcript lacks the expected header; nothing was recorded.'],
      sidecar_unreadable: ['Prepis dokumentu sa nedá prečítať; potvrdenie sa nezapísalo.', 'The document transcript cannot be read; nothing was recorded.'],
      not_in_review: ['Dokument už nečaká na potvrdenie.', 'The document no longer waits for a review.'],
      not_curated: ['Tento dokument sa takto potvrdiť nedá.', 'This document cannot be confirmed this way.'],
      drive_not_connected: ['Google Drive nie je pripojený.', 'Google Drive is not connected.'],
      drive_failed: ['Zápis do Google Drive sa nepodaril; nič sa nezmenilo. Skúste to znova neskôr.', 'Writing to Google Drive failed; nothing changed. Try again later.'],
      read_only: ['Túto zmenu môže urobiť len opatrovateľ pacienta.', 'Only the patient\'s caregiver can make this change.'],
      not_found: ['Súbor už v priečinku pre nové súbory nie je; obnovte stránku.', 'The file is no longer in the inbox folder; reload the page.']
    };
    var confirmReviewArmed = null;

    function canConfirmReview(doc) {
      if (!doc || doc.inbox || !doc.curated || isAdminMode) return false;
      if (doc.attention_reason !== 'review_needed') return false;
      var codes = Array.isArray(doc.review_reasons) ? doc.review_reasons : [];
      return codes.every(function (c) { return CONFIRMABLE_REVIEW_CODES.indexOf(c) !== -1; });
    }

    /** The "Confirm as is" box in the detail of a reviewed curated document, or null. */
    function buildConfirmReview(doc) {
      if (!canConfirmReview(doc)) return null;
      var box = document.createElement('div');
      box.className = 'detail-confirm-review';
      box.appendChild(setI18n(document.createElement('p'),
        'Porovnali ste dokument s originálom a údaje sedia? Potvrďte ho tak, ako je; potvrdenie sa zapíše do prepisu (.md) v Google Drive, originál sa nemení.',
        'Have you compared the document with the original and the data is right? Confirm it as is; the confirmation is recorded in its transcript (.md) on Google Drive, the original is not changed.'));
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-primary';
      btn.id = 'confirm-review-btn';
      btn.setAttribute('data-action', 'confirmReviewAsIs|' + String(Number(doc.id)) + '|@this');
      btn.setAttribute('data-armable', '');
      setI18n(btn, 'Potvrdiť tak, ako je', 'Confirm as is');
      box.appendChild(btn);
      var status = document.createElement('p');
      status.className = 'confirm-review-status';
      status.id = 'confirm-review-status';
      status.setAttribute('role', 'status');
      box.appendChild(status);
      return box;
    }

    function confirmReviewStatus(sk, en) {
      var el = document.getElementById('confirm-review-status');
      if (el) setI18n(el, sk, en);
    }

    async function confirmReviewAsIs(docId, btn) {
      var id = Number(docId);
      if (!id || !currentPatientId || isAdminMode) return;
      var key = currentPatientId + ':' + id;
      if (confirmReviewArmed !== key) {
        confirmReviewArmed = key;
        armButton(btn);
        setTimeout(function () {
          if (confirmReviewArmed !== key) return;
          confirmReviewArmed = null;
          disarmButton(btn, 'Potvrdiť tak, ako je', 'Confirm as is');
        }, 6000);
        return;
      }
      confirmReviewArmed = null;
      if (btn) {
        btn.classList.remove('armed');
        btn.disabled = true;
        setI18n(btn, 'Potvrdzujem…', 'Confirming…');
      }
      try {
        var resp = await fetch('/api/curated/confirm-review', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patient_id: currentPatientId, document_id: id })
        });
        if (resp.status === 401) { logout(); return; }
        var data = {};
        try { data = await resp.json(); } catch (e) { data = {}; }
        if (resp.ok) {
          confirmReviewStatus('Potvrdené. Dokument je pripravený.', 'Confirmed. The document is ready.');
          await refresh();
          return;
        }
        var msg = CONFIRM_REVIEW_ERRORS[data && data.error] ||
          ['Potvrdenie sa nepodarilo. Skúste to znova neskôr.', 'The confirmation failed. Try again later.'];
        confirmReviewStatus(msg[0], msg[1]);
      } catch (e) {
        confirmReviewStatus('Potvrdenie sa nepodarilo. Skúste to znova neskôr.', 'The confirmation failed. Try again later.');
      }
      if (btn) { btn.disabled = false; setI18n(btn, 'Potvrdiť tak, ako je', 'Confirm as is'); }
    }

    // A file held in the INBOX only for vision soft reasons (a blank back side,
    // a turned stamp, a chart): the caregiver confirms it as is; the next run files
    // it with every other check. The server decides `can_confirm`
    // (curated/confirm_review.INBOX_CONFIRMABLE_CODES). Hidden in a read-only view.
    var INBOX_REASON_TEXT = {
      orientation_unsure: ['Systém si nebol istý otočením niektorej strany (často prázdna zadná strana skenu).', 'The system was not sure how a page was turned (often an empty back side of a scan).'],
      rotated_region: ['Na strane je otočený úsek, ktorý sa nečítal (často pečiatka alebo podpis).', 'A turned part of a page was not read (often a stamp or a signature).'],
      chart_page: ['Strana obsahuje graf; hodnoty z grafu sa nikdy nečítajú.', 'A page holds a chart; values are never read off a chart.']
    };
    var confirmInboxArmed = null;

    function buildConfirmInbox(doc) {
      if (!doc || !doc.inbox || !doc.can_confirm || isAdminMode) return null;
      var box = document.createElement('div');
      box.className = 'detail-confirm-review';
      (Array.isArray(doc.review_reasons) ? doc.review_reasons : []).forEach(function (c) {
        var t = INBOX_REASON_TEXT[c];
        if (t) box.appendChild(setI18n(document.createElement('p'), t[0], t[1]));
      });
      box.appendChild(setI18n(document.createElement('p'),
        'Pozreli ste originál a nič dôležité nechýba? Potvrďte ho tak, ako je; potvrdenie sa zapíše do prepisu (.md) v Google Drive a súbor sa o pár minút zaradí. Ostatné kontroly (dátum, typ, osoba) platia ďalej.',
        'Have you looked at the original and nothing important is missing? Confirm it as is; the confirmation is recorded in its transcript (.md) on Google Drive and the file is filed within minutes. The other checks (date, type, person) still apply.'));
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-primary';
      btn.id = 'confirm-inbox-btn';
      btn.setAttribute('data-action', 'confirmInboxAsIs|' + String(doc.id).replace(/^inbox:/, '') + '|@this');
      btn.setAttribute('data-armable', '');
      setI18n(btn, 'Potvrdiť tak, ako je', 'Confirm as is');
      box.appendChild(btn);
      var status = document.createElement('p');
      status.className = 'confirm-review-status';
      status.id = 'confirm-inbox-status';
      status.setAttribute('role', 'status');
      box.appendChild(status);
      return box;
    }

    function confirmInboxStatus(sk, en) {
      var el = document.getElementById('confirm-inbox-status');
      if (el) setI18n(el, sk, en);
    }

    async function confirmInboxAsIs(fileId, btn) {
      var id = String(fileId || '');
      if (!/^[A-Za-z0-9_-]{10,200}$/.test(id) || !currentPatientId || isAdminMode) return;
      var key = currentPatientId + ':' + id;
      if (confirmInboxArmed !== key) {
        confirmInboxArmed = key;
        armButton(btn);
        setTimeout(function () {
          if (confirmInboxArmed !== key) return;
          confirmInboxArmed = null;
          disarmButton(btn, 'Potvrdiť tak, ako je', 'Confirm as is');
        }, 6000);
        return;
      }
      confirmInboxArmed = null;
      if (btn) {
        btn.classList.remove('armed');
        btn.disabled = true;
        setI18n(btn, 'Potvrdzujem…', 'Confirming…');
      }
      try {
        var resp = await fetch('/api/curated/confirm-inbox-review', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ patient_id: currentPatientId, file_id: id })
        });
        if (resp.status === 401) { logout(); return; }
        var data = {};
        try { data = await resp.json(); } catch (e) { data = {}; }
        if (resp.ok) {
          confirmInboxStatus('Potvrdené. Súbor sa o pár minút zaradí.', 'Confirmed. The file is filed within minutes.');
          await refresh();
          return;
        }
        var msg = CONFIRM_REVIEW_ERRORS[data && data.error] ||
          ['Potvrdenie sa nepodarilo. Skúste to znova neskôr.', 'The confirmation failed. Try again later.'];
        confirmInboxStatus(msg[0], msg[1]);
      } catch (e) {
        confirmInboxStatus('Potvrdenie sa nepodarilo. Skúste to znova neskôr.', 'The confirmation failed. Try again later.');
      }
      if (btn) { btn.disabled = false; setI18n(btn, 'Potvrdiť tak, ako je', 'Confirm as is'); }
    }

    /** A file still in the patient's inbox on Drive: a short explanation, no detail fetch. */
    function renderInboxDetail(doc, host) {
      clearEl(host);
      var panel = document.createElement('div');
      panel.className = 'doc-detail-panel inbox-detail';
      var label = stageLabel(doc);
      panel.appendChild(setI18n(document.createElement('h4'), label[0], label[1]));
      var p = document.createElement('p');
      var isArchive = Array.isArray(doc.review_reasons) && doc.review_reasons.indexOf('archive_not_opened') !== -1;
      if (isArchive) {
        // #1701: nobody has to confirm anything, the archive has to be unpacked
        setI18n(p, REVIEW_REASON_HELP.archive_not_opened[0], REVIEW_REASON_HELP.archive_not_opened[1]);
      } else if (doc.stage === 'attention') {
        setI18n(p, 'Súbor je v priečinku pre nové súbory na Google Drive. Pri čítaní si systém nebol istý (napríklad rukopis alebo otočená strana), preto súbor čaká na vaše potvrdenie a zatiaľ sa nezaradí. Kým ho nepotvrdíte, zostáva v tomto priečinku nezmenený.',
          'The file is in the inbox folder on Google Drive. The system was not sure when reading it (for example handwriting or a rotated page), so it waits for a review and is not filed yet. Until someone reviews it, it stays unchanged in that folder.');
      } else {
        setI18n(p, 'Súbor je v priečinku pre nové súbory na Google Drive. Model na našom serveri ho o niekoľko minút prečíta, pomenuje a zaradí; potom sa tu zobrazí ako bežný dokument s textom a údajmi.',
          'The file is in the inbox folder on Google Drive. Within a few minutes the model on our server reads, names and files it; it then shows here as an ordinary document with its text and data.');
      }
      panel.appendChild(p);
      var confirmBox = buildConfirmInbox(doc);
      if (confirmBox) panel.appendChild(confirmBox);
      var meta = [];
      if (doc.size) meta.push(fmtSize(doc.size));
      if (doc.uploaded_at) meta.push(fmtDateTime(doc.uploaded_at));
      if (meta.length) {
        var small = document.createElement('p');
        small.className = 'inbox-detail-meta';
        small.textContent = meta.join(', ');
        panel.appendChild(small);
      }
      host.appendChild(panel);
    }

    /** The document detail inside the quick look, which has its own close button
        and shows the page itself; the Drive link goes to `linkHost` under the
        large preview. */
    function renderDocDetail(doc, data, host, linkHost) {
      clearEl(host);

      var panel = document.createElement('div');
      panel.className = 'doc-detail-panel';

      function driveLink() {
        if (!data.gdrive_url || !/^https:\/\//.test(data.gdrive_url)) return null;
        var gdriveLink = document.createElement('a');
        gdriveLink.href = data.gdrive_url;
        gdriveLink.target = '_blank';
        gdriveLink.rel = 'noopener';
        gdriveLink.className = 'btn';
        var gdriveLinkSpan = document.createElement('span');
        gdriveLinkSpan.setAttribute('data-sk', 'Otvoriť v Google Drive');
        gdriveLinkSpan.setAttribute('data-en', 'Open in Google Drive');
        gdriveLinkSpan.textContent = 'Open in Google Drive';
        gdriveLink.appendChild(gdriveLinkSpan);
        return gdriveLink;
      }

      // #1645 U-068: a ready document opens on its values with one status
      // line; the steps are shown only while one is still open
      var ready = doc.stage === 'ready';
      panel.appendChild(ready ? buildReadyLine() : buildStepList(doc, data));
      var valuesBox = buildDocValues(data);
      if (valuesBox) panel.appendChild(valuesBox);
      var valuesNote = buildValuesNote(data);
      if (valuesNote) panel.appendChild(valuesNote);
      var originNote = buildOriginNote(data);
      if (originNote) panel.appendChild(originNote);
      var confirmBox = buildConfirmReview(doc);
      if (confirmBox) panel.appendChild(confirmBox);
      var exBox = buildExerciseBackLinks(data);
      if (exBox) panel.appendChild(exBox);
      var link = driveLink();
      if (link && linkHost) linkHost.appendChild(link);

      // ── The text and the metadata ──
      var right = document.createElement('div');
      right.className = 'doc-detail-right';

      // OCR pages: behind a disclosure for a ready document; open while the
      // document waits for a person (comparing the text with the page IS the task)
      var pagesHost = right;
      if (ready && data.pages && data.pages.length > 0) {
        var disclosure = document.createElement('details');
        disclosure.className = 'doc-transcript';
        if (quickLook.page) disclosure.open = true;  // a cited page is shown
        disclosure.appendChild(setI18n(document.createElement('summary'), 'Prepis textu', 'Text transcript'));
        right.appendChild(disclosure);
        pagesHost = disclosure;
      }
      if (data.pages && data.pages.length > 0) {
        data.pages.forEach(function(page) {
          var pageDiv = document.createElement('div');
          pageDiv.className = 'doc-ocr-page';
          // #1051: the cited page of a deep link or a chat chip is marked and scrolled to
          if (quickLook.page && Number(page.page_number) === Number(quickLook.page)) {
            pageDiv.classList.add('is-cited');
            setTimeout(function () { if (pageDiv.isConnected) pageDiv.scrollIntoView({ block: 'nearest' }); }, 0);
          }

          var header = document.createElement('div');
          header.className = 'doc-ocr-page-header';
          setI18n(header, 'Strana ' + page.page_number, 'Page ' + page.page_number);
          pageDiv.appendChild(header);

          var textDiv = document.createElement('div');
          textDiv.className = 'doc-ocr-text';
          textDiv.textContent = loc(page, 'text');
          pageDiv.appendChild(textDiv);

          pagesHost.appendChild(pageDiv);
        });
      } else {
        var noOcr = document.createElement('div');
        noOcr.className = 'doc-ocr-page';
        var noOcrSpan = document.createElement('span');
        noOcrSpan.className = 'section-meta';
        noOcrSpan.setAttribute('data-sk', 'Text e\u0161te nie je pre\u010d\u00edtan\u00fd.');
        noOcrSpan.setAttribute('data-en', 'The text has not been read yet.');
        noOcrSpan.textContent = 'The text has not been read yet.';
        noOcr.appendChild(noOcrSpan);
        right.appendChild(noOcr);
      }

      // ── Metadata section ──
      var metaSection = document.createElement('div');
      metaSection.className = 'doc-meta-section';

      function addMetaRow(labelSk, labelEn, value) {
        var row = document.createElement('div');
        row.className = 'doc-meta-row';
        var lbl = document.createElement('span');
        lbl.className = 'doc-meta-label';
        lbl.setAttribute('data-sk', labelSk);
        lbl.setAttribute('data-en', labelEn);
        lbl.textContent = dashLang === 'sk' ? labelSk : labelEn;
        row.appendChild(lbl);
        var val = document.createElement('span');
        val.className = 'doc-meta-value';
        if (typeof value === 'string') {
          val.textContent = value;
        } else {
          val.appendChild(value);
        }
        row.appendChild(val);
        metaSection.appendChild(row);
      }

      /** A row of names as plain text; `name` reads one entry. */
      function addMetaList(labelSk, labelEn, items, name) {
        if (!Array.isArray(items) || !items.length) return;
        addMetaRow(labelSk, labelEn, items.map(function (x) {
          return typeof x === 'string' ? x : ((name && name(x)) || x.name || JSON.stringify(x));
        }).join(', '));
      }

      // The category, the date and the file name are in the header above.
      if (loc(data, 'institution')) addMetaRow('Inštitúcia', 'Institution', loc(data, 'institution'));
      var sm = data.structured_metadata || {};
      if (sm.handwritten) {
        addMetaRow('Formát', 'Format', setI18n(document.createElement('span'), 'Ručne písané', 'Handwritten'));
      }
      if (data.ai_summary) addMetaRow('Zhrnutie', 'Summary', loc(data, 'ai_summary'));
      if (sm.plain_summary) {
        addMetaRow('Zhrnutie', 'Summary', dashLang === 'sk' && sm.plain_summary_sk ? sm.plain_summary_sk : sm.plain_summary);
      }
      addMetaList('Poskytovatelia', 'Providers', sm.providers);
      addMetaList('Lekári', 'Doctors', sm.doctors);
      addMetaList('Diagnózy', 'Diagnoses', sm.diagnoses, function (dx) {
        return dx.code ? dx.code + (dx.name ? ': ' + dx.name : '') : '';
      });
      addMetaList('Lieky', 'Medications', sm.medications);
      addMetaList('Nálezy', 'Findings', sm.findings);
      addMetaList('Štítky', 'Tags', data.ai_tags);

      right.appendChild(metaSection);
      panel.appendChild(right);

      host.appendChild(panel);
      applyDashLang();
    }

    // ── Previews, grid and quick look (#948) ─────────────────────────────
    /* Previews come from GET /api/doc-thumbnails?ids=…&size=s|l (the demo answers
       from its own data): only for tiles near the viewport, up to 24 ids per call,
       ONE request at a time (the server holds one DB connection), kept for the
       page's lifetime and dropped when the patient changes. A document without a
       preview (null) keeps its flat file-type mark: never an emoji, never a
       broken image. */
    var THUMB_BATCH = 24;
    var DOC_VIEW_KEY = 'oncofiles_doc_view';
    var SVG_NS = 'http://www.w3.org/2000/svg';
    var docView = readDocView();       // grid (default) | list, remembered per browser
    var thumbCache = new Map();        // 'id:s' | 'id:l' -> {src, src_en?} | null (no preview)
    var thumbWanted = [];              // small previews to ask for, in order
    var thumbInFlight = [];            // cache keys ('id:size') of the one request under way
    var thumbLargeWanted = null;       // the one large preview the quick look waits for
    var thumbBusy = false;
    var thumbGen = 0;                  // bumped when the patient changes: late answers are dropped
    var thumbsOff = false;             // the route is not there (404): marks only
    var thumbPumpTimer = null;
    var thumbObserver = null;
    var quickLook = { id: null, opener: null, details: {}, page: null };
    var IMAGE_EXT = { jpg: 1, jpeg: 1, png: 1, gif: 1, webp: 1, heic: 1, heif: 1, tif: 1, tiff: 1, bmp: 1 };
    var TEXT_DOC_EXT = { doc: 1, docx: 1, odt: 1, rtf: 1, txt: 1, md: 1, pages: 1 };
    var VIDEO_EXT = { mov: 1, mp4: 1, m4v: 1 };
    var SORT_DIR_TEXT = {
      date: [['od najstarších', 'oldest first'], ['od najnovších', 'newest first']],
      text: [['A–Z', 'A–Z'], ['Z–A', 'Z–A']],
      stage: [['najprv vyžadujúce pozornosť', 'needs attention first'], ['najprv pripravené', 'ready first']]
    };

    function readDocView() {
      // grid by default (maintainer 2026-11-27); a remembered "list" stays
      try { return localStorage.getItem(DOC_VIEW_KEY) === 'list' ? 'list' : 'grid'; }
      catch (e) { return 'grid'; }
    }

    function findDoc(id) {
      for (var i = 0; i < docsData.length; i++) if (String(docsData[i].id) === String(id)) return docsData[i];
      // #1051: a deep-linked document that is not in the list (not yet indexed)
      if (deepLinkDoc && String(deepLinkDoc.id) === String(id)) return deepLinkDoc;
      return null;
    }

    // ── Deep link to one document (#1051): /dashboard#doc=<id>[&page=<n>] ──
    // Every channel (MCP dashboard_url, the chat chips, Signal) links here. The
    // fragment never reaches a server log; the patient is the session's selected
    // one, and the document is read only through the ACL'd /api/doc-detail
    // (#867: a foreign and an unknown id give the same 404, so the page shows
    // the same neutral message for both). Ids only, never a name or a token.
    var deepLinkDoc = null;      // a pseudo row for a document not in the list
    var deepLinkPending = null;  // {id, page} until the patient's documents are loaded
    var DEEP_LINK_RE = /^#doc=(\d{1,12})(?:&page=(\d{1,5}))?$/;

    function parseDocHash(hash) {
      var m = DEEP_LINK_RE.exec(String(hash || ''));
      if (!m) return null;
      var id = Number(m[1]);
      var page = m[2] ? Number(m[2]) : null;
      return id > 0 ? { id: id, page: page && page > 0 ? page : null } : null;
    }

    var docLinkNoticeTimer = null;
    function docLinkNotice(sk, en) {
      var el = document.getElementById('doc-link-toast');
      if (!el) {
        el = document.createElement('div');
        el.id = 'doc-link-toast';
        el.className = 'demo-toast';
        el.setAttribute('role', 'status');
        document.body.appendChild(el);
      }
      setI18n(el, sk, en);
      el.hidden = false;
      if (docLinkNoticeTimer) clearTimeout(docLinkNoticeTimer);
      docLinkNoticeTimer = setTimeout(function () { el.hidden = true; }, 4500);
    }

    function docNotFound() {
      // one neutral text for "not yours" and "does not exist" (#867, no oracle)
      docLinkNotice('Tento dokument sa nenašiel.', 'This document was not found.');
    }

    /** Detail of a document of ``pid`` through the ACL'd route, or null (any refusal). */
    async function fetchDocDetail(id, pid) {
      if (DEMO) {
        try {
          var demoDetail = await apiFetch('/api/doc-detail/' + Number(id));
          return demoDetail && !demoDetail.error ? demoDetail : null;
        } catch (e) { return null; }
      }
      try {
        var resp = await fetch('/api/doc-detail/' + Number(id) + '?patient_id=' + encodeURIComponent(pid), {
          credentials: 'same-origin'
        });
        if (resp.status === 401) { logout(); return null; }
        if (!resp.ok) return null;
        var data = await resp.json();
        return data && !data.error ? data : null;
      } catch (e) { return null; }
    }

    /** Open one document by id: the quick look of a listed row, else its detail
     *  fetched through the ACL'd route, else another of the caregiver's OWN
     *  patients (switched only through the patient selector), else the neutral
     *  not-found notice. */
    async function openDocById(id, page, opener) {
      var docId = Number(id);
      if (!(docId > 0)) { docNotFound(); return; }
      quickLook.page = page || null;
      if (findDoc(docId)) { openQuickLook(docId, opener); return; }
      var forPatient = currentPatientId;
      var data = await fetchDocDetail(docId, forPatient);
      if (forPatient !== currentPatientId) return;
      if (data) {
        deepLinkDoc = {
          id: docId, filename: data.filename || '', category: data.category || null,
          date: data.document_date || null, document_date: data.document_date || null,
          institution: data.institution || '', stage: null, steps: {}
        };
        quickLook.details[docId] = data;
        openQuickLook(docId, opener);
        return;
      }
      if (!DEMO) {
        var others = patientsCache.filter(function (p) {
          return p.patient_id !== forPatient && !adminPatientIds.has(p.patient_id);
        }).slice(0, 10);
        for (var i = 0; i < others.length; i++) {
          if (await fetchDocDetail(docId, others[i].patient_id)) {
            var select = document.getElementById('patient-select');
            if (select) select.value = others[i].patient_id;
            deepLinkPending = { id: docId, page: page || null };
            switchPatient(others[i].patient_id);  // the existing selector path
            return;
          }
        }
      }
      docNotFound();
    }

    /** After the documents are loaded (or on hashchange): open the deep link. */
    function openPendingDeepLink() {
      var link = deepLinkPending || parseDocHash(location.hash);
      if (!link || !currentPatientId) return;
      deepLinkPending = null;
      // consumed: the 60 s refresh never reopens it
      writeViewHash();
      openDocById(link.id, link.page, null);
    }

    window.addEventListener('hashchange', function () {
      if (parseDocHash(location.hash)) { openPendingDeepLink(); return; }
      if (ADMIN_PAGE) return;
      var anchor = parseSettingsHash(location.hash);
      if (anchor) { openSettingsAnchor(anchor); return; }
      var part = parsePageHash(location.hash);
      if (part) { showPage(part); return; }
      if (applyViewHash(location.hash)) showDocList();
    });

    function indexOfDoc(list, id) {
      for (var i = 0; i < list.length; i++) if (String(list[i].id) === String(id)) return i;
      return -1;
    }

    function thumbKey(id, size) { return String(id) + ':' + size; }

    /** pdf | image | video | doc | other, from the file name's extension (rows carry no mime type). */
    function fileKind(d) {
      var m = /\.([a-z0-9]{1,5})$/i.exec(String(d.filename || ''));
      var ext = m ? m[1].toLowerCase() : '';
      if (ext === 'pdf') return { kind: 'pdf', label: 'PDF' };
      if (IMAGE_EXT[ext]) return { kind: 'image', label: ext === 'jpeg' ? 'JPG' : ext.toUpperCase().slice(0, 4) };
      if (VIDEO_EXT[ext]) return { kind: 'video', label: ext.toUpperCase() };
      if (TEXT_DOC_EXT[ext]) return { kind: 'doc', label: ext === 'docx' ? 'DOC' : ext.toUpperCase().slice(0, 4) };
      return { kind: 'other', label: ext ? ext.toUpperCase().slice(0, 4) : '' };
    }

    function svgEl(tag, attrs) {
      var el = document.createElementNS(SVG_NS, tag);
      Object.keys(attrs).forEach(function (k) { el.setAttribute(k, attrs[k]); });
      return el;
    }

    /** The flat file-type mark: shown while a preview loads, and for good when there is none. */
    function typeMark(d) {
      var info = fileKind(d);
      var svg = svgEl('svg', { viewBox: '0 0 40 52', 'class': 'type-mark type-' + info.kind, 'aria-hidden': 'true', focusable: 'false' });
      if (info.kind === 'image') {
        svg.appendChild(svgEl('rect', { x: 7, y: 9, width: 26, height: 20, rx: 2, 'class': 'tm-frame' }));
        svg.appendChild(svgEl('circle', { cx: 26, cy: 15, r: 2.6, 'class': 'tm-sun' }));
        svg.appendChild(svgEl('path', { d: 'M8.5 27.5l7-8.5 5 6 3-3.5 8 6z', 'class': 'tm-hill' }));
      } else if (info.kind === 'video') {
        // a film strip: frame with sprocket holes on both edges and a play triangle
        svg.appendChild(svgEl('rect', { x: 7, y: 8, width: 26, height: 22, rx: 2, 'class': 'tm-film' }));
        [10, 15.5, 21, 26.5].forEach(function (y) {
          svg.appendChild(svgEl('rect', { x: 8.5, y: y - 1, width: 2.4, height: 2, rx: 0.5, 'class': 'tm-hole' }));
          svg.appendChild(svgEl('rect', { x: 29.1, y: y - 1, width: 2.4, height: 2, rx: 0.5, 'class': 'tm-hole' }));
        });
        svg.appendChild(svgEl('path', { d: 'M17 13.5v9l7.5-4.5z', 'class': 'tm-play' }));
      } else {
        [[9, 24], [14, 18], [19, 22], [24, 14]].forEach(function (l) {
          svg.appendChild(svgEl('rect', { x: 8, y: l[0], width: l[1], height: 2.2, rx: 1.1, 'class': 'tm-line' }));
        });
      }
      if (info.label) {
        svg.appendChild(svgEl('rect', { x: 8, y: 34, width: 24, height: 11, rx: 2.5, 'class': 'tm-badge' }));
        var label = svgEl('text', { x: 20, y: 42.1, 'text-anchor': 'middle', 'class': 'tm-label' });
        label.textContent = info.label;
        svg.appendChild(label);
      }
      return svg;
    }

    /** The picture of a preview; if it cannot be drawn, the file-type mark takes its place. */
    function thumbImg(entry, d) {
      var img = document.createElement('img');
      img.alt = '';
      img.decoding = 'async';
      img.addEventListener('error', function () {
        var box = img.parentNode;
        if (box) { box.replaceChild(typeMark(d), img); box.classList.remove('has-img'); }
      });
      img.src = loc(entry, 'src');
      return img;
    }

    /** A preview tile: the cached picture, else the file-type mark (asked for when it scrolls near). */
    function buildThumb(d) {
      var box = document.createElement('span');
      box.className = 'doc-thumb';
      box.setAttribute('data-thumb-id', String(d.id));
      if (fileKind(d).kind === 'video') box.classList.add('is-video');  // a play mark over its frame
      var entry = hasPreview(d) ? thumbCache.get(thumbKey(d.id, 's')) : null;  // inbox: the mark for good
      if (entry) {
        box.appendChild(thumbImg(entry, d));
        box.classList.add('has-img');
      } else {
        box.appendChild(typeMark(d));
        if (entry === undefined && !thumbsOff) observeThumb(box);
      }
      return box;
    }

    function observeThumb(box) {
      if (typeof IntersectionObserver === 'undefined') { wantThumb(box.getAttribute('data-thumb-id')); return; }
      if (!thumbObserver) {
        thumbObserver = new IntersectionObserver(function (entries, observer) {
          entries.forEach(function (en) {
            if (!en.isIntersecting) return;
            observer.unobserve(en.target);
            wantThumb(en.target.getAttribute('data-thumb-id'));
          });
        }, { rootMargin: '320px 0px' });
      }
      thumbObserver.observe(box);
    }

    function resetThumbObserver() {
      if (thumbObserver) { thumbObserver.disconnect(); thumbObserver = null; }
    }

    function wantThumb(id) {
      id = String(id);
      if (!/^\d+$/.test(id)) return;  // only integer document ids go to /api/doc-thumbnails
      if (thumbsOff || thumbCache.has(thumbKey(id, 's'))) return;
      if (thumbWanted.indexOf(id) !== -1 || thumbInFlight.indexOf(thumbKey(id, 's')) !== -1) return;
      thumbWanted.push(id);
      scheduleThumbPump();
    }

    function scheduleThumbPump() {
      if (thumbPumpTimer) return;
      // a short pause collects the tiles of one scroll into one request
      thumbPumpTimer = setTimeout(function () { thumbPumpTimer = null; pumpThumbs(); }, 40);
    }

    function isPreview(entry) {
      function ok(src) { return typeof src === 'string' && src.indexOf('data:image/') === 0; }
      return !!entry && ok(entry.src) && (entry.src_en == null || ok(entry.src_en));
    }

    /** One request at a time: the quick look's large preview first, else the next small batch. */
    async function pumpThumbs() {
      if (thumbBusy || thumbsOff) return;
      var size, ids;
      if (thumbLargeWanted !== null) { size = 'l'; ids = [thumbLargeWanted]; thumbLargeWanted = null; }
      else if (thumbWanted.length) { size = 's'; ids = thumbWanted.splice(0, THUMB_BATCH); }
      else return;
      thumbBusy = true;
      thumbInFlight = ids.map(function (id) { return thumbKey(id, size); });
      var gen = thumbGen;
      var answer = {};
      try {
        var data = await apiFetch('/api/doc-thumbnails?ids=' + ids.map(encodeURIComponent).join(',') + '&size=' + size);
        answer = (data && data.thumbnails) || {};
      } catch (e) {
        if (e && e.status === 404) thumbsOff = true;  // marks stay; nothing is asked again
      }
      thumbBusy = false;
      thumbInFlight = [];
      if (gen === thumbGen) {
        ids.forEach(function (id) {
          var entry = answer[id];
          thumbCache.set(thumbKey(id, size), isPreview(entry) ? entry : null);
          if (size === 's') applyThumb(id);
          else if (quickLook.id !== null && String(quickLook.id) === id) showLargePreview();
        });
      }
      pumpThumbs();
    }

    /** A preview arrived: swap it into every tile of that document once it is decoded. */
    function applyThumb(id) {
      var entry = thumbCache.get(thumbKey(id, 's'));
      var d = findDoc(id);
      if (!entry || !d) return;  // null: the file-type mark stays
      document.querySelectorAll('.doc-thumb[data-thumb-id]').forEach(function (box) {
        if (box.getAttribute('data-thumb-id') !== String(id) || box.querySelector('img')) return;
        var img = thumbImg(entry, d);
        var swap = function () { clearEl(box); box.appendChild(img); box.classList.add('has-img'); };
        if (img.decode) img.decode().then(swap, function () { thumbCache.set(thumbKey(id, 's'), null); });
        else swap();
      });
      if (quickLook.id !== null && String(quickLook.id) === String(id)) showLargePreview();
    }

    function resetThumbs() {
      thumbGen += 1;
      thumbCache.clear();
      thumbWanted = [];
      thumbLargeWanted = null;
      thumbsOff = false;
      resetThumbObserver();
      resetQuarantinePreviews();  // #976: they belong to this sign-in and patient
    }

    // ── Grid view ──

    function setDocView(view) {
      docView = view === 'grid' ? 'grid' : 'list';
      try { localStorage.setItem(DOC_VIEW_KEY, docView); } catch (e) { /* no storage: the choice lasts this page */ }
      updateDocViewControls();
      renderTable();
      writeViewHash();
    }

    function updateDocViewControls() {
      var grid = docView === 'grid';
      [['view-btn-list', !grid], ['view-btn-grid', grid]].forEach(function (pair) {
        var btn = document.getElementById(pair[0]);
        if (!btn) return;
        btn.setAttribute('aria-pressed', pair[1] ? 'true' : 'false');
      });
      var tableWrap = document.getElementById('doc-table-wrap');
      var gridWrap = document.getElementById('doc-grid-wrap');
      var legend = document.querySelector('.steps-legend');  // explains the list's step marks
      if (tableWrap) tableWrap.hidden = grid;
      if (gridWrap) gridWrap.hidden = !grid;
      if (legend) legend.hidden = grid;
      var sort = document.getElementById('grid-sort');  // the table sorts by its headers
      if (sort) sort.hidden = !grid;
      syncGridSort();
    }

    /** The grid's "sorted by" line follows the table's sort column and direction. */
    function syncGridSort() {
      var select = document.getElementById('grid-sort-col');
      if (select) select.value = sortCol;
      var arrow = document.getElementById('grid-sort-arrow');
      if (arrow) arrow.textContent = sortAsc ? '▲' : '▼';
      var label = document.getElementById('grid-sort-dir-label');
      if (label) {
        var kind = (sortCol === 'date' || sortCol === 'uploaded_at') ? 'date' : sortCol === 'stage_rank' ? 'stage' : 'text';
        var text = SORT_DIR_TEXT[kind][sortAsc ? 0 : 1];
        setI18n(label, text[0], text[1]);
      }
    }

    function defaultSortAsc(col) { return !(col === 'uploaded_at' || col === 'date'); }

    /** One sort for the table and the grid: header arrows, the grid line, the list. */
    function setSort(col, asc) {
      sortCol = col;
      sortAsc = asc;
      syncSortHeaders();
      renderTable();
      writeViewHash();
    }

    function syncSortHeaders() {
      document.querySelectorAll('.sort-btn').forEach(function (btn) {
        var th = btn.parentNode;
        var on = btn.dataset.sort === sortCol;
        if (on) th.setAttribute('aria-sort', sortAsc ? 'ascending' : 'descending');
        else th.removeAttribute('aria-sort');
        btn.querySelector('.sort-arrow').textContent = on ? (sortAsc ? '▲' : '▼') : '';
      });
      syncGridSort();
    }

    function setGridSort(col) { setSort(col, defaultSortAsc(col)); }
    function toggleSortDir() { setSort(sortCol, !sortAsc); }

    function renderGrid(sorted) {
      var grid = document.getElementById('doc-grid');
      clearEl(grid);
      sorted.forEach(function (d) { grid.appendChild(buildDocCard(d)); });
    }

    /** A card: preview, name (two lines), category and date, status shape and label. */
    function buildDocCard(d) {
      var li = document.createElement('li');
      li.className = 'doc-card-item';
      var card = document.createElement('button');
      card.type = 'button';
      card.className = 'doc-card is-' + stageKind(d);
      card.setAttribute('data-doc-id', String(d.id));
      card.setAttribute('aria-haspopup', 'dialog');
      var name = loc(d, 'filename');
      // #1645 U-069: the title says what the document is (its category, once),
      // the second line where and when; the file name only for inbox and
      // unnamed files (and in the detail). The description part of a standard
      // name tells two documents of one category and day apart (tooltip).
      var cat = docWhat(d);
      var description = loc(d, 'description');
      card.title = cat ? cat[dashLang === 'sk' ? 0 : 1] + (description ? ': ' + description : '') : name;

      var shot = document.createElement('span');
      shot.className = 'doc-card-shot';
      shot.appendChild(buildThumb(d));
      card.appendChild(shot);

      var body = document.createElement('span');
      body.className = 'doc-card-body';
      if (cat) {
        var title = setI18n(document.createElement('span'), cat[0], cat[1]);
        title.className = 'doc-card-name';
        body.appendChild(title);
      } else {
        body.appendChild(filenameText(name, 'doc-card-name'));
      }
      var meta = document.createElement('span');
      meta.className = 'doc-card-meta';
      var date = document.createElement('span');
      date.className = 'doc-card-date';
      date.textContent = docWhere(d);
      meta.appendChild(date);
      body.appendChild(meta);
      var foot = document.createElement('span');
      foot.className = 'doc-card-stage';
      foot.appendChild(stageChip(d, true));  // the steps are in the quick look's detail
      body.appendChild(foot);
      card.appendChild(body);

      card.addEventListener('click', function () { openQuickLook(d.id, card); });
      li.appendChild(card);
      return li;
    }

    // ── Quick look: the first page large, the document detail beside it ──

    function openQuickLook(id, opener) {
      var d = findDoc(id);
      var overlay = document.getElementById('quicklook');
      if (!d || !overlay) return;
      var wasOpen = quickLook.id !== null;
      quickLook.id = d.id;
      if (!wasOpen) {
        quickLook.opener = opener || document.activeElement;
        overlay.hidden = false;
        lockPageScroll(true);
      }
      renderQuickLook();
      if (!wasOpen) document.getElementById('ql-panel').focus();
    }

    function renderQuickLook() {
      if (qLook) { renderQuarantineLook(); return; }  // #976: a quarantined file
      var d = findDoc(quickLook.id);
      if (!d) return;
      renderQuickLookNav();
      showLargePreview();
      renderQuickLookDetail(d);
    }

    /** Title, category and date, position in the list, previous / next. */
    function renderQuickLookNav() {
      var d = findDoc(quickLook.id);
      if (!d) return;
      document.getElementById('ql-title').textContent = loc(d, 'filename');
      var meta = document.getElementById('ql-meta');
      clearEl(meta);
      meta.appendChild(d.category ? categoryBadge(d.category) : noCategoryMark());
      var date = document.createElement('span');
      date.className = 'ql-date';
      date.textContent = fmtDate(d.date);
      meta.appendChild(date);
      // a ready document says so in its detail; anything else already here
      if (d.stage !== 'ready') meta.appendChild(stageChip(d));
      var list = docListView().sorted;
      var idx = indexOfDoc(list, d.id);
      document.getElementById('ql-pos').textContent = idx >= 0 ? (idx + 1) + ' / ' + list.length : '';
      var prev = document.getElementById('ql-prev');
      var next = document.getElementById('ql-next');
      prev.disabled = idx <= 0;
      next.disabled = idx < 0 || idx >= list.length - 1;
      // a button that just became disabled must not keep (and lose) the focus
      if (document.activeElement === prev || document.activeElement === next) {
        if (document.activeElement.disabled) document.getElementById('ql-panel').focus();
      }
    }

    /** The large first page; until it arrives, the small preview or the file-type mark. */
    function showLargePreview() {
      var d = findDoc(quickLook.id);
      var page = document.getElementById('ql-page');
      if (!d || !page) return;
      var preview = hasPreview(d);  // an inbox row shows its file-type mark as the page
      var large = preview ? thumbCache.get(thumbKey(d.id, 'l')) : null;
      var entry = large || (preview ? thumbCache.get(thumbKey(d.id, 's')) : null);
      clearEl(page);
      if (entry) {
        var img = thumbImg(entry, d);
        img.alt = (dashLang === 'sk' ? 'Prvá strana: ' : 'First page: ') + loc(d, 'filename');
        page.appendChild(img);
      } else {
        page.appendChild(typeMark(d));
      }
      page.classList.toggle('has-img', !!entry);
      var waiting = large === undefined && !thumbsOff;
      page.classList.toggle('is-loading', waiting);
      if (waiting && thumbInFlight.indexOf(thumbKey(d.id, 'l')) === -1) {
        thumbLargeWanted = String(d.id);  // only the latest: arrows held down ask for one page
        scheduleThumbPump();
      }
    }

    function renderQuickLookDetail(d) {
      var host = document.getElementById('ql-detail');
      var links = document.getElementById('ql-links');
      clearEl(links);
      if (d.inbox) { renderInboxDetail(d, host); return; }  // nothing to fetch
      var cached = quickLook.details[d.id];
      if (cached) { renderDocDetail(d, cached, host, links); return; }
      clearEl(host);
      var loading = document.createElement('div');
      loading.className = 'doc-detail-loading';
      loading.appendChild(skeletonLines(4, 'Načítavam detail…', 'Loading detail…'));
      host.appendChild(loading);
      var id = d.id;
      function failed() {
        if (quickLook.id !== id) return;
        clearEl(loading);
        loading.appendChild(setI18n(document.createElement('span'), 'Detail sa nepodarilo načítať.', 'The detail could not be loaded.'));
      }
      apiFetch('/api/doc-detail/' + id).then(function (data) {
        if (!data || data.error) { failed(); return; }
        quickLook.details[id] = data;
        if (quickLook.id === id) renderDocDetail(findDoc(id) || d, data, host, links);
      }).catch(failed);
    }

    /** Left / Right: the previous or next document of the list as it is filtered and sorted now. */
    function quickLookStep(delta) {
      if (quickLook.id === null) return;
      if (qLook) { quarantineLookStep(delta); return; }  // #976
      var list = docListView().sorted;
      var idx = indexOfDoc(list, quickLook.id);
      var next = idx < 0 ? null : list[idx + Number(delta)];
      if (next) openQuickLook(next.id);
    }

    function closeQuickLook() {
      var overlay = document.getElementById('quicklook');
      if (!overlay || quickLook.id === null) return;
      var lastId = quickLook.id;
      var opener = quickLook.opener;
      quickLook = { id: null, opener: null, details: {}, page: null };
      deepLinkDoc = null;  // #1051: a deep-linked row lives only while it is shown
      thumbLargeWanted = null;
      qLook = null;  // #976
      qPreviewLargeWanted = null;
      overlay.hidden = true;
      ['ql-page', 'ql-detail', 'ql-links'].forEach(function (elId) { clearEl(document.getElementById(elId)); });
      lockPageScroll(false);
      // Focus goes back where the person was: the tile or card of the document
      // shown last (the opener itself unless they moved on with the arrows).
      var sel = docView === 'grid' ? '#doc-grid .doc-card' : '#doc-tbody .row-open';
      var target = findById(sel, 'data-doc-id', lastId);
      if (!target && opener && opener.isConnected) target = opener;
      if (target) target.focus();
    }

    function lockPageScroll(on) {
      var root = document.documentElement;
      if (on) {
        var gap = window.innerWidth - root.clientWidth;  // keep the page from shifting
        root.classList.add('ql-lock');
        if (gap > 0) document.body.style.paddingRight = gap + 'px';
      } else {
        root.classList.remove('ql-lock');
        document.body.style.paddingRight = '';
      }
    }

    // ── Dialogs (#1645 U-112): the quick look's focus rules for every dialog ──
    // Opening moves the focus into the panel, Tab stays inside, closing gives
    // the focus back to where the person was.
    var openDialogId = null;
    var dialogOpener = null;

    function openDialog(id) {
      var box = document.getElementById(id);
      if (!box) return;
      if (openDialogId && openDialogId !== id) document.getElementById(openDialogId).hidden = true;
      if (!openDialogId) dialogOpener = document.activeElement;
      openDialogId = id;
      box.hidden = false;
      lockPageScroll(true);
      box.querySelector('.dialog-panel').focus();
    }

    function closeDialog(id) {
      var box = document.getElementById(id);
      if (box) box.hidden = true;
      if (openDialogId !== id) return;
      openDialogId = null;
      lockPageScroll(false);
      // a menu item that opened it is hidden again: the menu's button stands in
      var back = dialogOpener && dialogOpener.isConnected && dialogOpener.offsetParent
        ? dialogOpener : document.getElementById('account-btn');
      dialogOpener = null;
      if (back) back.focus();
    }

    document.addEventListener('keydown', function (e) {
      if (openDialogId && e.key === 'Tab') trapFocus(e, document.querySelector('#' + openDialogId + ' .dialog-panel'));
    });

    function trapQuickLookFocus(e) { trapFocus(e, document.getElementById('ql-panel')); }

    /** Tab stays inside the open panel. */
    function trapFocus(e, panel) {
      var items = Array.prototype.filter.call(
        panel.querySelectorAll('button, a[href], input, select, textarea, summary, [tabindex]:not([tabindex="-1"])'),
        function (el) { return !el.disabled && el.tabIndex >= 0 && el.offsetParent !== null; });
      if (!items.length) { e.preventDefault(); panel.focus(); return; }
      var first = items[0];
      var last = items[items.length - 1];
      var active = document.activeElement;
      if (e.shiftKey && (active === first || active === panel || !panel.contains(active))) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (active === last || !panel.contains(active))) { e.preventDefault(); first.focus(); }
    }

    document.addEventListener('keydown', function (e) {
      if (quickLook.id === null) return;
      if (e.key === 'Tab') { trapQuickLookFocus(e); return; }
      if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && !e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
        e.preventDefault();
        quickLookStep(e.key === 'ArrowLeft' ? -1 : 1);
      }
    });

    updateDocViewControls();
    // the URL this page was opened with: a list state, or a card of the settings
    applyViewHash(location.hash);
    pageWanted = parsePageHash(location.hash) || (parseViewHash(location.hash) ? 'docs' : pageWanted);
    settingsPending = parseSettingsHash(location.hash);
    listPending = !!(parseViewHash(location.hash) || {}).filter && !pageReloaded();

    // ── One event log ────────────────────────────────────────────────────

    var activityData = null;
    var ACTIVITY_ROWS = 3;

    function skDocs(n, one, few, many) {
      return n === 1 ? one + ' 1 dokument' : (n >= 2 && n <= 4) ? few + ' ' + n + ' dokumenty' : many + ' ' + n + ' dokumentov';
    }

    /** What happened to the documents, newest first, one line per day and kind:
     *  filed, waiting for a review, and a run that stopped with none after it.
     *  Checks that found nothing and technical re-reads are not news (U-126). */
    function activityRows(events) {
      var rows = [];
      var byKey = {};
      var laterRun = false;
      function add(ev, kind, n) {
        var key = fmtDate(ev.at, 'en') + ':' + kind;  // the day as it is shown
        if (byKey[key]) { byKey[key].n += n; return; }
        byKey[key] = { at: ev.at, kind: kind, n: n };
        rows.push(byKey[key]);
      }
      (events || []).forEach(function (ev) {
        if (ev.kind === 'text_reread') return;
        var c = ev.counts || {};
        var filed = Number(ev.kind === 'drive_sync' ? c.new : c.filed) || 0;
        if (filed > 0) add(ev, 'filed', filed);
        if (Number(c.review) > 0) add(ev, 'review', Number(c.review));
        if ((ev.status === 'interrupted' || ev.status === 'failed') && !laterRun) add(ev, 'interrupted', 1);
        laterRun = true;
      });
      return rows.slice(0, ACTIVITY_ROWS);
    }

    function activityText(row) {
      var day = fmtDate(row.at);
      if (row.kind === 'filed') {
        return [day + ', ' + skDocs(row.n, 'zaradený', 'zaradené', 'zaradených'),
          day + ', ' + row.n + (row.n === 1 ? ' document filed' : ' documents filed')];
      }
      if (row.kind === 'review') {
        return [day + ', ' + skDocs(row.n, 'na vaše potvrdenie čaká', 'na vaše potvrdenie čakajú', 'na vaše potvrdenie čaká'),
          day + ', ' + row.n + (row.n === 1 ? ' document waiting for your review' : ' documents waiting for your review')];
      }
      return [day + ', spracovanie bolo prerušené; dokončí sa pri ďalšom behu',
        day + ', processing was interrupted; the next run finishes it'];
    }

    function renderActivity(data) {
      if (data) activityData = data;
      var card = document.getElementById('activity-section');
      var box = document.getElementById('activity-rows');
      if (!box) return;
      clearEl(box);
      var rows = activityRows(activityData && activityData.events);
      if (card) card.hidden = rows.length === 0;
      rows.forEach(function (r) {
        var row = document.createElement('div');
        row.className = 'activity-row';
        row.appendChild(stateMark(r.kind === 'filed' ? 'ready' : 'attention'));
        var text = activityText(r);
        var main = setI18n(document.createElement('span'), text[0], text[1]);
        main.className = 'activity-text';
        row.appendChild(main);
        box.appendChild(row);
      });
    }

    // ── Administration (admin sessions only; a panel loads when opened) ──

    var adminOpen = {};

    /** The admin's entries of the "More" menu; nobody else sees them. */
    function updateAccountAdmin() {
      var box = document.getElementById('account-admin');
      if (box) box.hidden = !isGlobalAdmin;
    }

    /** /dashboard/admin: the page holds no data, every panel's route checks the
     *  admin itself (`_require_admin`). Anyone else goes to the documents. */
    async function openAdminPage() {
      var skel = document.getElementById('page-skeleton');
      if (skel) skel.hidden = true;
      await loadPatients();
      if (authMode !== 'session') return;  // the session ended: the sign-in gate is up
      if (!patientsListOk) { showRefreshFailed(); return; }
      if (!isGlobalAdmin) { location.replace('/dashboard'); return; }
      updateAccountAdmin();
      var area = document.getElementById('admin-area');
      if (area) area.hidden = false;
      await refreshAdminPage();
    }

    async function refreshAdminPage() {
      if (!patientsListOk) { hideError(); await openAdminPage(); return; }
      if (!isGlobalAdmin) return;
      hideError();
      try {
        renderStatus(await apiFetch('/status'));
      } catch (e) {
        if (e.message !== 'Unauthorized') showRefreshFailed();
        return;
      }
      var open = Object.keys(adminOpen);
      for (var i = 0; i < open.length; i++) if (adminOpen[open[i]]) await loadAdminPanel(open[i]);
    }

    function toggleAdminPanel(key, headEl) {
      var body = document.getElementById('admin-body-' + key);
      if (!body) return;
      var open = body.hidden;
      body.hidden = !open;
      if (headEl) headEl.setAttribute('aria-expanded', open ? 'true' : 'false');
      adminOpen[key] = open;
      if (open) loadAdminPanel(key);
    }

    async function loadAdminPanel(key) {
      if (!isGlobalAdmin) return;
      try {
        if (key === 'drive') return;  // filled by /status (renderStatus)
        if (key === 'curated') { await loadCuratedOps(); return; }
        if (key === 'reread') { await loadRereadConsole(); return; }
        if (key === 'inbound') {
          var unmatched = await apiFetch('/api/inbound-unmatched');
          if (unmatched) renderInboundUnmatched(unmatched);
          return;
        }
        if (key === 'adoption') {
          var adoption = await apiFetch('/api/admin/adoption?weeks=8');
          if (adoption) renderAdoption(adoption);
          return;
        }
        if (key === 'chat') {
          var chatMon = await apiFetch('/api/admin/chat');
          if (chatMon) renderChatMonitor(chatMon);
          return;
        }
        if (key === 'oauth') {
          var oauthUsers = await apiFetch('/api/admin/oauth-users');
          if (oauthUsers) renderOauthUsers(oauthUsers);
          return;
        }
        if (key === 'schedules') {
          var sched = await apiFetch('/api/schedules');
          if (sched) renderSchedules(sched);
          return;
        }
        if (key === 'ai') {
          // #1423: local-model usage (the old cloud AI cost panel is gone;
          // the cloud line comes in the same answer, only when it has rows)
          await loadLlmUsage();
        }
      } catch (e) {
        console.warn('Admin panel failed to load:', key, e);
      }
    }

    // ── Processing Schedules (#287) ──────────────────────────────────
    var schedFilter = 'all';
    var schedData = null;

    function setSchedFilter(group) {
      schedFilter = group;
      document.querySelectorAll('[data-sched-filter]').forEach(function (b) {
        b.setAttribute('aria-pressed', b.dataset.schedFilter === group ? 'true' : 'false');
      });
      if (schedData) renderSchedules(schedData);
    }

    // Why a job (or the whole scheduler / the curated loop) is not active here.
    var SCHED_REASONS = {
      sync_disabled: ['Plánovač je na tomto serveri vypnutý', 'The scheduler is off on this server'],
      scheduler_not_running: ['Plánovač nebeží', 'The scheduler is not running'],
      ai_nightly_only: ['AI beží len v noci; úloha patrí do starého režimu', 'AI runs nightly only; this job belongs to the legacy mode'],
      legacy_mode: ['Starý režim (AI nie je len nočné)', 'Legacy mode (AI is not nightly-only)'],
      run_on_startup_off: ['Jednorazový beh po štarte je vypnutý', 'The one-off run after start is off'],
      gmail_calendar_disabled: ['Gmail a kalendár sú vypnuté', 'Gmail and Calendar are off'],
      integrity_check_off: ['Kontrola integrity je vypnutá', 'The integrity check is off'],
      not_registered: ['Na tomto serveri nie je zaregistrovaná', 'Not registered on this server'],
      curated_disabled: ['Kurátorská slučka je vypnutá', 'The curated loop is off'],
      google_disabled: ['Google integrácia je vypnutá', 'Google integration is off'],
      not_running: ['Nebeží', 'Not running']
    };


    function schedReasonText(code, sw) {
      var r = SCHED_REASONS[code] || [code || '', code || ''];
      var suffix = sw ? ' (' + sw + ')' : '';
      return [r[0] + suffix, r[1] + suffix];
    }

    /** How often a job runs, as [sk, en]; daily/weekly times from next_run_at in local time. */
    function schedCadence(j) {
      var t = j.trigger;
      if (!t) return ['jednorazovo, už prebehla', 'once, already ran'];
      if (t.kind === 'interval' && t.seconds) {
        if (t.seconds % 3600 === 0) {
          var h = t.seconds / 3600;
          return h === 1 ? ['každú hodinu', 'every hour'] : ['každých ' + h + ' h', 'every ' + h + ' h'];
        }
        var m = Math.round(t.seconds / 60);
        return ['každých ' + m + ' min', 'every ' + m + ' min'];
      }
      if (t.kind === 'date') return ['jednorazovo', 'once'];
      var next = parseTs(j.next_run_at);
      if (t.kind === 'cron' && next && (t.cadence === 'daily' || t.cadence === 'weekly')) {
        var tOpts = { hour: '2-digit', minute: '2-digit' };
        var skT = next.toLocaleTimeString('sk-SK', tOpts), enT = next.toLocaleTimeString('en-GB', tOpts);
        if (t.cadence === 'daily') return ['denne o ' + skT, 'daily at ' + enT];
        return [next.toLocaleDateString('sk-SK', { weekday: 'long' }) + ' o ' + skT,
                next.toLocaleDateString('en-GB', { weekday: 'long' }) + ' at ' + enT];
      }
      // a fixed daily slot comes as UTC text: show the viewer's local time
      var utc = /^daily (\d{2}):(\d{2}) UTC$/.exec(t.text || '');
      if (utc) {
        var slot = new Date();
        slot.setUTCHours(Number(utc[1]), Number(utc[2]), 0, 0);
        var at = timeBoth(slot.toISOString()).map(function (s) { return s.split(', ')[1]; });
        return ['denne o ' + at[0], 'daily at ' + at[1]];
      }
      return [t.text || '', t.text || ''];
    }

    function schedLine(parent, sk, en, cls) {
      var el = document.createElement('div');
      el.className = 'admin-meta' + (cls ? ' ' + cls : '');
      setI18n(el, sk, en);
      parent.appendChild(el);
      return el;
    }

    function renderSchedHeader(container, data) {
      var s = data.scheduler || {};
      var head = document.createElement('div');
      head.className = 'admin-state';
      head.appendChild(stateMark(s.running ? 'ready' : 'attention'));
      var txt = document.createElement('span');
      if (s.running) {
        var since = timeBoth(s.started_at);
        setI18n(txt, 'Plánovač beží od ' + since[0] + ', úloh: ' + (s.job_count || 0),
                'Scheduler running since ' + since[1] + ', jobs: ' + (s.job_count || 0));
      } else {
        var off = s.off_reason || {};
        var r = schedReasonText(off.reason || 'scheduler_not_running', off.switch);
        setI18n(txt, r[0], r[1]);
      }
      head.appendChild(txt);
      container.appendChild(head);
    }

    function renderCuratedLoop(container, c) {
      if (!c) return;
      var row = document.createElement('div');
      row.className = 'admin-row';
      var mark = stateMark(c.running ? 'ready' : 'attention');
      row.appendChild(mark);
      var info = document.createElement('div');
      info.className = 'admin-row-main';
      var nameEl = document.createElement('div');
      nameEl.className = 'admin-row-name';
      setI18n(nameEl, (c.name || {}).sk || 'Kurátorská slučka', (c.name || {}).en || 'Curated loop');
      info.appendChild(nameEl);
      schedLine(info, (c.desc || {}).sk || '', (c.desc || {}).en || '');
      if (!c.running) {
        var r = schedReasonText(c.reason, c.switch);
        schedLine(info, r[0], r[1]);
      } else {
        var mode = c.continuous
          ? ['priebežne: kontrola každých ' + c.poll_s + ' s, ' + c.chunk_docs + ' dok./beh',
             'continuous: probe every ' + c.poll_s + ' s, ' + c.chunk_docs + ' docs/run']
          : ['priebežný režim vypnutý', 'continuous mode off'];
        var sweep = c.nightly_hour == null
          ? ['súhrnný beh každú hodinu', 'sweep every hour']
          : ['nočný súhrnný beh o ' + c.nightly_hour + ':00 (Bratislava)', 'nightly sweep at ' + c.nightly_hour + ':00 (Bratislava)'];
        schedLine(info, mode[0] + ', ' + sweep[0], mode[1] + ', ' + sweep[1]);
        var probe = timeBoth(c.last_probe_at);
        var auto = timeBoth(c.last_auto_run_at);
        schedLine(info,
          'posledná kontrola: ' + probe[0] + ', kontrol: ' + c.probes_total + ', pacientov: ' + c.patients_probed,
          'last probe: ' + probe[1] + ', probes: ' + c.probes_total + ', patients: ' + c.patients_probed);
        schedLine(info,
          'automatických behov: ' + c.auto_runs_total + ' (posledný ' + auto[0] + '), čaká v inboxe: ' + c.pending_inbox_total + ', zablokovaných: ' + c.runs_blocked_total,
          'auto runs: ' + c.auto_runs_total + ' (last ' + auto[1] + '), pending in inbox: ' + c.pending_inbox_total + ', blocked: ' + c.runs_blocked_total);
      }
      row.appendChild(info);
      container.appendChild(row);
    }

    function renderSchedJob(container, j) {
      var row = document.createElement('div');
      row.className = 'admin-row';
      var kind = j.running ? 'progress' : ((j.last_error && (!j.last_ok || j.last_error > j.last_ok)) ? 'attention' : (j.last_ok ? 'ready' : 'progress'));
      var mark = stateMark(kind);
      row.appendChild(mark);

      var info = document.createElement('div');
      info.className = 'admin-row-main';
      var nameEl = document.createElement('div');
      nameEl.className = 'admin-row-name';
      setI18n(nameEl, (j.name || {}).sk || j.id, (j.name || {}).en || j.id);
      info.appendChild(nameEl);
      if (j.desc && (j.desc.sk || j.desc.en)) schedLine(info, j.desc.sk, j.desc.en);
      var cad = schedCadence(j);
      schedLine(info, cad[0], cad[1]);
      row.appendChild(info);

      var status = document.createElement('div');
      status.className = 'admin-row-state';
      var last = document.createElement('div');
      if (j.running) setI18n(last, 'Beží…', 'Running…');
      else if (j.last_ok) {
        var ok = timeBoth(j.last_ok);
        var dur = j.last_duration_s != null ? ' (' + j.last_duration_s + ' s)' : '';
        setI18n(last, 'naposledy OK ' + ok[0] + dur, 'last OK ' + ok[1] + dur);
      } else setI18n(last, 'ešte nebežala', 'not run yet');
      status.appendChild(last);
      if (j.next_run_at) {
        var nx = timeBoth(j.next_run_at);
        var nextEl = document.createElement('div');
        setI18n(nextEl, 'ďalší beh ' + nx[0], 'next run ' + nx[1]);
        status.appendChild(nextEl);
      }
      if (j.last_error) {
        var er = timeBoth(j.last_error);
        var errLine = document.createElement('div');
        errLine.className = 'is-bad';
        var type = j.last_error_type ? ': ' + j.last_error_type : '';
        setI18n(errLine, 'chyba ' + er[0] + type, 'error ' + er[1] + type);
        status.appendChild(errLine);
      }
      row.appendChild(status);
      container.appendChild(row);
    }

    function renderSchedInactive(container, inactive) {
      if (!inactive || !inactive.length) return;
      var det = document.createElement('details');
      det.className = 'fold';
      var sum = document.createElement('summary');
      setI18n(sum, 'Na tomto serveri neaktívne (' + inactive.length + ')', 'Not active on this server (' + inactive.length + ')');
      det.appendChild(sum);
      inactive.forEach(function(j) {
        var row = document.createElement('div');
        row.className = 'admin-row';
        var nameEl = document.createElement('div');
        nameEl.className = 'admin-row-name';
        setI18n(nameEl, (j.name || {}).sk || j.id, (j.name || {}).en || j.id);
        var info = document.createElement('div');
        info.className = 'admin-row-main';
        info.appendChild(nameEl);
        var r = schedReasonText(j.reason, j.switch);
        schedLine(info, r[0], r[1]);
        row.appendChild(info);
        det.appendChild(row);
      });
      container.appendChild(det);
    }

    function renderSchedules(data) {
      schedData = data;
      var container = document.getElementById('sched-jobs');
      clearEl(container);

      renderSchedHeader(container, data);
      if (schedFilter === 'all' || schedFilter === 'curated') renderCuratedLoop(container, data.curated_loop);

      var jobs = (data.jobs || []).filter(function(j) {
        return schedFilter === 'all' || j.group === schedFilter;
      });
      jobs.forEach(function(j) { renderSchedJob(container, j); });
      if (!jobs.length && schedFilter !== 'curated') {
        schedLine(container, 'Žiadne naplánované úlohy v tejto skupine.', 'No scheduled jobs in this group.');
      }
      renderSchedInactive(container, (data.inactive || []).filter(function(j) {
        return schedFilter === 'all' || j.group === schedFilter;
      }));

      // Prompt stats by call type
      var psContainer = document.getElementById('sched-prompt-stats');
      clearEl(psContainer);
      var byType = data.prompt_stats ? data.prompt_stats.by_call_type || {} : {};
      var typeLabels = {
        'ocr': 'OCR Extraction', 'summary_tags': 'AI Summary + Tags',
        'structured_metadata': 'Metadata Extraction', 'filename_description': 'Filename Description',
        'email_classify': 'Email Classification', 'calendar_classify': 'Calendar Classification'
      };
      document.getElementById('sched-prompt-block').hidden = !Object.keys(byType).length;
      var maxCalls = Math.max.apply(null, Object.values(byType).map(function(v) { return v.count || 0; }).concat([1]));

      Object.keys(byType).sort(function(a, b) { return (byType[b].count || 0) - (byType[a].count || 0); }).forEach(function(ct) {
        var v = byType[ct];
        var row = document.createElement('div');
        row.className = 'call-row';

        var label = document.createElement('span');
        label.className = 'call-name';
        label.textContent = typeLabels[ct] || ct;
        row.appendChild(label);

        var barBg = document.createElement('div');
        barBg.className = 'call-track';
        var bar = document.createElement('div');
        bar.className = 'call-bar';
        bar.style.width = ((v.count / maxCalls) * 100) + '%';
        barBg.appendChild(bar);
        row.appendChild(barBg);

        var stats = document.createElement('span');
        stats.className = 'call-count';
        stats.textContent = v.count + ' calls, $' + (v.cost_usd || 0).toFixed(3);
        if (v.errors > 0) stats.textContent += ', ' + v.errors + ' err';
        row.appendChild(stats);

        psContainer.appendChild(row);
      });
    }

    // ── Local model usage (#1423, admin only) ───────────────────────────
    // Counts only: calls, tokens and model seconds per day, model, job and
    // patient, from GET /api/admin/llm-usage. Built with createElement /
    // textContent only; the bars are decorative (aria-hidden) next to the tables.
    var llmUsageDays = 30;
    var llmUsageGroup = 'caller';
    var LLM_CALLER_LABELS = {
      ocr_ingest: ['Prepis strany (OCR)', 'Page transcription (OCR)'],
      ocr_retry: ['Opakovaný prepis strany', 'Page retry'],
      orientation: ['Otočenie strany', 'Page orientation'],
      orientation_probe: ['Skúšobné čítanie otočenia', 'Orientation probe'],
      reocr_pass: ['Opätovné čítanie', 'Re-OCR pass'],
      reocr_tile: ['Opätovné čítanie polovice', 'Re-OCR half page'],
      reocr_check: ['Kontrolné čítanie', 'Check reading'],
      reocr_retry: ['Opakované čítanie re-OCR', 'Re-OCR retry'],
      classify: ['Zatriedenie dokumentu', 'Classification'],
      extract_lab: ['Laboratórne hodnoty', 'Lab extraction'],
      extract_lab_code: ['Návrh laboratórneho kódu', 'Lab code proposal'],
      extract_clinical: ['Klinické údaje', 'Clinical extraction'],
      extract_exercise: ['Cvičenia', 'Exercise extraction'],
      chat: ['Chat', 'Chat'],
      chat_scorecard: ['Hodnotenie chatu', 'Chat scorecard'],
      holding_extract: ['Prepis skúšobného účtu', 'Trial transcription'],
      video_frames: ['Snímky videa', 'Video keyframes'],
      video_audio: ['Zvuk videa', 'Video audio'],
      other: ['Iné', 'Other']
    };
    var LLM_LANE_LABELS = {
      interactive: ['Interaktívny', 'Interactive'],
      background: ['Na pozadí', 'Background']
    };
    var LLM_SERIES_CLASSES = ['s0', 's1', 's2', 's3', 's4', 's5', 's6', 's7', 's8'];

    function llmUsageUrl() {
      return '/api/admin/llm-usage?days=' + llmUsageDays + '&group=' + llmUsageGroup;
    }

    async function loadLlmUsage() {
      var data = await apiFetch(llmUsageUrl());
      if (data) renderLlmUsage(data);
    }

    function llmUsagePills(attr, value) {
      document.querySelectorAll('[' + attr + ']').forEach(function (b) {
        var on = b.getAttribute(attr) === String(value);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
    }

    function setLlmUsageDays(days) {
      var n = parseInt(days, 10);
      llmUsageDays = n === 90 ? 90 : 30;
      llmUsagePills('data-llm-days', llmUsageDays);
      loadLlmUsage();
    }

    function setLlmUsageGroup(group) {
      llmUsageGroup = ['caller', 'model', 'patient'].indexOf(group) >= 0 ? group : 'caller';
      llmUsagePills('data-llm-group', llmUsageGroup);
      loadLlmUsage();
    }

    function fmtCount(n) {
      n = Number(n) || 0;
      if (n >= 1e6) return (Math.round(n / 1e5) / 10) + ' M';
      if (n >= 1e4) return Math.round(n / 1e3) + ' K';
      return String(n);
    }

    /** [sk, en] label of one series / table key in the current grouping. */
    function llmKeyLabel(group, key) {
      if (key === '_other') return ['ostatné', 'other'];
      if (group === 'caller') return LLM_CALLER_LABELS[key] || [key, key];
      if (group === 'lane') return LLM_LANE_LABELS[key] || [key, key];
      if (group === 'patient' && key === 'system') return ['bez pacienta (systém)', 'no patient (system)'];
      return [key, key];
    }

    function renderLlmUsage(data) {
      var totalsEl = document.getElementById('llm-usage-totals');
      var cloudEl = document.getElementById('llm-usage-cloud');
      var chart = document.getElementById('llm-usage-chart');
      var tables = document.getElementById('llm-usage-tables');
      if (!totalsEl || !chart || !tables || !data) return;
      var t = data.totals || {};
      var tok = (t.prompt_tokens || 0) + (t.completion_tokens || 0);
      setI18n(totalsEl,
        'Posledných ' + data.days + ' dní (' + dayBoth(data.since)[0] + ' – ' + dayBoth(data.until)[0] + '): ' +
          fmtCount(t.calls) + ' volaní, ' + fmtCount(tok) + ' tokenov (vstup ' +
          fmtCount(t.prompt_tokens) + ', výstup ' + fmtCount(t.completion_tokens) +
          ', z toho uvažovanie ' + fmtCount(t.reasoning_tokens) + '), ' +
          Math.round(t.model_seconds || 0) + ' s modelu.',
        'Last ' + data.days + ' days (' + dayBoth(data.since)[1] + ' – ' + dayBoth(data.until)[1] + '): ' +
          fmtCount(t.calls) + ' calls, ' + fmtCount(tok) + ' tokens (input ' +
          fmtCount(t.prompt_tokens) + ', output ' + fmtCount(t.completion_tokens) +
          ', of it reasoning ' + fmtCount(t.reasoning_tokens) + '), ' +
          Math.round(t.model_seconds || 0) + ' model seconds.');
      var cloud = data.cloud || {};
      if (cloudEl) {
        cloudEl.hidden = !cloud.show;
        if (cloud.show) {
          setI18n(cloudEl,
            'Cloudové AI' + (cloud.enabled ? '' : ' (vypnuté)') + ': ' + (cloud.calls || 0) +
              ' volaní, ' + fmtCount((cloud.input_tokens || 0) + (cloud.output_tokens || 0)) +
              ' tokenov, $' + Number(cloud.cost_usd || 0).toFixed(2) + '.',
            'Cloud AI' + (cloud.enabled ? '' : ' (off)') + ': ' + (cloud.calls || 0) +
              ' calls, ' + fmtCount((cloud.input_tokens || 0) + (cloud.output_tokens || 0)) +
              ' tokens, $' + Number(cloud.cost_usd || 0).toFixed(2) + '.');
        }
      }
      renderLlmUsageChart(chart, data);
      clearEl(tables);
      if (!t.calls) return;  // the chart already says that there are no calls
      renderLlmUsageTable(tables, data.by_model || [], 'model_alias', 'model', ['Model', 'Model']);
      renderLlmUsageTable(tables, data.by_caller || [], 'caller_code', 'caller', ['Úloha', 'Job']);
      renderLlmUsageTable(tables, data.by_patient || [], null, 'patient', ['Pacient', 'Patient']);
    }

    function renderLlmUsageChart(chart, data) {
      clearEl(chart);
      var s = data.series || {};
      var keys = s.keys || [];
      var days = s.days || [];
      var tokens = s.tokens || {};
      if (!keys.length) {
        var none = document.createElement('p');
        none.className = 'curated-ops-meta';
        setI18n(none, 'V tomto období žiadne volania.', 'No calls in this period.');
        chart.appendChild(none);
        return;
      }
      var max = 1;
      days.forEach(function (d, i) {
        var sum = 0;
        keys.forEach(function (k) { sum += (tokens[k] || [])[i] || 0; });
        if (sum > max) max = sum;
      });
      var bars = document.createElement('div');
      bars.className = 'llm-usage-bars';
      bars.setAttribute('aria-hidden', 'true');
      days.forEach(function (d, i) {
        var col = document.createElement('div');
        col.className = 'llm-usage-day';
        var sum = 0;
        var parts = [];
        keys.forEach(function (k, j) {
          var v = (tokens[k] || [])[i] || 0;
          if (!v) return;
          sum += v;
          var seg = document.createElement('span');
          seg.className = 'llm-usage-seg ' + LLM_SERIES_CLASSES[j % LLM_SERIES_CLASSES.length];
          seg.style.height = (v / max * 100) + '%';
          col.appendChild(seg);
          var l = llmKeyLabel(data.group, k);
          parts.push((dashLang === 'en' ? l[1] : l[0]) + ' ' + fmtCount(v));
        });
        col.title = d + ': ' + fmtCount(sum) + (parts.length ? ' (' + parts.join(', ') + ')' : '');
        bars.appendChild(col);
      });
      chart.appendChild(bars);
      var legend = document.createElement('div');
      legend.className = 'llm-usage-legend';
      keys.forEach(function (k, j) {
        var item = document.createElement('span');
        item.className = 'llm-usage-legend-item';
        var sw = document.createElement('span');
        sw.className = 'llm-usage-swatch ' + LLM_SERIES_CLASSES[j % LLM_SERIES_CLASSES.length];
        sw.setAttribute('aria-hidden', 'true');
        item.appendChild(sw);
        var l = llmKeyLabel(data.group, k);
        var text = document.createElement('span');
        setI18n(text, l[0], l[1]);
        item.appendChild(text);
        legend.appendChild(item);
      });
      var axis = document.createElement('span');
      axis.className = 'curated-ops-meta';
      setI18n(axis, 'Tokeny za deň (vstup + výstup).', 'Tokens per day (input + output).');
      legend.appendChild(axis);
      chart.appendChild(legend);
    }

    function renderLlmUsageTable(parent, rows, keyField, group, title) {
      var head = document.createElement('h3');
      setI18n(head, title[0], title[1]);
      parent.appendChild(head);
      if (!rows.length) {
        var none = document.createElement('p');
        none.className = 'curated-ops-meta';
        setI18n(none, 'Žiadne údaje.', 'No data.');
        parent.appendChild(none);
        return;
      }
      var wrap = document.createElement('div');
      wrap.className = 'adoption-wrap';
      wrap.setAttribute('tabindex', '0');
      wrap.setAttribute('role', 'region');
      wrap.setAttribute('aria-label', title[dashLang === 'en' ? 1 : 0]);
      var table = document.createElement('table');
      table.className = 'adoption-table llm-usage-table';
      var tr = document.createElement('tr');
      [title, ['Volania', 'Calls'], ['Vstup', 'Input'], ['Výstup', 'Output'],
       ['Uvažovanie', 'Reasoning'], ['Sekundy modelu', 'Model seconds']].forEach(function (h) {
        var th = document.createElement('th');
        th.scope = 'col';
        setI18n(th, h[0], h[1]);
        tr.appendChild(th);
      });
      var thead = document.createElement('thead');
      thead.appendChild(tr);
      table.appendChild(thead);
      var tbody = document.createElement('tbody');
      rows.forEach(function (r) {
        var row = document.createElement('tr');
        var name = document.createElement('td');
        if (group === 'patient') {
          if (r.system) {
            var l = llmKeyLabel('patient', 'system');
            setI18n(name, l[0], l[1]);
          } else {
            var nm = document.createElement('div');
            nm.className = 'adoption-name';
            nm.textContent = r.display_name || r.slug || '–';
            name.appendChild(nm);
            var meta = document.createElement('div');
            meta.className = 'curated-ops-meta';
            meta.textContent = r.slug || '';
            name.appendChild(meta);
          }
        } else {
          var lk = llmKeyLabel(group, r[keyField]);
          setI18n(name, lk[0], lk[1]);
          if (group === 'caller') name.title = r[keyField];
        }
        row.appendChild(name);
        [r.calls, r.prompt_tokens, r.completion_tokens, r.reasoning_tokens].forEach(function (v) {
          var td = document.createElement('td');
          td.className = 'num';
          td.textContent = fmtCount(v);
          row.appendChild(td);
        });
        var sec = document.createElement('td');
        sec.className = 'num';
        sec.textContent = String(Math.round(r.model_seconds || 0));
        row.appendChild(sec);
        tbody.appendChild(row);
      });
      table.appendChild(tbody);
      wrap.appendChild(table);
      parent.appendChild(wrap);
    }

    // ── Event Listeners ──────────────────────────────────────────────────

    document.querySelectorAll('.sort-btn').forEach(function(btn) {
      btn.addEventListener('click', function() {
        var col = btn.dataset.sort;
        // the same column flips; a new one opens dates newest first, text A to Z
        setSort(col, sortCol === col ? !sortAsc : defaultSortAsc(col));
      });
    });

    // Escape or a click on the backdrop closes the quick look and the Connect-AI
    // dialog (they hold nothing a person could lose). The patient wizard stays
    // open on purpose.
    document.addEventListener('keydown', function(e) {
      if (e.key !== 'Escape') return;
      if (quickLook.id !== null) { closeQuickLook(); return; }
      if (closeRowMenus(true)) return;
      if (openDialogId === 'share-overlay') { hideShareModal(); return; }
      if (openDialogId === 'bug-overlay') { closeBugReport(); return; }
      if (openDialogId === 'assistant-link-overlay') { closeAssistantLink(); return; }
      if (openDialogId) return;
      var menu = document.getElementById('account-menu');
      if (menu && !menu.hidden) {
        setAccountMenu(false);
        document.getElementById('account-btn').focus();
      }
    });
    document.getElementById('assistant-link-overlay').addEventListener('click', function(e) {
      if (e.target === this) closeAssistantLink();
    });
    document.getElementById('share-overlay').addEventListener('click', function(e) {
      if (e.target === this) hideShareModal();
    });

    /* ── Report a problem: the support e-mail address, no form (#1686) ── */
    var bugOverlay = document.getElementById('bug-overlay');  // absent in the demo
    function openBugReport() {
      if (!bugOverlay) return;
      openDialog('bug-overlay');
      document.getElementById('bug-mail').focus();
    }
    function closeBugReport() { if (bugOverlay) closeDialog('bug-overlay'); }
    if (bugOverlay) bugOverlay.addEventListener('click', function(e) { if (e.target === bugOverlay) closeBugReport(); });

