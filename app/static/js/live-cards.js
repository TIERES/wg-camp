// Cards de partidas ao vivo (app/live.py): cada [data-live-src] recarrega os
// cards a cada poucos segundos. A seção [data-live-section] que o contém
// some quando não há nenhum (na página /ao-vivo, mostra o aviso [data-live-empty]).
(function () {
  var EVERY = 10000;
  var SWEEP = 2400;  // um ciclo do risco embaixo do tempo (site.css, live-sweep)
  // Todos os riscos na mesma fase, tirada do relógio: o card novo continua de onde o antigo estava.
  function phase(root) {
    var delay = -((Date.now() % SWEEP) / 1000) + 's';
    root.querySelectorAll('.live-clock.on').forEach(function (el) { el.style.setProperty('--live-phase', delay); });
  }
  phase(document);
  // Nome do time e nick que não cabem na coluna do card (celular): a fonte diminui até a
  // palavra mais longa caber inteira, até 70% do tamanho, em vez de quebrar no meio
  // ("MOROCC/O"). Abaixo disso, o nome do time quebra (overflow-wrap:anywhere do site.css)
  // e o nick, numa linha só, termina em "…" (site.css .live-player small).
  var MIN_SCALE = 0.7;
  // Os nicks de um lado (2 x 2: dois), todos no mesmo tamanho: o que o mais longo precisa
  // para caber ao lado da foto (time não identificado: .live-nick, sozinho na linha).
  function fitNicks(team, room) {
    var nicks = Array.prototype.slice.call(team.querySelectorAll('.live-player small, .live-player .live-nick'));
    if (!nicks.length) return;
    nicks.forEach(function (el) { el.style.fontSize = ''; });
    var base = parseFloat(getComputedStyle(nicks[0]).fontSize), size = base;
    // Quanto cabe para o nick: a coluna menos a foto e o espaço entre elas (foto em cima
    // do nick, no popup de resultado: a coluna inteira). 1px de folga do arredondamento.
    function avail(el) {
      var row = el.parentNode, css = getComputedStyle(row), other = 0;
      if (css.flexDirection.indexOf('column') === 0) return room - 1;
      Array.prototype.forEach.call(row.children, function (c) {
        if (c !== el) other += c.getBoundingClientRect().width + (parseFloat(css.columnGap) || 0);
      });
      return room - other - 1;
    }
    for (var i = 0; i < 12 && size > base * MIN_SCALE; i++) {
      var need = size;
      nicks.forEach(function (el) {
        var w = el.scrollWidth, a = avail(el);  // scrollWidth: o nick inteiro, mesmo cortado
        if (w > a) need = Math.min(need, size * Math.min(0.97, a / w));
      });
      if (need >= size) break;
      size = Math.max(base * MIN_SCALE, need);
      nicks.forEach(function (el) { el.style.fontSize = size + 'px'; });
    }
  }
  function fitTeam(team) {
    var room = team.getBoundingClientRect().width;
    if (!room) return;  // card escondido: o ResizeObserver chama de novo quando aparecer
    fitNicks(team, room);
    team.querySelectorAll('strong:not(.live-nick)').forEach(function (el) {
      el.style.fontSize = '';
      el.style.overflowWrap = 'normal';
      el.style.width = 'min-content';  // a largura da palavra mais longa
      var base = parseFloat(getComputedStyle(el).fontSize), size = base, w;
      // 1px de folga: com a palavra na largura exata da coluna, o arredondamento já quebra.
      for (var i = 0; i < 12 && (w = el.getBoundingClientRect().width) > room - 1 && size > base * MIN_SCALE; i++) {
        size = Math.max(base * MIN_SCALE, size * Math.min(0.97, (room - 1) / w));
        el.style.fontSize = size + 'px';
      }
      el.style.overflowWrap = '';
      el.style.width = '';
    });
  }
  // Refaz quando a coluna muda de largura (girar o celular, card que aparece no carrossel).
  // Só pela largura (a altura muda com a própria fonte) e fora do callback (requestAnimationFrame),
  // para não virar laço do ResizeObserver.
  function watchTeams(box) {
    var teams = box.querySelectorAll('.live-team');
    if (!window.ResizeObserver) { teams.forEach(fitTeam); return null; }
    var ro = new ResizeObserver(function (entries) {
      var changed = [];
      entries.forEach(function (e) {
        if (e.contentRect.width !== e.target._fitWidth) { e.target._fitWidth = e.contentRect.width; changed.push(e.target); }
      });
      if (changed.length) requestAnimationFrame(function () { changed.forEach(fitTeam); });
    });
    teams.forEach(function (t) { ro.observe(t); });
    return ro;
  }
  // Encerrada com as estatísticas: Gols/Estatísticas (site.css .live-faces). A escolha
  // de cada partida fica guardada aqui: os cards recarregam a cada EVERY e voltam nela,
  // sem a animação.
  var shown = {};
  function showFace(faces, back, animate) {
    if (!animate) faces.classList.add('instant');
    faces.classList.toggle('flipped', back);
    Array.prototype.forEach.call(faces.children, function (face) {
      face.inert = face.classList.contains('back') !== back;
    });
    faces.parentNode.querySelectorAll('.live-toggle button').forEach(function (b) {
      b.setAttribute('aria-pressed', String((b.dataset.face === '1') === back));
    });
    if (!animate) { void faces.offsetWidth; faces.classList.remove('instant'); }
  }
  function restoreFaces(root) {
    root.querySelectorAll('[data-live-faces]').forEach(function (faces) {
      if (shown[faces.dataset.liveFaces]) showFace(faces, true, false);
    });
  }
  // Disputa de pênaltis (live/_card.html [data-live-pk]): na recarga, a bola que mudou
  // desde a anterior (a cobrança que acabou de sair: branca -> verde/vermelha) ganha o
  // pk-new do site.css, que a faz crescer e voltar.
  function kicks(root) {
    var seen = {};
    root.querySelectorAll('[data-live-pk]').forEach(function (pk) {
      seen[pk.dataset.livePk] = Array.prototype.map.call(pk.querySelectorAll('.live-pk-side'), function (side) {
        return Array.prototype.map.call(side.children, function (ball) { return ball.getAttribute('class'); });
      });
    });
    return seen;
  }
  function markKicks(root, before) {
    root.querySelectorAll('[data-live-pk]').forEach(function (pk) {
      var old = before[pk.dataset.livePk];
      if (!old) return;  // card novo na página: nada a destacar
      pk.querySelectorAll('.live-pk-side').forEach(function (side, s) {
        Array.prototype.forEach.call(side.children, function (ball, i) {
          if (!/\btodo\b/.test(ball.getAttribute('class')) && (old[s] || [])[i] !== ball.getAttribute('class')) {
            ball.classList.add('pk-new');
          }
        });
      });
    });
  }
  document.addEventListener('click', function (e) {
    var button = e.target.closest('.live-toggle button');
    if (!button) return;
    var faces = button.closest('.live-detail').querySelector('[data-live-faces]');
    var back = button.dataset.face === '1';
    shown[faces.dataset.liveFaces] = back;
    showFace(faces, back, true);
  });
  document.querySelectorAll('[data-live-src]').forEach(function (box) {
    var section = box.closest('[data-live-section]');
    var empty = section && section.querySelector('[data-live-empty]');
    var watcher = watchTeams(box);
    function show(html) {
      var x = box.scrollLeft;  // no carrossel (_carousel.html), continua no mesmo card
      if (watcher) watcher.disconnect();  // os cards antigos saem da página
      var before = kicks(box);
      box.innerHTML = html;
      markKicks(box, before);
      restoreFaces(box);
      watcher = watchTeams(box);
      box.scrollLeft = x;
      phase(box);
      var any = box.children.length > 0;
      if (empty) empty.hidden = any;
      else if (section) section.hidden = !any;
    }
    var asked = 0;
    function load() {
      // Janela aberta num card (o "Excluir" - live/_delete.html): recarregar a apagaria.
      if (box.querySelector('dialog[open]')) return;
      var turn = ++asked;  // só vale a resposta do último pedido
      fetch(box.dataset.liveSrc, { credentials: 'same-origin' })
        .then(function (r) { return r.ok ? r.text() : null; })
        .then(function (html) { if (html !== null && turn === asked) show(html.trim()); })
        .catch(function () {});
    }
    if (!empty) load();  // na inicial/campeonato os cards vêm só pelo fetch
    setInterval(load, EVERY);
    // Enviar às redes sociais (form[data-live-send] do card): sem sair da página - a
    // resposta vira toast e os cards recarregam onde estavam (live._redirect_back).
    box.addEventListener('submit', function (e) {
      var form = e.target.closest('form[data-live-send]');
      if (!form || !window.toast) return;
      e.preventDefault();
      var button = form.querySelector('button');
      if (button.disabled) return;
      var body = new FormData(form);
      button.disabled = true;
      fetch(form.action, { method: 'POST', body: body, credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } })
        .then(function (r) {
          if (!r.ok || r.redirected) throw new Error('resposta');
          return r.json();
        })
        .then(function (data) {
          data.messages.forEach(function (m) { window.toast(m[1], m[0]); });
          button.disabled = false;
          load();
        })
        .catch(function () {
          button.disabled = false;
          window.toast('Não deu para enviar agora: confira a conexão e se você ainda está conectado na sua conta.', 'error');
        });
    });
  });
})();
