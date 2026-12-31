// Formação do time (/temporada/<id>/formacao). Os valores são os do jogo (app/team_editor/formation.py):
// x de 0 (o próprio gol) a 47, y de 11 (lado esquerdo) a 93; o goleiro não sai do lugar.
(function () {
  var form = document.querySelector('[data-formation]');
  if (!form) return;
  var data = JSON.parse(form.querySelector('[data-values]').textContent), now = data.current;
  var pitch = form.querySelector('[data-pitch]'), zone = form.querySelector('[data-zone]');
  var list = form.querySelector('[data-lineup]'), bench = form.querySelector('[data-bench]'), schemeBox = form.querySelector('[data-scheme]');
  var out = form.querySelector('[data-out]'), slots = +form.dataset.slots, keepers = +form.dataset.keepers;
  var view = !('save' in form.dataset);          // só para ver: edições encerradas, ou o time de outra pessoa
  var max = +form.dataset.max, number = {};      // jogador -> número da camisa
  now.lineup.forEach(function (id, i) { number[id] = now.numbers[i]; });
  var byId = {}, tokens = [], X0 = 5, XS = 1.9, YS = 100 / 104;
  data.players.forEach(function (p) { byId[p.id] = p; });

  function role(slot) { return data.roles[data.schemes[now.scheme].roles[slot]]; }   // [sigla, posição, [x0, x1, y0, y1]]
  function spot(slot) { return slot ? now.spots[slot - 1] : [0, 52]; }
  function preset() { now.spots = data.schemes[now.scheme].spots.map(function (s) { return s.slice(); }); }
  function fit(slot, id) { return data.fit[role(slot)[1]][byId[id].position]; }
  // O mesmo critério do servidor: o mais perto da posição; na dúvida, o mais caro.
  function arrange(ids) {
    var left = ids.slice(), out = [];
    for (var slot = 0; slot < 11; slot++) {
      left.sort(function (a, b) { return fit(slot, a) - fit(slot, b) || byId[b].price - byId[a].price || (byId[a].name < byId[b].name ? -1 : 1); });
      out.push(left.shift());
    }
    return out.concat(left);
  }
  function keeper(id) { return byId[id].position === 0; }
  function price(a, b) { return byId[b].price - byId[a].price || (byId[a].name < byId[b].name ? -1 : 1); }
  // Os 11 melhores e o banco como o servidor faz (formation._reserves): fora da ISO, os mais baratos.
  function best(ids) {
    var all = arrange(ids), first = all.slice(0, 11), rest = all.slice(11).sort(price);
    var need = rest.filter(keeper).slice(0, Math.max(0, keepers - first.filter(keeper).length));
    rest = need.concat(rest.filter(function (id) { return need.indexOf(id) < 0; }));
    return first.concat(rest.slice(0, slots - 11).sort(function (a, b) { return byId[a].position - byId[b].position || price(a, b); }), rest.slice(slots - 11));
  }
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }
  function place(slot) {
    var s = spot(slot);
    tokens[slot].style.left = X0 + s[0] * XS + '%'; tokens[slot].style.top = s[1] * YS + '%';
  }
  function move(slot, x, y) {
    var box = role(slot)[2];
    now.spots[slot - 1] = [Math.max(box[0], Math.min(box[1], Math.round(x))), Math.max(box[2], Math.min(box[3], Math.round(y)))];
    place(slot);
  }
  function showZone(slot) {
    zone.hidden = !slot;
    if (!slot) return;
    var box = role(slot)[2];
    zone.style.left = X0 + box[0] * XS + '%'; zone.style.width = (box[1] - box[0]) * XS + '%';
    zone.style.top = box[2] * YS + '%'; zone.style.height = (box[3] - box[2]) * YS + '%';
  }
  for (var i = 0; i < 11; i++) (function (slot) {
    var token = el('button', 'te-token');
    token.type = 'button'; token.dataset[view ? 'hold' : 'drop'] = ''; token.dataset.slot = slot; token.append(el('i'), el('span'));
    tokens.push(token); pitch.append(token);
    if (view) return;
    if (!slot) { token.tabIndex = -1; return; }
    var grab = null, slid = false;
    token.addEventListener('click', function (e) { if (slid) e.stopPropagation(); });     // arrastar no campo não é escolher
    token.addEventListener('focus', function () { showZone(slot); });
    token.addEventListener('blur', function () { showZone(0); changed('now'); });      // o ajuste de posição é salvo ao sair da bolinha
    token.addEventListener('pointerdown', function (e) {
      if (e.button) return;
      var s = spot(slot); slid = false; grab = [e.clientX, e.clientY, s[0], s[1]];
      token.setPointerCapture(e.pointerId); token.focus({ preventScroll: true }); showZone(slot); save('hold');
    });
    token.addEventListener('pointermove', function (e) {
      if (!grab) return;
      if (Math.abs(e.clientX - grab[0]) + Math.abs(e.clientY - grab[1]) > 3) slid = true;
      var r = pitch.getBoundingClientRect();
      move(slot, grab[2] + (e.clientX - grab[0]) / r.width * 100 / XS, grab[3] + (e.clientY - grab[1]) / r.height * 100 / YS);
    });
    ['pointerup', 'pointercancel'].forEach(function (n) { token.addEventListener(n, function () { grab = null; changed('hold'); }); });
    token.addEventListener('keydown', function (e) {
      var d = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -2], ArrowDown: [0, 2] }[e.key], s = spot(slot);
      if (d) { e.preventDefault(); move(slot, s[0] + d[0], s[1] + d[1]); changed('hold'); }
    });
  })(i);

  // Clique duplo (ou Enter) no número: vira um campo; Enter ou sair dele confirma, Esc desiste.
  function shirt(id) {
    if (view) return el('b', 'te-shirt', number[id]);
    var button = el('button', 'te-shirt', number[id]), last = 0;
    button.type = 'button'; button.dataset.id = id; button.title = 'Clique duas vezes para mudar o número';
    button.setAttribute('aria-label', 'Número de ' + byId[id].name + ': ' + number[id]);
    button.addEventListener('click', function (e) {
      if (e.detail && e.timeStamp - last > 450) { last = e.timeStamp; return; }
      var box = el('input', 'te-shirt'), done = false;
      function finish(keep) {
        if (done) return;
        done = true;
        var wanted = Math.round(+box.value);
        if (keep && wanted >= 1 && wanted <= max) {
          var other = now.lineup.find(function (p) { return p !== id && number[p] === wanted; });
          if (other) number[other] = number[id];
          number[id] = wanted;
        }
        box.replaceWith(button);
        // Sem refazer a lista: o clique ou o Tab que tirou o foco daqui precisa achar o destino no lugar.
        form.querySelectorAll('button.te-shirt').forEach(function (b) { b.textContent = number[b.dataset.id]; });
        now.lineup.slice(0, 11).forEach(function (p, slot) { tokens[slot].firstChild.textContent = number[p]; });
        changed();
      }
      box.type = 'number'; box.min = 1; box.max = max; box.value = number[id];
      box.setAttribute('aria-label', 'Número de ' + byId[id].name);
      box.addEventListener('blur', function () { finish(true); });
      box.addEventListener('keydown', function (k) {
        if (k.key !== 'Enter' && k.key !== 'Escape') return;
        k.preventDefault(); finish(k.key === 'Enter'); button.focus();
      });
      button.replaceWith(box); box.focus(); box.select();
    });
    return button;
  }
  // Cada jogador na lista e no campo, para deslizar até o lugar novo.
  function pieces() {
    return Array.from(form.querySelectorAll('.te-man'), function (row) { return ['l' + row.dataset.id, row]; })
      .concat(tokens.map(function (token) { return ['c' + token.dataset.id, token]; }));
  }
  function redraw(from) { teamMove(pieces, draw, from); }
  function draw() {
    schemeBox.value = now.scheme;
    list.textContent = ''; bench.textContent = ''; out.textContent = '';
    form.querySelector('[data-out-box]').hidden = now.lineup.length <= slots;
    form.querySelector('.te-tactic-cols').classList.toggle('three', now.lineup.length > slots || !!form.querySelector('[data-selling]'));
    now.lineup.forEach(function (id, slot) {
      var p = byId[id], r = slot < 11 ? role(slot) : [data.positions[p.position], p.position], row = el('li', 'te-man'), name = el('span', 'te-name', p.name);
      row.dataset.slot = slot; row.dataset.id = id;
      if (view) { row.dataset.hold = ''; row.tabIndex = 0; row.setAttribute('role', 'button'); }
      else {
        var grip = el('button', 'te-grip', '⠿');
        row.dataset.drag = row.dataset.drop = '';
        grip.type = 'button'; grip.dataset.grip = ''; grip.setAttribute('aria-label', 'Trocar ' + p.name); row.append(grip);
      }
      row.append(el('span', 'te-pos p' + r[1], r[0]), shirt(id), name, el('small', '', '(W$ ' + p.price + ')'));
      (slot < 11 ? list : slot < slots ? bench : out).append(row);
      if (slot > 10) return;
      if (fit(slot, id) > 5) name.append(el('small', 'te-off', 'fora de posição'));
      tokens[slot].className = 'te-token p' + r[1]; tokens[slot].dataset.id = id;
      tokens[slot].firstChild.textContent = number[id]; tokens[slot].lastChild.textContent = p.name;
      tokens[slot].setAttribute('aria-label', r[0] + ': ' + p.name);
      place(slot);
    });
    form.querySelectorAll('[data-radar]').forEach(function (select) {
      select.value = now.radar[select.dataset.radar];
      var option = select.selectedOptions[0];
      form.querySelector('[data-dot="' + select.dataset.radar + '"]').style.background = (option && option.dataset.color) || 'transparent';
    });
    changed();
  }
  teamDrag(form, {
    data: data, view: view,
    can: function (item, target) {
      var a = +item.dataset.slot, b = +target.dataset.slot;
      if (a === b) return null;
      if (!(a && b) && !keeper(now.lineup[a || b])) return 'No gol, só um goleiro.';
      var inside = now.lineup.slice(), left; inside[a] = now.lineup[b]; inside[b] = now.lineup[a];
      left = inside.slice(0, slots).filter(keeper).length;
      return left < keepers && left < now.lineup.slice(0, slots).filter(keeper).length ? 'Deixe ' + keepers + ' goleiros entre os ' + slots + ' da ISO.' : true;
    },
    drop: function (item, target, from) {
      var a = +item.dataset.slot, b = +target.dataset.slot, id = now.lineup[a];
      now.lineup[a] = now.lineup[b]; now.lineup[b] = id;
      var held = {};
      if (from) held['l' + id] = from;
      redraw(held);
      if (!from) form.querySelector('.te-man[data-slot="' + b + '"] .te-grip').focus({ preventScroll: true });
    },
    card: function (item, target) {
      var ids = [now.lineup[item.dataset.slot]];
      if (target) ids.push(now.lineup[target.dataset.slot]);
      return { ids: ids };
    }
  });
  data.schemes.forEach(function (s, i) { schemeBox.add(new Option(s.name, i)); });
  if (view) { draw(); return; }
  schemeBox.addEventListener('change', function () {
    now.scheme = +schemeBox.value; preset();
    now.lineup = arrange(now.lineup.slice(0, 11)).concat(now.lineup.slice(11));   // os mesmos 11, nas funções novas
    redraw();
  });
  form.querySelector('[data-reset]').addEventListener('click', function () { preset(); redraw(); });
  form.querySelector('[data-auto]').addEventListener('click', function () { now.lineup = best(now.lineup); redraw(); });
  form.querySelector('[data-renumber]').addEventListener('click', function () {
    now.lineup.forEach(function (id, i) { number[id] = data.schemes[now.scheme].numbers[i]; }); draw();
  });
  form.querySelectorAll('[data-radar]').forEach(function (select) {
    var at = +select.dataset.radar;
    select.addEventListener('change', function () { now.radar[at] = +select.value; draw(); });
  });
  function value() {
    return { scheme: now.scheme, spots: now.spots, lineup: now.lineup, radar: now.radar,
             numbers: now.lineup.map(function (id) { return number[id]; }) };
  }
  // Como tudo é salvo na hora, dá para voltar atrás.
  var save = teamSave(form, 'formacao', value), undo = form.querySelector('[data-undo]'), past = [], last = JSON.stringify(value());
  function changed(when) {
    if (view) return;
    var state = JSON.stringify(value());
    if (state !== last) { past.push(last); last = state; }
    undo.disabled = !past.length;
    save(when);
  }
  undo.addEventListener('click', function () {
    var back = JSON.parse(last = past.pop());
    back.lineup.forEach(function (id, i) { number[id] = back.numbers[i]; });
    now.scheme = back.scheme; now.spots = back.spots; now.lineup = back.lineup; now.radar = back.radar;
    redraw();
  });
  draw();
})();
