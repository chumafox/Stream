/* ============================================================
   WebAUM STREAM LOG MODULE (added 2026-11-26, Jenya's request) —
   do not edit by hand.
   1) LOGGING: samples the whole audio path once a second —
      engine, master output, per-channel meter levels / mute /
      fader, backing playlist state, translator state — and posts
      batches to the local agent bridge (POST /api/log), which
      appends them to ~/webaum/logs/stream-YYYY-MM-DD.jsonl.
      Event lines are written on every discrete state change.
   2) ON-AIR INDICATOR: a lamp by the master output —
      green «В ЭФИР • ИДЁТ СИГНАЛ» while the master meter is hot,
      amber «ЭФИР: НЕТ СИГНАЛА» when the engine runs but the mix
      is silent, grey when the engine is off or meter data is
      stale (hidden tab freezes the meter drawing).
   Sampling is read-only: it never clicks or changes anything.
   ============================================================ */
(function () {
  'use strict';
  if (window.__webaumStreamLog) return;

  var BRIDGE = 'http://127.0.0.1:8091';
  var TAB = 't' + Math.floor(Math.random() * 1e9).toString(36);
  var HOT = 0.03;               // master meter fill above this = signal
  var buffer = [];
  var tickN = 0;
  var lastHotAt = 0;
  var prevSig = '';
  var win = null;               // rolling peaks for the 5 s tick line
  var indEl = null;
  var lastMeterSig = '';
  var staleSince = 0;

  function nowIso() { return new Date().toISOString(); }

  function meterLevel(canvas) {
    if (!canvas) return 0;
    try {
      var ctx = canvas.getContext('2d');
      var w = canvas.width, h = canvas.height;
      if (!w || !h) return 0;
      var img = ctx.getImageData(0, 0, w, h).data;
      for (var y = 0; y < h; y++) {
        for (var x = 0; x < w; x++) {
          var i = (y * w + x) * 4;
          if (img[i + 1] > 80 || img[i] > 120) {
            return Math.round((1 - y / h) * 1000) / 1000;
          }
        }
      }
      return 0;
    } catch (e) { return 0; }
  }

  function engineOn() {
    var btns = document.querySelectorAll('button');
    for (var i = 0; i < btns.length; i++) {
      var t = btns[i].textContent || '';
      if (t.indexOf('Звук активен') >= 0) return true;
      if (t.indexOf('Включить звук') >= 0) return false;
    }
    return null;
  }

  function masterLabel() {
    var sel = document.getElementById('masterOutputSelect');
    if (!sel || !sel.options || sel.selectedIndex < 0) return '';
    return sel.options[sel.selectedIndex].textContent || '';
  }

  function sample() {
    var s = {
      ts: nowIso(), tab: TAB,
      engine: engineOn(),
      master: masterLabel(),
      masterLvl: meterLevel(document.getElementById('masterMeterCanvas')),
      cueLvl: meterLevel(document.getElementById('cueMeterCanvas')),
      channels: [],
      tr: null, bk: null
    };
    var strips = document.querySelectorAll('#channelsRack .channel-strip');
    for (var i = 0; i < strips.length; i++) {
      var strip = strips[i];
      var nameEl = strip.querySelector('input[data-action="rename-ch"]');
      var chId = nameEl ? nameEl.getAttribute('data-ch') : '';
      var muteBtn = strip.querySelector('button[data-action="toggle-mute"]');
      var dbText = '';
      var spans = strip.querySelectorAll('div,span');
      for (var j = 0; j < spans.length; j++) {
        var tx = spans[j].textContent || '';
        if (/^-?\d+(\.\d+)?\s*дБ$/.test(tx.trim()) && spans[j].children.length === 0) { dbText = tx.trim(); break; }
      }
      s.channels.push({
        name: nameEl ? nameEl.value : '',
        lvl: meterLevel(document.getElementById('meter_' + chId)),
        mute: muteBtn ? muteBtn.className.indexOf('bg-rose-500') >= 0 : null,
        fader: dbText
      });
    }
    try {
      if (window.__webaumTranslator) s.tr = window.__webaumTranslator.state();
    } catch (e) {}
    try {
      if (window.__webaumBacking) s.bk = window.__webaumBacking.state();
    } catch (e) {}
    // Meter staleness: a hidden tab stops the app's meter animation,
    // so identical readings for >10 s mean "no fresh data".
    var msig = s.masterLvl + '|' + s.cueLvl + '|' + s.channels.map(function (c) { return c.lvl; }).join(',');
    if (msig === lastMeterSig) {
      if (!staleSince) staleSince = Date.now();
    } else {
      lastMeterSig = msig;
      staleSince = 0;
    }
    s.meterStale = staleSince && (Date.now() - staleSince > 10000);
    if (s.engine && Math.max(s.masterLvl, s.cueLvl) > HOT) lastHotAt = Date.now();
    s.onAir = !!(s.engine && (Date.now() - lastHotAt < 3000) && !s.meterStale);
    return s;
  }

  function signature(s) {
    var bk = '';
    if (s.bk) {
      for (var k in s.bk) bk += k + ':' + s.bk[k].playing + '/' + s.bk[k].current + ';';
    }
    return [s.engine, s.master,
      s.channels.map(function (c) { return c.name + '=' + c.mute; }).join(','),
      s.tr ? s.tr.state : '-', bk].join('|');
  }

  function flush() {
    if (!buffer.length) return;
    var lines = buffer;
    buffer = [];
    try {
      fetch(BRIDGE + '/api/log', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Agent-Token': window.WEBAUM_AGENT_TOKEN || '' },
        body: JSON.stringify({ lines: lines })
      }).catch(function () {
        // Bridge unreachable: keep a bounded backlog for the next try.
        buffer = lines.concat(buffer).slice(-300);
      });
    } catch (e) {
      buffer = lines.concat(buffer).slice(-300);
    }
  }

  function ensureIndicator() {
    if (indEl && indEl.isConnected) return;
    var anchor = document.getElementById('webaum-headphones-box') ||
                 document.getElementById('masterOutputSelect');
    if (!anchor || !anchor.parentElement) return;
    var box = document.createElement('div');
    box.id = 'webaum-stream-ind';
    box.style.cssText = 'display:flex;align-items:center;gap:6px;margin-top:6px;padding:5px 6px;border-radius:6px;background:#141a22;border:1px solid #2a3342;';
    box.innerHTML = '<span class="wb-si-dot" style="width:11px;height:11px;flex:none;border-radius:50%;background:#3a4353;"></span>' +
      '<span class="wb-si-text" style="font-size:11px;font-weight:800;letter-spacing:.02em;color:#8fa3bd;">ЭФИР: …</span>';
    anchor.parentElement.insertBefore(box, anchor.nextSibling);
    indEl = box;
  }

  function renderIndicator(s) {
    ensureIndicator();
    if (!indEl) return;
    var dot = indEl.querySelector('.wb-si-dot');
    var txt = indEl.querySelector('.wb-si-text');
    var mode, label, color, dotBg, glow, bg, bd;
    if (s.engine === false) {
      mode = 'off'; label = 'ЭФИР: ДВИЖОК ВЫКЛЮЧЕН'; color = '#8fa3bd'; dotBg = '#3a4353'; glow = 'none'; bg = '#141a22'; bd = '#2a3342';
    } else if (s.engine === null) {
      mode = 'unknown'; label = 'ЭФИР: НЕТ ДАННЫХ'; color = '#8fa3bd'; dotBg = '#3a4353'; glow = 'none'; bg = '#141a22'; bd = '#2a3342';
    } else if (s.meterStale) {
      mode = 'stale'; label = 'ЭФИР: ВКЛАДКА В ФОНЕ'; color = '#9db4d0'; dotBg = '#5b7ba6'; glow = 'none'; bg = '#131a26'; bd = '#33507a';
    } else if (s.onAir) {
      mode = 'onair'; label = 'В ЭФИР • ИДЁТ СИГНАЛ'; color = '#4ade80'; dotBg = '#2ee06f'; glow = '0 0 9px rgba(46,224,111,.95)'; bg = '#0d2b18'; bd = '#2ee06f';
    } else {
      mode = 'silent'; label = 'ЭФИР: НЕТ СИГНАЛА'; color = '#ffd76a'; dotBg = '#ffc627'; glow = '0 0 7px rgba(255,198,39,.8)'; bg = '#2b2307'; bd = '#c9a227';
    }
    indEl.style.background = bg;
    indEl.style.borderColor = bd;
    if (dot) { dot.style.background = dotBg; dot.style.boxShadow = glow; }
    if (txt) { txt.textContent = label; txt.style.color = color; }
    indEl.setAttribute('data-mode', mode);
  }

  function tick() {
    var s;
    try { s = sample(); } catch (e) { return; }
    renderIndicator(s);
    var sig = signature(s);
    if (prevSig && sig !== prevSig) {
      buffer.push({ ts: s.ts, tab: TAB, type: 'event', sig: sig, prev: prevSig });
      flush();
    }
    prevSig = sig;
    // Rolling peaks -> one compact tick line every 5 samples.
    if (!win) win = { master: 0, cue: 0, ch: {}, n: 0 };
    win.master = Math.max(win.master, s.masterLvl);
    win.cue = Math.max(win.cue, s.cueLvl);
    s.channels.forEach(function (c, i) { win.ch[i] = Math.max(win.ch[i] || 0, c.lvl); });
    win.n++;
    tickN++;
    if (tickN % 5 === 0) {
      buffer.push({
        ts: s.ts, tab: TAB, type: 'tick',
        engine: s.engine, master: s.master, onAir: s.onAir,
        meterStale: !!s.meterStale,
        masterPeak: win.master, cuePeak: win.cue,
        channels: s.channels.map(function (c, i) {
          return { name: c.name, peak: win.ch[i] || 0, mute: c.mute, fader: c.fader };
        }),
        tr: s.tr ? { state: s.tr.state, micMuted: s.tr.micMuted, bufferedMs: s.tr.bufferedMs } : null,
        bk: s.bk
      });
      win = null;
      flush();
    }
  }

  window.__webaumStreamLog = {
    version: 1,
    tab: TAB,
    state: function () {
      return { buffered: buffer.length, indicator: indEl ? indEl.getAttribute('data-mode') : null };
    }
  };

  buffer.push({ ts: nowIso(), tab: TAB, type: 'start',
    translator: window.__webaumTranslator ? window.__webaumTranslator.version : null,
    backing: window.__webaumBacking ? window.__webaumBacking.version : null,
    headphones: window.__webaumHeadphones ? window.__webaumHeadphones.version : null });
  flush();
  setInterval(tick, 1000);
})();
