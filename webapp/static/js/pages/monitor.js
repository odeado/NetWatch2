(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var estado = { equipos: [], eventos: [], ciclo: 0, timer: null, pausado: false, sonido: true, ultimoEv: 0, primero: true, falla: false };
  var filtros = { on: 'todas', off: 'apagadas', ev: 'todo', subred: '' };
  var elegidas = {};   // id -> true (apagadas marcadas para encender)

  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); }
  function norm(s) { return String(s || '').toLowerCase(); }
  function hace(iso) {
    if (!iso) return '';
    var t = new Date(iso).getTime(); if (isNaN(t)) return '';
    var s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 60) return 'segundos';
    var m = Math.round(s / 60); if (m < 60) return m + ' min';
    var h = Math.round(m / 60); if (h < 24) return h + ' h';
    return Math.round(h / 24) + ' d';
  }
  function nombre(e) { return e.hostname || e.responsable || e.ip || ('#' + e.id); }
  function visibles() {
    return estado.equipos.filter(function (e) {
      return e.estado_deteccion !== 'descartado' && (!filtros.subred || e.subred === filtros.subred);
    });
  }
  function coincide(e, q) {
    if (!q) return true;
    return norm([e.hostname, e.ip, e.responsable, e.sucursal, e.departamento, e.ciudad, e.marca, e.modelo].join(' ')).indexOf(norm(q)) >= 0;
  }
  function fila(e, color, derecha, extra, check) {
    var sub = [e.ip, e.sucursal || e.departamento].filter(Boolean).join(' · ');
    return '<div class="fila">' +
      (check ? '<input type="checkbox" class="chk" data-id="' + e.id + '"' + (elegidas[e.id] ? ' checked' : '') + '>' : '') +
      '<i class="dot" style="background:' + color + '"></i>' +
      '<a class="n" href="/equipo/' + e.id + '" title="Abrir ficha"><b>' + esc(nombre(e)) + '</b><span>' + esc(sub) + '</span></a>' +
      (extra || '') + (derecha || '') + '</div>';
  }

  function pintarEncendidas() {
    var q = $('q-on').value;
    var lista = visibles().filter(function (e) { return e.en_linea && !e.sin_datos && coincide(e, q); });
    if (filtros.on === 'agente') lista = lista.filter(function (e) { return e.tickets_abiertos > 0; });
    if (filtros.on === 'critico') lista = lista.filter(function (e) { return e.critico; });
    lista.sort(function (a, b) { return norm(nombre(a)).localeCompare(norm(nombre(b))); });
    $('c-on').textContent = lista.length;
    $('l-on').innerHTML = lista.length ? lista.map(function (e) {
      var extra = (e.tickets_abiertos ? '<span class="pill p-a" title="Tickets abiertos">' + e.tickets_abiertos + ' ticket(s)</span>' : '') +
                  (e.critico ? '<span class="pill p-r">crítico</span>' : '');
      return fila(e, 'var(--grn)', '<span class="pill p-g" title="Encendida hace">' + esc(hace(e.desde)) + '</span>', extra);
    }).join('') : '<div class="vacio">Sin equipos encendidos con este filtro.</div>';
  }

  function pintarApagadas() {
    var q = $('q-off').value, sd = filtros.off === 'sindatos';
    var lista = visibles().filter(function (e) {
      return (sd ? e.sin_datos : (!e.en_linea && !e.sin_datos)) && coincide(e, q);
    });
    lista.sort(function (a, b) { return String(b.desde || '').localeCompare(String(a.desde || '')); });
    $('c-off').textContent = visibles().filter(function (e) { return !e.en_linea && !e.sin_datos; }).length;
    $('l-off').innerHTML = lista.length ? lista.map(function (e) {
      if (sd) return fila(e, 'var(--amb)', '<span class="pill p-a">sin monitoreo</span>');
      var sinMac = !/^([0-9a-f]{2}[:-]?){5}[0-9a-f]{2}$/i.test(e.mac || '');
      return fila(e, 'var(--red)', '<span class="pill p-r" title="Apagada hace">' + esc(hace(e.desde)) + '</span>',
        sinMac ? '<span class="pill p-a" title="Falta la MAC en la ficha">sin MAC</span>' : '', !sd);
    }).join('') : '<div class="vacio">' + (sd ? 'Ningún equipo sin monitoreo.' : 'No hay equipos apagados.') + '</div>';
    $('sel-todas').parentNode.style.visibility = sd ? 'hidden' : 'visible';
    actualizarBotonEncender();
  }

  var ETQ = { online: ['volvió a línea', 'var(--grn)'], offline: ['se cayó o apagó', 'var(--red)'], nuevo: ['equipo nuevo detectado', 'var(--blu)'], reinicio: ['se reinició', 'var(--amb)'] };
  function pintarEventos() {
    var q = norm($('q-ev').value);
    var lista = estado.eventos.filter(function (v) {
      if (filtros.ev !== 'todo' && v.tipo !== filtros.ev) return false;
      if (filtros.subred && v.subred !== filtros.subred) return false;
      return !q || norm((v.hostname || '') + ' ' + (v.ip || '')).indexOf(q) >= 0;
    });
    $('c-ev').textContent = lista.length;
    $('l-ev').innerHTML = lista.length ? lista.map(function (v) {
      var t = ETQ[v.tipo] || [v.tipo, 'var(--mut)'];
      return '<div class="fila ev"><i class="dot" style="background:' + t[1] + '"></i><a class="n" href="/equipo/' + v.equipo_id + '"><b>' +
        esc(v.hostname || v.ip) + ' ' + esc(t[0]) + '</b><span>' + esc(v.ip) + ' · hace ' + esc(hace(v.ts)) + '</span></a></div>';
    }).join('') : '<div class="vacio">Sin cambios recientes.</div>';
  }

  function pintarKpis(ms) {
    var v = visibles();
    $('k-on').textContent = v.filter(function (e) { return e.en_linea && !e.sin_datos; }).length + ' / ' + v.length;
    $('k-off').textContent = v.filter(function (e) { return !e.en_linea && !e.sin_datos; }).length;
    $('k-sd').textContent = v.filter(function (e) { return e.sin_datos; }).length;
    $('k-hora').textContent = new Date().toLocaleTimeString('es-CL', { hour12: false });
    $('k-ciclo').textContent = 'Ciclo #' + estado.ciclo + (ms != null ? ' • ' + (ms / 1000).toFixed(2) + 's' : '');
  }
  function pintarSubredes() {
    var sel = $('f-subred'), actual = sel.value;
    var set = {}; estado.equipos.forEach(function (e) { if (e.subred && e.estado_deteccion !== 'descartado') set[e.subred] = true; });
    var claves = Object.keys(set).sort();
    if (sel.options.length - 1 === claves.length) return;
    sel.innerHTML = '<option value="">Todas las subredes</option>' + claves.map(function (s) { return '<option>' + esc(s) + '</option>'; }).join('');
    sel.value = actual;
  }
  function pintarTodo(ms) { pintarSubredes(); pintarKpis(ms); pintarEncendidas(); pintarApagadas(); pintarEventos(); }

  function pitar() {
    if (!estado.sonido) return;
    try {
      var C = window.AudioContext || window.webkitAudioContext, c = new C(), o = c.createOscillator(), g = c.createGain();
      o.type = 'sine'; o.frequency.value = 660; g.gain.value = 0.08; o.connect(g); g.connect(c.destination);
      o.start(); setTimeout(function () { o.stop(); c.close(); }, 250);
    } catch (e) {}
  }
  function estadoLive(clase, texto) { var l = $('live'); l.className = 'live ' + clase; $('live-t').textContent = texto; }

  function ciclo() {
    var t0 = performance.now();
    return fetch('/api/estado', { cache: 'no-store' }).then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); }).then(function (j) {
      estado.ciclo++; estado.falla = false;
      estado.equipos = j.equipos || []; estado.eventos = j.eventos || [];
      var maxId = estado.eventos.reduce(function (m, v) { return Math.max(m, v.id || 0); }, 0);
      if (!estado.primero) {
        var cae = estado.eventos.some(function (v) { return v.id > estado.ultimoEv && v.tipo === 'offline'; });
        if (cae) pitar();
      }
      estado.ultimoEv = Math.max(estado.ultimoEv, maxId); estado.primero = false;
      pintarTodo(performance.now() - t0);
      estadoLive(estado.pausado ? 'pausa' : '', estado.pausado ? 'Detenido' : 'Guardián en vivo');
    }).catch(function () { estado.falla = true; estadoLive('off', 'Sin conexión con el servidor'); });
  }
  function programar() {
    clearInterval(estado.timer);
    if (!estado.pausado) estado.timer = setInterval(ciclo, parseInt($('intervalo').value, 10));
  }

  function chips(id, clave) {
    $(id).addEventListener('click', function (ev) {
      var c = ev.target.closest('.chip'); if (!c) return;
      filtros[clave] = c.dataset.v;
      Array.prototype.forEach.call($(id).children, function (x) { x.classList.toggle('on', x === c); });
      pintarTodo();
    });
  }
  chips('chips-on', 'on'); chips('chips-off', 'off'); chips('chips-ev', 'ev');
  ['q-on', 'q-off', 'q-ev'].forEach(function (id) { $(id).addEventListener('input', function () { pintarTodo(); }); });
  $('f-subred').addEventListener('change', function () { filtros.subred = this.value; pintarTodo(); });
  $('intervalo').addEventListener('change', programar);
  $('b-ahora').addEventListener('click', ciclo);
  $('b-detener').addEventListener('click', function () { estado.pausado = true; $('b-detener').disabled = true; $('b-iniciar').disabled = false; programar(); estadoLive('pausa', 'Detenido'); });
  $('b-iniciar').addEventListener('click', function () { estado.pausado = false; $('b-iniciar').disabled = true; $('b-detener').disabled = false; programar(); ciclo(); });
  $('b-sonido').addEventListener('click', function () { estado.sonido = !estado.sonido; this.textContent = 'Sonido: ' + (estado.sonido ? 'On' : 'Off'); if (estado.sonido) pitar(); });

  function actualizarBotonEncender() {
    var n = Object.keys(elegidas).length;
    $('b-encender').disabled = n === 0;
    $('b-encender').textContent = n ? 'Encender ' + n + ' seleccionada(s) (Wake-on-LAN)' : 'Encender seleccionadas (Wake-on-LAN)';
  }
  $('l-off').addEventListener('change', function (ev) {
    var c = ev.target.closest('.chk'); if (!c) return;
    if (c.checked) elegidas[c.dataset.id] = true; else delete elegidas[c.dataset.id];
    actualizarBotonEncender();
  });
  $('sel-todas').addEventListener('change', function () {
    var on = this.checked;
    Array.prototype.forEach.call($('l-off').querySelectorAll('.chk'), function (c) { c.checked = on; if (on) elegidas[c.dataset.id] = true; else delete elegidas[c.dataset.id]; });
    actualizarBotonEncender();
  });
  $('b-encender').addEventListener('click', function () {
    var ids = Object.keys(elegidas); if (!ids.length) return;
    if (!confirm('Encender ' + ids.length + ' equipo(s) por Wake-on-LAN? Cada uno necesita otra PC encendida con el agente 1.5.0 en su misma red y la MAC en su ficha.')) return;
    var caja = $('msg-wol'); caja.textContent = 'Enviando la orden...';
    netwatchEncenderEquipos(ids, function (lineas) { caja.textContent = lineas.join('\n'); });
    elegidas = {}; actualizarBotonEncender();
  });

  ciclo(); programar();
  setInterval(function () { if (!estado.falla && estado.equipos.length) { pintarEncendidas(); pintarApagadas(); pintarEventos(); } }, 30000);
})();
