// Homônimos: clicar num jogador abre o card dele embaixo da tela, da direita para a esquerda, ao lado dos
// outros do mesmo nome. Clicar em alguém de outro nome tira os que estavam abertos.
(function () {
  var source = document.querySelector('[data-namesakes]');
  if (!source) return;
  var data = JSON.parse(source.textContent), wide = matchMedia('(min-width:1200px)'), medium = matchMedia('(min-width:700px)');
  var tray = null, group = null, open = [];      // open: [{id, card}] na ordem em que abriram

  function room() { return wide.matches ? 6 : medium.matches ? 4 : 2; }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
  function row(id) { return document.querySelector('[data-namesake="' + id + '"]'); }

  function build(id) {
    var p = data.players[id], card = el('article', 'te-versus'), top = el('header'), close = el('button', 'te-versus-close', '×');
    close.type = 'button'; close.setAttribute('aria-label', 'Fechar ' + p.name); close.addEventListener('click', function () { drop(id); });
    top.append(el('span', 'te-pos p' + p.position, data.positions[p.position]), el('strong', '', 'W$ ' + p.price), close);
    var from = el('p', 'te-from', p.teams || 'Sem time na ISO'); from.title = from.textContent;
    var list = el('dl');
    [['Altura', p.height + ' cm'], ['Pé preferido', data.feet[p.foot]]].concat(data.order.map(function (i) { return [data.skills[i], p.skills[i] + data.base, 's' + p.skills[i]]; }))
      .forEach(function (line) {
        var box = el('div'), value = el('dd', line[2], line[1]);
        box.append(el('dt', '', line[0]), value); list.append(box);
      });
    var who = el('div', 'te-versus-who'), text = el('div'); text.append(el('h3', '', p.name), from); who.append(teamCard(p.card), text);
    card.append(top, who, list);
    return card;
  }

  // A lista rola até o fim, mesmo com os cards por cima.
  function fit() { document.body.style.paddingBottom = tray ? tray.offsetHeight + 'px' : ''; }
  function mark(id, on) { var r = row(id); r.classList.toggle('te-on', on); r.querySelector('[data-open]').setAttribute('aria-pressed', on); }
  function remove(item) { open.splice(open.indexOf(item), 1); item.card.remove(); mark(item.id, false); }
  function clear() {
    if (!tray) return;
    var old = tray;
    open.forEach(function (o) { mark(o.id, false); });
    old.classList.add('out'); old.inert = true; setTimeout(function () { old.remove(); }, 200);
    tray = group = null; open = [];
  }
  function drop(id) {
    var item = open.find(function (o) { return o.id === id; });
    if (open.length === 1) clear(); else remove(item);
    fit(); row(id).querySelector('[data-open]').focus({preventScroll: true});
  }
  function show(id, name) {
    if (name !== group) clear();
    if (!tray) {
      tray = el('section', 'te-versus-tray'); tray.setAttribute('aria-label', 'Comparação dos homônimos'); group = name;
      document.body.append(tray);
    }
    while (open.length >= room()) remove(open[0]);
    var item = {id: id, card: build(id)};
    open.push(item); tray.append(item.card); mark(id, true); fit();
    var hidden = row(id).getBoundingClientRect().bottom - tray.getBoundingClientRect().top;
    if (hidden > 0) window.scrollBy({top: hidden + 12, behavior: 'smooth'});
  }

  document.querySelector('.te-namesakes').addEventListener('click', function (e) {
    var line = e.target.closest('[data-namesake]');
    if (!line || e.target.closest('form')) return;
    var id = line.dataset.namesake;
    if (open.some(function (o) { return o.id === id; })) drop(id); else show(id, line.dataset.group);
  });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && tray) { clear(); fit(); } });
  [wide, medium].forEach(function (query) { query.addEventListener('change', function () { while (open.length > room()) remove(open[0]); fit(); }); });
  addEventListener('resize', fit);
})();
