// Quem administra a temporada (templates/team_editor/players.html): as janelas Remover e Editar preço, com os dados do botão (data-fill).
(function () {
  document.addEventListener('click', function (e) {
    var button = e.target.closest('[data-fill]');
    if (!button) return;
    var dialog = document.getElementById(button.dataset.dialog), data = button.dataset, form = dialog.querySelector('form');
    form.elements.jogador.value = data.id;
    form.elements.voltar.value = location.pathname + location.search + '#' + button.closest('.te-group').id;     // volta ao mesmo grupo
    if (form.elements.valor) form.elements.valor.value = data.price;
    dialog.querySelectorAll('[data-put]').forEach(function (node) { node.textContent = data[node.dataset.put] || ''; });
    var on = { market: !!data.market, back: !!data.back, sale: !!data.sale, bid: data.sale === 'bid' };
    dialog.querySelectorAll('[data-when]').forEach(function (node) { node.hidden = !on[node.dataset.when]; });
  }, true);
})();
