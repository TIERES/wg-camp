// Troca de abas com efeito de carrossel - o padrão das abas do site (as do campeonato -
// tab-nav.js, as fases da aba Jogos - phase-tabs.js, e as do Gerenciar e do cadastro -
// steps.js): o conteúdo novo entra pelo lado da aba escolhida e o antigo sai pelo outro.
//
// window.slideSwap(antigo, novo, lado, manter)
//   antigo: o conteúdo que sai - ainda na página (manter = true: fica escondido no fim) ou
//           já tirado dela (é posto de volta só durante o efeito, por cima, e removido);
//   novo:   o que entra, já à mostra no lugar;
//   lado:   1 = a aba nova fica à direita da antiga, -1 = à esquerda, 0 = sem efeito.
// Sem animação no navegador ou com "reduzir movimento" do sistema: troca na hora.
(function () {
  var reduce = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
  var OPTIONS = { duration: 340, easing: 'cubic-bezier(.4,.2,.2,1)' };

  function settle(old, keep) {
    if (!keep) { old.remove(); return; }
    old.hidden = true;
    ['position', 'top', 'left', 'width', 'pointerEvents'].forEach(function (key) { old.style[key] = ''; });
    old.removeAttribute('aria-hidden');
    old.inert = false;
  }

  window.slideSwap = function (old, fresh, side, keep) {
    if (!old || old === fresh) return;
    if (!side || !fresh.animate || (reduce && reduce.matches) || !fresh.parentNode) { settle(old, keep); return; }
    var host = fresh.parentNode;
    host._slides = (host._slides || 0) + 1;
    host.classList.add('slide-host');
    // O antigo por cima do novo, fora do fluxo (depois dele na página: quem procura um
    // elemento pelo id durante o efeito acha o do conteúdo novo).
    if (old.parentNode !== host) host.insertBefore(old, fresh.nextSibling);
    old.hidden = false;
    old.inert = true;
    old.setAttribute('aria-hidden', 'true');
    old.style.position = 'absolute';
    old.style.pointerEvents = 'none';
    old.style.top = fresh.offsetTop + 'px';
    old.style.left = fresh.offsetLeft + 'px';
    old.style.width = fresh.offsetWidth + 'px';
    old.animate([{ transform: 'translateX(0)', opacity: 1 },
                 { transform: 'translateX(' + (-side * 100) + '%)', opacity: 0.3 }], OPTIONS);
    var enter = fresh.animate([{ transform: 'translateX(' + (side * 100) + '%)', opacity: 0.3 },
                               { transform: 'translateX(0)', opacity: 1 }], OPTIONS);
    var done = false;
    enter.onfinish = enter.oncancel = function () {
      if (done) return;
      done = true;
      settle(old, keep);
      host._slides -= 1;
      if (!host._slides) host.classList.remove('slide-host');
    };
  };
})();
