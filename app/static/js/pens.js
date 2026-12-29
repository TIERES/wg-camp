// Pênaltis do mata-mata: os campos só aparecem quando o placar digitado empata o
// confronto (somando os outros jogos já confirmados, em data-agg="mandante,visitante").
// Vale para o formulário de um jogo (home_goals) e para a linha do jogo no Salvar
// placares do Gerenciar (home_goals_<jogo>, .result-form): lá os pênaltis não ficam
// obrigatórios no navegador - a linha pode estar escondida pelo filtro - e o servidor
// é quem confere.
(function () {
  document.querySelectorAll('.pens[data-agg]').forEach(function (pens) {
    var row = pens.closest('.result-form, form');
    var home = row.querySelector('input[name^="home_goals"]'), away = row.querySelector('input[name^="away_goals"]');
    var batch = !!pens.closest('[data-batch]');
    var agg = pens.dataset.agg.split(',').map(Number);
    var fields = pens.querySelectorAll('input');
    function refresh() {
      var draw = home.value !== '' && away.value !== '' && agg[0] + Number(home.value) === agg[1] + Number(away.value);
      pens.hidden = !draw;
      fields.forEach(function (el) { el.disabled = !draw; el.required = draw && !batch; });
    }
    home.addEventListener('input', refresh);
    away.addEventListener('input', refresh);
    refresh();
  });
})();
