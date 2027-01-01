/* Arrastar e soltar das abas Formação e Cobranças e estratégia, com o quadro de atributos
   que acompanha o ponteiro (como na tela de substituição do jogo) enquanto se segura um jogador.

   teamDrag(root, { can(item, alvo) -> true ou o motivo de não poder, drop(item, alvo, onde foi solto),
                    card(item, alvo) -> {ids, use, note, title, about} ou nada,
                    fits(item, alvo) -> se um combina com o outro, data, view })
   - view: só para ver (edições encerradas, ou o time de outra pessoa). O clique num data-hold abre os atributos dele.
   - Quem se arrasta tem data-drag; onde se solta, data-drop; data-hold só mostra o quadro ao segurar.
   - Mouse: pelo item inteiro. Toque: pela alça (data-grip), para a tela continuar rolando.
   - Cliques (ou Enter): o primeiro seleciona, o segundo abre a comparação dos dois, com Confirmar
     e Cancelar. O que não tem quadro (os botões do controle) vai direto. Esc desiste. */
var HOLD = 350;      // ms segurando até o quadro aparecer (menos que isso é um clique)
function teamDrag(root, how) {
  var drag = null, picked = null, moved = false, held = false, raf = 0;
  var card = document.createElement('div');
  card.className = 'te-card'; card.hidden = true; document.body.append(card);

  function cell(tag, text, className) {
    var node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function status(info) {
    var table = document.createElement('table'), top = table.createTHead().insertRow(), body = table.createTBody();
    var players = info.ids.map(function (id) { return how.data.players.find(function (p) { return p.id === id; }); });
    top.append(cell('th', ''));
    players.forEach(function (p) {
      var th = cell('th', p.name);
      th.prepend(teamCard(p.card)); th.append(cell('small', how.data.positions[p.position] + ' · W$ ' + p.price)); top.append(th);
    });
    [['Altura', function (p) { return p.height + ' cm'; }], ['Pé preferido', function (p) { return how.data.feet[p.foot]; }]].forEach(function (line) {
      var row = body.insertRow();
      row.className = 'body'; row.append(cell('th', line[0]));
      players.forEach(function (p) { row.append(cell('td', line[1](p))); });
    });
    how.data.skills.forEach(function (skill) {
      var row = body.insertRow();
      if (info.use && info.use.indexOf(skill[1]) >= 0) row.className = 'use';
      row.append(cell('th', skill[0]));
      players.forEach(function (p) {
        var v = p.skills[skill[1]] + how.data.base;
        row.append(cell('td', v, v >= 17 ? 'high' : ''));   // laranja a partir de 17, como no jogo
      });
    });
    return info.note ? [table, cell('p', info.note)] : [table];
  }
  // O quadro no meio da tela, com os botões embaixo. Clicar fora fecha.
  function panel(info, label, buttons) {
    var box = document.createElement('dialog'), bar = document.createElement('div');
    box.className = 'te-compare'; box.setAttribute('aria-label', label); bar.className = 'te-compare-bar';
    buttons.forEach(function (button) { button.type = 'button'; bar.append(button); });
    if (info.title) box.append(cell('h3', info.title), cell('p', info.about));
    box.append(...status(info), bar); document.body.append(box);
    box.addEventListener('click', function (e) { if (e.target === box) box.close(); });
    box.addEventListener('close', function () { box.remove(); });
    return box;
  }
  function look(item) {
    var done = cell('button', 'Fechar', 'secondary'), box = panel(how.card(item, null), 'Atributos do jogador', [done]);
    done.addEventListener('click', function () { box.close(); });
    box.showModal(); done.focus();
  }
  // A comparação antes da troca por cliques. answer: true ou o motivo de não poder.
  function compare(item, target, answer) {
    var info = how.card(item, target), yes = cell('button', 'Confirmar'), no = cell('button', 'Cancelar', 'secondary');
    if (answer !== true) info.note = answer;
    yes.disabled = answer !== true;
    var box = panel(info, info.title || 'Trocar os dois jogadores?', [no, yes]);
    item.classList.add('picked'); target.classList.add('picked');
    box.addEventListener('close', function () {
      item.classList.remove('picked'); target.classList.remove('picked'); pick(null);
      if (box.returnValue === 'sim') how.drop(item, target);
    });
    yes.addEventListener('click', function () { box.close('sim'); });
    no.addEventListener('click', function () { box.close(); });
    box.showModal(); (yes.disabled ? no : yes).focus();
  }
  var shown = '';
  function showCard(info, x, y, touch) {
    if (!info) { hideCard(); return; }
    var key = JSON.stringify(info);
    if (key !== shown) {
      shown = key;
      card.replaceChildren(...status(info));
    }
    card.hidden = false;
    var w = card.offsetWidth, h = card.offsetHeight, gap = 22;
    var left = x + gap + w > innerWidth ? x - gap - w : x + gap, up = y + gap + h > innerHeight || touch;
    var at = up ? y - gap - h : y + gap;
    if (left < 4) left = Math.max(4, Math.min(x - w / 2, innerWidth - w - 4));
    card.style.transform = 'translate(' + left + 'px,' + Math.max(4, Math.min(at, innerHeight - h - 4)) + 'px)';
  }
  function hideCard() { card.hidden = true; }

  function targetAt(x, y) {
    var el = document.elementFromPoint(x, y);
    el = el && el.closest('[data-drop]');
    return el && root.contains(el) ? el : null;
  }
  function clear() {
    root.querySelectorAll('.drop-over, .drop-no').forEach(function (el) { el.classList.remove('drop-over', 'drop-no'); });
  }
  function over() {
    var target = targetAt(drag.x, drag.y), answer = target && target !== drag.item ? how.can(drag.item, target) : null;
    clear();
    if (answer !== null) target.classList.add(answer === true ? 'drop-over' : 'drop-no');
    var info = how.card && how.card(drag.item, answer === null ? null : target);
    if (info && typeof answer === 'string') info.note = answer;
    showCard(info, drag.x, drag.y, drag.touch);
    return answer === true ? target : null;
  }
  function tick() {
    if (!drag || !drag.ghost) return;
    var edge = 60, y = drag.y;
    if (y < edge) scrollBy(0, -Math.ceil((edge - y) / 4));
    else if (y > innerHeight - edge) scrollBy(0, Math.ceil((y - innerHeight + edge) / 4));
    over();
    raf = requestAnimationFrame(tick);
  }
  function pick(item) {
    if (picked) picked.classList.remove('picked');
    picked = item;
    if (item) item.classList.add('picked');
  }
  function finish(target) {
    var item = drag.item;
    var ghost = drag.ghost, from = ghost.getBoundingClientRect();
    cancelAnimationFrame(raf);
    root.classList.remove('te-dragging');
    clear(); hideCard(); drag = null;
    moved = true; setTimeout(function () { moved = false; });     // o clique que vem depois de soltar não conta
    if (target) { ghost.remove(); item.classList.remove('dragging'); how.drop(item, target, from); return; }
    // Soltou fora: volta deslizando para o lugar de onde saiu.
    var home = item.getBoundingClientRect(), back = teamGlide(ghost, { left: 0, top: 0 }, { left: home.left - from.left, top: home.top - from.top });
    function done() { ghost.remove(); if (!drag || drag.item !== item) item.classList.remove('dragging'); }
    if (back) back.onfinish = back.oncancel = done; else done();
  }

  root.addEventListener('pointerdown', function (e) {
    var item = e.target.closest('[data-drag], [data-hold]'), still = item && !('drag' in item.dataset);
    if (!item || e.button || drag || e.target.closest('input, select')) return;
    held = false;
    if (!still && e.pointerType !== 'mouse' && !e.target.closest('[data-grip]')) return;
    drag = { item: item, still: still, id: e.pointerId, x0: e.clientX, y0: e.clientY, x: e.clientX, y: e.clientY, touch: e.pointerType !== 'mouse' };
    var press = drag;
    if (how.card && !e.target.closest('button.te-shirt')) setTimeout(function () {
      if (drag === press && !drag.ghost) {
        var info = how.card(drag.item, null);
        held = !!info; showCard(info, drag.x, drag.y, drag.touch);
      }
    }, HOLD);
  });
  document.addEventListener('pointermove', function (e) {
    if (!drag || e.pointerId !== drag.id) return;
    drag.x = e.clientX; drag.y = e.clientY;
    if (!drag.ghost) {
      if (Math.abs(drag.x - drag.x0) + Math.abs(drag.y - drag.y0) < 6) return;
      if (drag.still) { drag = null; hideCard(); return; }     // mexeu: está rolando a tela, não segurando
      pick(null);
      var box = drag.item.getBoundingClientRect(), ghost = drag.item.cloneNode(true);
      ghost.classList.add('te-ghost'); ghost.style.width = box.width + 'px';
      document.body.append(ghost);
      drag.ghost = ghost; drag.dx = ghost.offsetWidth < box.width ? 20 : drag.x0 - box.left; drag.dy = drag.y0 - box.top;
      drag.item.classList.add('dragging'); root.classList.add('te-dragging');
      raf = requestAnimationFrame(tick);
    }
    drag.ghost.style.transform = 'translate(' + (drag.x - drag.dx) + 'px,' + (drag.y - drag.dy) + 'px)';
    e.preventDefault();
  });
  document.addEventListener('pointerup', function (e) {
    if (!drag || e.pointerId !== drag.id) return;
    if (!drag.ghost) { drag = null; hideCard(); return; }
    drag.x = e.clientX; drag.y = e.clientY;
    finish(over());
  });
  document.addEventListener('pointercancel', function (e) {
    if (!drag || e.pointerId !== drag.id) return;
    if (drag.ghost) finish(null); else { drag = null; hideCard(); }
  });
  root.addEventListener('dragstart', function (e) { e.preventDefault(); });

  root.addEventListener('click', function (e) {
    var skip = moved || held || e.target.closest('button.te-shirt, input, select');      // arrastou, ou segurou para ver os atributos: não seleciona
    held = false;
    if (skip) return;
    var item = e.target.closest('[data-drag], [data-hold]'), target = e.target.closest('[data-drop]');
    if (how.view) { if (item) look(item); return; }
    if (!picked) { pick(item); return; }
    // O segundo clique. Tanto faz a ordem: a cobrança e o jogador, ou o jogador e a cobrança.
    var from = picked, to = target;
    if (!('drag' in picked.dataset)) { from = item && 'drag' in item.dataset ? item : null; to = picked; }
    if (item === picked) pick(null);
    else if (!from || !to || (how.fits && !how.fits(from, to))) pick(item);     // não combinam: a seleção passa para este
    else {
      var answer = how.can(from, to);
      if (answer !== null && how.card(from, to)) compare(from, to, answer);
      else { pick(null); if (answer === true) how.drop(from, to); }
    }
  });
  root.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      pick(null);
      if (drag && drag.ghost) finish(null);
    } else if ((e.key === 'Enter' || e.key === ' ') && e.target.matches('[data-drop][tabindex], li[data-hold][tabindex]')) {
      e.preventDefault(); e.target.click();
    }
  });
}

