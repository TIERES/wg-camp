// Ida e volta: os botoes Ida/Volta giram o card (chave) ou a lista de jogos
// (aba Jogos, Gerenciar) para o jogo escolhido. O lado escondido fica inert.
// Um Ida/Volta só para a seção inteira ([data-leg-all] - Seus jogos pendentes, com
// os cards sem os botões deles): gira todos os cards da seção juntos.
(function () {
  function turn(box, back) {
    box.querySelectorAll(':scope > .leg-toggle button, :scope > .leg-head > .leg-toggle button').forEach(function (b) {
      b.setAttribute('aria-pressed', String((b.dataset.leg === '1') === back));
    });
    var flip = box.querySelector(':scope > .tie-flip');
    if (!flip) return;
    flip.classList.toggle('flipped', back);
    Array.prototype.forEach.call(flip.children, function (face) {
      face.inert = face.classList.contains('back') !== back;
    });
  }
  document.addEventListener('click', function (e) {
    var button = e.target.closest('.leg-toggle button');
    if (!button) return;
    var back = button.dataset.leg === '1';
    var all = button.closest('[data-leg-all]');
    if (all) {
      all.querySelectorAll('button').forEach(function (b) { b.setAttribute('aria-pressed', String(b === button)); });
      (all.closest('section') || document).querySelectorAll('.tie-box, .leg-box').forEach(function (box) { turn(box, back); });
      return;
    }
    var box = button.closest('.tie-box, .leg-box');
    if (!box) return;  // o Gols/Estatísticas do card do Ao vivo (live-cards.js) usa o mesmo visual
    turn(box, back);
  });
})();
