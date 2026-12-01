// Página do campeonato (tournaments/show.html): as abas (Visão geral, Tabela e
// chaves, Jogos, Artilharia, Mensagens) trocam sem recarregar a página nem voltar
// para o alto. O link da aba (?aba=...) é buscado em segundo plano e só o trecho
// [data-tab-region] (as abas e o conteúdo delas) é trocado; o endereço muda
// (history.pushState) e o Voltar/Avançar do navegador troca a aba de novo.
// Também vale para os links da própria página para outra aba (o "Mensagens" de
// Seus jogos pendentes, com o #conversa-... da conversa).
// Depois da troca: os scripts que a aba nova traz e a página ainda não carregou
// são carregados; os já carregados religam no trecho novo (window.wecampInits -
// user-picker, match-filter, phase-tabs, talk...). Falhou (ou pediu login): abre
// o link normalmente. O conteúdo novo entra com o efeito de carrossel (tab-slide.js),
// pela direita ou pela esquerda conforme a posição da aba escolhida.
(function () {
  var region = document.querySelector('[data-tab-region]');
  if (!region || !window.fetch || !window.DOMParser || !window.history.pushState) return;
  var loaded = {};
  document.querySelectorAll('script[src]').forEach(function (s) { loaded[s.src] = true; });
  var request = null;

  // Sem ?aba= no endereço, a aba que o servidor abriu (a da primeira página vista sem ele).
  var active = region.querySelector('nav.tabs a.active');
  var fallback = !new URL(location.href).searchParams.has('aba') && active ?
    new URL(active.href, location.href).searchParams.get('aba') : '';
  function tabOf(url) { return url.searchParams.get('aba') || fallback; }
  var shown = tabOf(new URL(location.href));

  // 1 = a aba nova fica à direita da que está aberta, -1 = à esquerda, 0 = sem efeito.
  function sideOf(url) {
    var links = Array.prototype.slice.call(region.querySelectorAll('nav.tabs a[href]'));
    var names = links.map(function (a) { return tabOf(new URL(a.href, location.href)); });
    var from = names.indexOf(shown), to = names.indexOf(tabOf(url));
    return from < 0 || to < 0 || from === to ? 0 : (to > from ? 1 : -1);
  }

  function tabLink(link) {
    if (!link || link.target || link.hasAttribute('download')) return null;
    var url = new URL(link.href, location.href);
    if (url.origin !== location.origin || url.pathname !== location.pathname || !url.searchParams.has('aba')) return null;
    return url;
  }

  // Os <script> do trecho novo não rodam sozinhos (innerHTML).
  function runScripts(root) {
    root.querySelectorAll('script').forEach(function (old) {
      var src = old.getAttribute('src');
      var full = src ? new URL(src, location.href).href : null;
      if (full && loaded[full]) { old.remove(); return; }
      var script = document.createElement('script');
      if (full) { script.src = full; loaded[full] = true; } else { script.textContent = old.textContent; }
      old.replaceWith(script);
    });
  }

  function swap(url, push, side) {
    if (request) request.abort();
    request = window.AbortController ? new AbortController() : null;
    region.setAttribute('aria-busy', 'true');
    var target = url.pathname + url.search;
    fetch(target, { credentials: 'same-origin', signal: request ? request.signal : undefined })
      .then(function (r) {
        if (!r.ok || new URL(r.url, location.href).pathname !== url.pathname) throw new Error('fallback');
        return r.text();
      })
      .then(function (html) {
        var fresh = new DOMParser().parseFromString(html, 'text/html').querySelector('[data-tab-region]');
        if (!fresh) throw new Error('fallback');
        var before = region.querySelector('[data-tab-panel]');
        region.innerHTML = fresh.innerHTML;
        runScripts(region);
        (window.wecampInits || []).forEach(function (init) { try { init(region); } catch (e) { /* segue */ } });
        var after = region.querySelector('[data-tab-panel]');
        if (before && after && window.slideSwap) window.slideSwap(before, after, side || 0, false);
        shown = tabOf(url);
        if (push) history.pushState({ aba: shown }, '', target);
        if (url.hash) {
          location.replace(url.hash);  // rola até a conversa e marca o :target
        } else {
          // As abas continuam à vista: se elas ficaram acima da tela, sobe até elas.
          var nav = region.querySelector('nav.tabs');
          if (nav && nav.getBoundingClientRect().top < 0) nav.scrollIntoView({ block: 'start' });
        }
      })
      .catch(function (error) {
        if (error && error.name === 'AbortError') return;
        location.href = url.href;
      })
      .then(function () { region.removeAttribute('aria-busy'); });
  }

  document.addEventListener('click', function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var link = e.target.closest('a[href]');
    var url = tabLink(link);
    if (!url) return;
    e.preventDefault();
    // A mesma aba: só a âncora (a conversa) muda.
    if (tabOf(url) === shown && url.search === location.search) {
      if (url.hash) location.replace(url.hash);
      return;
    }
    swap(url, true, sideOf(url));
  });

  // Voltar/Avançar: a aba do endereço (só a âncora mudou: nada a fazer).
  window.addEventListener('popstate', function () {
    var url = new URL(location.href);
    if (tabOf(url) !== shown) swap(url, false, sideOf(url));
  });
})();