// Desliza o elemento de um ponto a outro (posições na tela, relativas ao lugar dele).
function teamGlide(node, from, to) {
  if (!node.animate || matchMedia('(prefers-reduced-motion: reduce)').matches) return null;
  if (Math.abs(from.left - to.left) + Math.abs(from.top - to.top) < 1) return null;
  return node.animate([{ translate: from.left + 'px ' + from.top + 'px', zIndex: 5 }, { translate: to.left + 'px ' + to.top + 'px', zIndex: 5 }],
                      { duration: 380, easing: 'cubic-bezier(.22,.8,.3,1)' });
}
// O texto que mudou aparece aos poucos.
function teamFade(node) {
  if (node.animate && !matchMedia('(prefers-reduced-motion: reduce)').matches) node.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 380, easing: 'ease-out' });
}
// Refaz a tela com change() e leva cada peça de onde estava até o lugar novo.
// pieces() -> [[chave, elemento]]; from: {chave: retângulo} de quem estava na mão.
function teamMove(pieces, change, from) {
  var before = {};
  pieces().forEach(function (p) { before[p[0]] = p[1].getBoundingClientRect(); });
  Object.assign(before, from);
  change();
  pieces().map(function (p) { return [p[1], before[p[0]], p[1].getBoundingClientRect()]; }).forEach(function (m) {
    if (m[1]) teamGlide(m[0], { left: m[1].left - m[2].left, top: m[1].top - m[2].top }, { left: 0, top: 0 });
  });
}

