// Carrossel - o formato padrão das listas de cards (templates/_carousel.html e o
// friendly_carousel de tournaments/_friendly.html). Dentro de [data-carousel]:
// a faixa com rolagem lateral [data-carousel-track] (cada filho é um card), as setas
// nas laterais ([data-carousel-prev] / [data-carousel-next]) e a contagem
// [data-carousel-count] no alto à direita. Com todos os cards na tela, setas e
// contagem somem. Quantos cards por tela vem do CSS (largura de cada card).
// - data-carousel="fit": a faixa na altura dos cards da vez (um card curto não
//   deixa o espaço vazio do card mais alto).
// - Cards com hidden ficam de fora (filtro). Os cards podem ser trocados (Ao vivo
//   recarrega a cada 10 s): a lista se atualiza e fica onde estava.
// - O evento "carousel:refresh" no carrossel recalcula e volta para o começo.
// - data-carousel-start="end": abre no último card (assim que a faixa tem largura).
// - window.setupCarousels(raiz): liga os carrosséis de um trecho trocado da página.
(function () {
  function setup(box) {
    if (box.dataset.carouselReady) return;
    var track = box.querySelector('[data-carousel-track]');
    if (!track) return;
    box.dataset.carouselReady = '1';
    var prev = box.querySelector('[data-carousel-prev]'), next = box.querySelector('[data-carousel-next]');
    var count = box.querySelector('[data-carousel-count]');
    var fit = box.getAttribute('data-carousel') === 'fit', frame = 0;
    var paged = box.hasAttribute('data-carousel-paged');
    var toEnd = box.getAttribute('data-carousel-start') === 'end';

    function slides() {
      return Array.prototype.filter.call(track.children, function (s) { return !s.hidden; });
    }
    // Faixa em 2 linhas (.rows-2, uma grade): cada tela (as colunas que cabem) é
    // preenchida linha a linha - a 1ª cheia, o resto na 2ª; com até uma linha de
    // cards, fica uma linha só. Os cards vão para a coluna/linha certa da grade.
    var rows2 = track.classList.contains('rows-2');
    function place() {
      if (!rows2) return;
      var all = slides();
      if (!all.length) return;
      var gap = parseFloat(getComputedStyle(track).columnGap) || 0;
      var width = all[0].getBoundingClientRect().width || 1;
      var per = Math.max(1, Math.round((track.clientWidth + gap) / (width + gap)));
      all.forEach(function (s, k) {
        var page = Math.floor(k / (2 * per)), row = Math.floor((k % (2 * per)) / per) + 1;
        var col = page * per + (k % per) + 1;
        if (s.style.gridColumnStart !== String(col)) s.style.gridColumnStart = col;
        if (s.style.gridRowStart !== String(row)) s.style.gridRowStart = row;
      });
    }
    // O passo é a coluna: um card de cada posição na horizontal (numa linha só, cada card).
    function columns(all) {
      var seen = {}, cols = [];
      all.forEach(function (s) {
        if (!(s.offsetLeft in seen)) { seen[s.offsetLeft] = 1; cols.push(s); }
      });
      return cols.sort(function (a, b) { return a.offsetLeft - b.offsetLeft; });
    }
    // Onde está a faixa: largura de um passo (card + espaço), cards por tela e o primeiro visível.
    function state() {
      var all = slides(), list = columns(all), step = track.clientWidth, width = step;
      if (list.length) width = list[0].offsetWidth;
      if (list.length > 1) step = list[1].offsetLeft - list[0].offsetLeft;
      else if (list.length) step = width;
      step = step || 1;
      var per = Math.max(1, Math.floor((track.clientWidth + step - width + 2) / step));
      var first = Math.min(Math.max(0, Math.round(track.scrollLeft / step)), Math.max(0, list.length - per));
      return { list: list, all: all, step: step, per: per, first: first };
    }
    function update() {
      frame = 0;
      place();
      // Abre no fim (data-carousel-start="end"): só quando a faixa já tem largura (visível).
      if (toEnd && track.clientWidth && track.scrollWidth > track.clientWidth) {
        toEnd = false;
        track.scrollLeft = track.scrollWidth;
      }
      var s = state(), n = s.list.length, items = s.all.length;
      [prev, next, count].forEach(function (el) { if (el) el.hidden = n <= s.per; });
      if (count) {
        // O contador conta os cards na tela (com 2 linhas, os das colunas da vez), não as colunas.
        var from = 0, last = 0;
        if (n) {
          var left = s.list[s.first].offsetLeft, right = s.list[Math.min(n, s.first + s.per) - 1].offsetLeft;
          s.all.forEach(function (el, k) {
            if (el.offsetLeft >= left && el.offsetLeft <= right) { if (!from) from = k + 1; last = k + 1; }
          });
        }
        var shown = items ? (last > from ? from + '–' + last : String(from)) : '';
        n = items;
        // Lista limitada (_carousel.html: per_page_select): "1–3 de [20 ▾]" - o
        // total é o seletor ao lado, e o contador fica mesmo com tudo na tela.
        if (paged) { count.textContent = n ? (n <= s.per ? '1–' + n : shown) + ' de' : ''; count.hidden = false; }
        else count.textContent = n ? shown + ' de ' + n : '';
      }
      // Folga de 3 px nas pontas: o encaixe (scroll-snap com scroll-padding-inline de 2 px)
      // pode parar o último card um pouco antes do fim da rolagem (1082,4 de 1084).
      if (prev) prev.disabled = track.scrollLeft <= 3;
      if (next) next.disabled = track.scrollLeft + track.clientWidth >= track.scrollWidth - 3;
      // Setas: altura fixa do CSS (--carousel-arrow-top), no máximo a metade do card
      // mais baixo da lista inteira - não só dos da vez, para não mexer ao navegar.
      var shortest = 0;
      s.list.forEach(function (el) { var h = el.offsetHeight; if (h && (!shortest || h < shortest)) shortest = h; });
      box.style.setProperty('--carousel-arrow-max', shortest ? Math.round(shortest / 2) + 'px' : '');
      if (fit) {
        var tallest = 0;
        s.list.slice(s.first, s.first + s.per).forEach(function (el) { tallest = Math.max(tallest, el.offsetHeight); });
        track.style.height = tallest ? tallest + 'px' : '';
      }
    }
    function later() { if (!frame) frame = requestAnimationFrame(update); }
    function go(dir) {
      var s = state();
      var target = Math.min(Math.max(0, s.first + dir * s.per), Math.max(0, s.list.length - 1));
      track.scrollTo({ left: s.list[target] ? s.list[target].offsetLeft - s.list[0].offsetLeft : 0, behavior: 'smooth' });
    }
    if (prev) prev.addEventListener('click', function () { go(-1); });
    if (next) next.addEventListener('click', function () { go(1); });
    track.addEventListener('scroll', later, { passive: true });
    window.addEventListener('resize', later);
    box.addEventListener('carousel:refresh', function () { track.scrollLeft = 0; update(); });
    // Altura dos cards muda (imagens carregando, placar novo) e cards trocados: acompanha.
    var sizes = window.ResizeObserver ? new ResizeObserver(later) : null;
    function watch() {
      if (!sizes) return;
      Array.prototype.forEach.call(track.children, function (s) { sizes.observe(s); });
    }
    if (sizes) { sizes.observe(track); watch(); }
    if (window.MutationObserver) new MutationObserver(function () { watch(); later(); }).observe(track, { childList: true });
    update();
  }
  window.setupCarousels = function (root) {
    (root || document).querySelectorAll('[data-carousel]').forEach(setup);
  };
  window.setupCarousels(document);
  (window.wecampInits = window.wecampInits || []).push(window.setupCarousels);
})();
