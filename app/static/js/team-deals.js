// Vendas da temporada: a janela "Vender" do Elenco e o tempo que falta em cada leilão.
(function () {
  var dialog = document.getElementById('vender');
  if (dialog) {
    var form = dialog.querySelector('form'), label = dialog.querySelector('[data-sell-label]');
    var price = form.elements.valor, chosen = '', quick = '';      // chosen: o preço digitado, para voltar da venda rápida
    var kind = function () {
      var type = form.elements.tipo.value, fast = type === 'rapida';
      if (!price.disabled) chosen = price.value;
      label.textContent = type === 'leilao' ? 'Preço inicial (W$)' : 'Preço (W$)';
      price.disabled = fast; price.type = fast ? 'text' : 'number';      // texto: mostra os centavos
      price.value = fast ? quick : chosen;
      dialog.querySelector('[data-sell-go]').textContent = fast ? 'Vender agora' : 'Pôr à venda';
    };
    document.addEventListener('click', function (e) {
      var button = e.target.closest('[data-sell]');
      if (!button) return;
      var card = button.closest('.te-player'), from = card.querySelector('.te-from'), title = dialog.querySelector('[data-sell-from]');
      form.reset(); price.disabled = false;
      form.elements.jogador.value = button.dataset.sell;
      quick = button.dataset.quick; price.type = 'number'; price.value = button.dataset.price; kind();
      dialog.querySelector('[data-sell-name]').textContent = button.dataset.name;
      dialog.querySelector('[data-sell-price]').textContent = 'W$ ' + button.dataset.price;
      dialog.querySelector('[data-sell-paid]').textContent = 'W$ ' + button.dataset.paid;
      title.textContent = title.title = from.textContent;
      // Os status são os do card.
      dialog.querySelector('[data-sell-status]').replaceChildren(...Array.from(card.querySelectorAll('.te-body, .te-skills'), function (n) { return n.cloneNode(true); }));
    }, true);
    form.addEventListener('change', function (e) { if (e.target.name === 'tipo') kind(); });
  }
  var release = document.getElementById('dispensar');
  if (release) document.addEventListener('click', function (e) {
    var button = e.target.closest('[data-release]');
    if (!button) return;
    release.querySelector('[name=jogador]').value = button.dataset.release;
    release.querySelector('[data-release-name]').textContent = button.dataset.name;
  }, true);
  var times = document.querySelectorAll('[data-ends]');
  function tick() {
    times.forEach(function (time) {
      var left = Math.ceil((new Date(time.dateTime) - Date.now()) / 60000), hours = Math.floor(left / 60);
      time.textContent = left <= 0 ? 'encerrado' : 'em ' + (hours ? hours + ' h ' : '') + (left % 60) + ' min';
    });
  }
  if (times.length) { tick(); setInterval(tick, 20000); }
})();
