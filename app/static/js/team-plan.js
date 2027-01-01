// Cobranças e estratégia (/temporada/<id>/estrategia): cada cobrança vai para um titular (arrastando, ou clicando nos dois e confirmando) e cada botão do controle até uma estratégia. As duas últimas estratégias trocam o time de esquema, o da lista ao lado do nome.
(function () {
  var form = document.querySelector('[data-plan]');
  if (!form) return;
  var data = JSON.parse(form.querySelector('[data-values]').textContent), now = data.current, view = !('save' in form.dataset);      // view: só para ver
  var eleven = now.lineup.slice(0, 11), takers = now.kickers.map(function (slot) { return eleven[slot]; });
  var buttons = now.buttons.slice(), formations = now.formations.slice(), byId = {}, list = form.querySelector('[data-starters]');
  var kicks = form.querySelectorAll('[data-kick]'), pads = form.querySelectorAll('[data-pad]');
  data.players.forEach(function (p) { byId[p.id] = p; });

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }
  function label(slot) {            // [função] número nome
    var role = data.roles[data.lineRoles[now.scheme][slot]];
    return [el('span', 'te-pos p' + role[1], role[0]), el('b', 'te-shirt', now.numbers[slot]), el('span', 'te-name', byId[eleven[slot]].name)];
  }
  function icon(kick) {
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), use = document.createElementNS(svg.namespaceURI, 'use');
    var title = document.createElementNS(svg.namespaceURI, 'title');
    title.textContent = kicks[kick].querySelector('strong').textContent;
    svg.dataset.duty = kick; use.setAttribute('href', '#kick-' + kick); svg.append(title, use);
    return svg;
  }
  eleven.forEach(function (id, slot) {
    var row = el('li', 'te-man');
    if (!view) row.dataset.drop = '';
    row.dataset.hold = ''; row.dataset.id = id;
    row.tabIndex = 0; row.setAttribute('role', 'button');
    row.append(...label(slot), el('span', 'te-duties')); list.append(row);
  });
  var value = function () { return { takers: takers, buttons: buttons, formations: formations }; }, changed = teamSave(form, 'estrategia', value);

  form.querySelectorAll('[data-formation-of]').forEach(function (list) {
    var which = +list.dataset.formationOf;
    list.value = formations[which];
    list.addEventListener('change', function () { formations[which] = +list.value; changed(); });
  });
  function draw() {
    kicks.forEach(function (box, kick) {
      box.querySelector('[data-taker]').replaceChildren(...label(eleven.indexOf(takers[kick])));
    });
    list.querySelectorAll('.te-man').forEach(function (row) {
      var duties = row.querySelector('.te-duties');
      duties.textContent = '';
      takers.forEach(function (id, kick) { if (id === +row.dataset.id) duties.append(icon(kick)); });
    });
    pads.forEach(function (pad, i) { form.querySelector('[data-strategy="' + buttons[i] + '"] [data-holder]').append(pad); });
    changed();
  }
  teamDrag(form, {
    data: data, view: view,
    fits: function (item, target) { return 'pad' in item.dataset === 'strategy' in target.dataset; },
    can: function (item, target) {
      // Cada coisa no seu lugar: cobrança em jogador, botão em estratégia.
      if (this.fits(item, target)) return +target.dataset.id === takers[item.dataset.kick] ? null : true;     // já é quem cobra
      return 'pad' in item.dataset ? 'Solte numa estratégia' : 'Solte num titular';
    },
    drop: function (item, target, from) {
      var pad = 'pad' in item.dataset, kick = item.dataset.kick, held = {};
      if (from) {
        // O ícone parte de onde está na mão (na cobrança, ele é um pedaço do que se arrasta).
        var icon = pad ? null : item.querySelector('svg').getBoundingClientRect(), box = item.getBoundingClientRect();
        held[pad ? 'b' + item.dataset.pad : 'k' + kick] = pad ? from : { left: from.left + icon.left - box.left, top: from.top + icon.top - box.top };
      }
      var changes = !pad && takers[kick] !== +target.dataset.id;
      if (pad) buttons[+item.dataset.pad] = +target.dataset.strategy;
      else takers[kick] = +target.dataset.id;
      teamMove(function () {
        return Array.from(pads, function (p) { return ['b' + p.dataset.pad, p]; })
          .concat(Array.from(list.querySelectorAll('[data-duty]'), function (d) { return ['k' + d.dataset.duty, d]; }));
      }, draw, held);
      if (changes) teamFade(item.querySelector('[data-taker]'));
      if (pad && !from) item.focus({ preventScroll: true });
    },
    card: function (item, target) {
      if ('pad' in item.dataset) return null;
      if ('hold' in item.dataset) return { ids: [+item.dataset.id] };
      // Quem cobra hoje e, ao lado, o jogador embaixo do ponteiro.
      var kick = item.dataset.kick, id = target && +target.dataset.id;
      if (!id || id === takers[kick]) return { ids: [takers[kick]], use: data.uses[kick] };
      return { ids: [takers[kick], id], use: data.uses[kick], title: item.querySelector('strong').textContent,
               about: 'Sai ' + byId[takers[kick]].name + ', entra ' + byId[id].name + '.' };
    }
  });
  draw();
})();