// Salva sozinho: um instante depois de cada mudança, uma gravação de cada vez. Devolve a função
// a chamar quando algo muda. Sem data-save no formulário (edições encerradas), nada é salvo.
function teamSave(form, name, value) {
  var saved = JSON.stringify(value()), timer = 0, busy = null, failed = false, refused = '', holding = false, note = null, open = 'save' in form.dataset;
  function dirty() { return open && !refused && JSON.stringify(value()) !== saved; }
  // O toast do sistema, um só: salvar de novo recomeça o tempo dele. O erro fica até resolver ou fechar.
  function show(message, button, action) {
    var bar = note && note.isConnected && !note.classList.contains('closing') && !button && note.classList.contains('success') && note.querySelector('.toast-bar');
    if (bar) { bar.style.animation = 'none'; void bar.offsetWidth; bar.style.animation = ''; return; }
    if (note) note.remove();
    note = toast(message, button ? 'error' : 'success');
    if (!button) return;
    var again = document.createElement('button');
    again.type = 'button'; again.className = 'secondary te-small te-again'; again.textContent = button;
    again.addEventListener('click', action);
    note.querySelector('.toast-text').append(again); note.querySelector('.toast-bar').remove();
  }
  function refuse() { show(refused, 'Recarregar', function () { location.reload(); }); }
  function save() {
    clearTimeout(timer);
    if (busy) return busy.then(function () { return dirty() && !failed ? save() : null; });
    if (!dirty()) return Promise.resolve();
    var sent = JSON.stringify(value()), body = new FormData(form);
    body.set(name, sent);
    busy = fetch(location.pathname, { method: 'POST', body: body, headers: { Accept: 'application/json' }, keepalive: true }).then(function (r) {
      if ((r.headers.get('Content-Type') || '').indexOf('json') < 0) throw new Error();
      return r.json();
    }).then(function (answer) {
      failed = false;
      if (answer.error) { refused = answer.error; refuse(); return; }
      saved = sent; show('Salvo');
    }).catch(function () { failed = true; show('Não foi possível salvar agora.', 'Tentar de novo', save); }).then(function () {
      busy = null;
      if (!failed && !holding && dirty()) return save();
    });
    return busy;
  }
  addEventListener('online', function () { if (failed) save(); });
  // Mudou de aba do time logo depois de mexer: grava antes, para a outra página já vir com a mudança.
  document.addEventListener('click', function (e) {
    var link = e.target.closest('a[href]');
    if (!link || e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || link.target || !dirty()) return;
    e.preventDefault();
    save().then(function () { location.href = link.href; });
  });
  addEventListener('beforeunload', function (e) {
    if (!dirty()) return;
    if (failed) { e.preventDefault(); e.returnValue = ''; } else if (!busy) save();
  });
  form.addEventListener('submit', function (e) { e.preventDefault(); save(); });      // Enter num campo
  // Celular: trocar de aplicativo pode fechar a página sem outro aviso.
  document.addEventListener('visibilitychange', function () { if (document.hidden && !failed) save(); });
  return function (when) {      // 'hold': ainda ajustando, quem chama avisa de novo ao terminar; 'now': terminou, grava já
    clearTimeout(timer);
    holding = when === 'hold';
    if (holding) return;
    if (refused) refuse(); else if (dirty()) { if (when === 'now') save(); else timer = setTimeout(save, 600); }
  };
}
