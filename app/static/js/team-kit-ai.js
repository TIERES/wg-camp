// Modo IA dos uniformes (/temporada/<id>/uniformes). A IA (app/team_editor/kit_ai.py) só diz onde estão as
// peças na foto; aqui a foto é recortada e reduzida aos pontos do jogo (window.KitPhoto.cut) e a pessoa
// arrasta os pontos (window.KitPhoto.editor). Coordenadas de 0 a 1000, [x, y], sobre a foto.
window.KitPhoto = (function () {
  var WIDE = 32, SHIRT_TALL = 30, SHORTS_TALL = 18, FINE = 6;
  var CORNERS = ['left_top', 'right_top', 'left_bottom', 'right_bottom', 'middle'];
  var NAMES = { left_top: 'em cima, à esquerda', right_top: 'em cima, à direita', left_bottom: 'embaixo, à esquerda', right_bottom: 'embaixo, à direita', middle: 'do meio' };

  function mix(a, b, t) { return a + (b - a) * t; }
  function at(img, x, y) {
    x = Math.max(0, Math.min(img.width - 1, Math.round(x))); y = Math.max(0, Math.min(img.height - 1, Math.round(y)));
    return (y * img.width + x) * 4;
  }
  function apart(d, i, j) { return Math.abs(d[i] - d[j]) + Math.abs(d[i + 1] - d[j + 1]) + Math.abs(d[i + 2] - d[j + 2]); }

  // Cobre número, nome ou patrocínio com o tecido em volta, na direção em que as duas bordas mais se parecem.
  function hide(img, box) {
    var x0 = box[0] * img.width / 1000, y0 = box[1] * img.height / 1000, x1 = box[2] * img.width / 1000, y1 = box[3] * img.height / 1000;
    var fx = Math.max(2, (x1 - x0) / 25), fy = Math.max(2, (y1 - y0) / 12), d = img.data, x, y, across = 0, down = 0;
    x0 = Math.max(0, Math.round(x0 - fx)); y0 = Math.max(0, Math.round(y0 - fy));
    x1 = Math.min(img.width - 1, Math.round(x1 + fx)); y1 = Math.min(img.height - 1, Math.round(y1 + fy));
    if (x1 - x0 < 2 || y1 - y0 < 2) return;
    for (y = y0; y <= y1; y++) across += apart(d, at(img, x0, y), at(img, x1, y)) / (y1 - y0 + 1);
    for (x = x0; x <= x1; x++) down += apart(d, at(img, x, y0), at(img, x, y1)) / (x1 - x0 + 1);
    var from = new Uint8ClampedArray(d);
    for (y = y0; y <= y1; y++) for (x = x0; x <= x1; x++) {
      var a = across <= down ? at(img, x0, y) : at(img, x, y0), b = across <= down ? at(img, x1, y) : at(img, x, y1);
      var t = across <= down ? (x - x0) / (x1 - x0) : (y - y0) / (y1 - y0), o = at(img, x, y);
      for (var c = 0; c < 3; c++) d[o + c] = mix(from[a + c], from[b + c], t);
    }
  }

  // Um pedaço da foto reduzido a WIDE x tall pontos. where(u, v), de 0 a 1, diz o lugar na foto.
  function shrink(img, tall, where) {
    var out = [];
    for (var y = 0; y < tall; y++) for (var x = 0; x < WIDE; x++) {
      var sum = [0, 0, 0];
      for (var j = 0; j < FINE; j++) for (var i = 0; i < FINE; i++) {
        var p = where((x + (i + .5) / FINE) / WIDE, (y + (j + .5) / FINE) / tall), o = at(img, p[0] * img.width / 1000, p[1] * img.height / 1000);
        for (var c = 0; c < 3; c++) sum[c] += img.data[o + c];
      }
      out.push(sum.map(function (s) { return s / FINE / FINE; }));
    }
    return out;
  }

  // O tronco: das axilas para baixo segue os pontos; das axilas para cima, sobe reto até a altura da gola.
  function trunk(p) {
    var top = Math.min(p.middle[1], p.left_top[1], p.right_top[1]);
    return function (u, v) {
      u = mix(.02, .98, u);      // um pouco para dentro, para o fundo da foto não entrar pela borda
      var left = [mix(p.left_top[0], p.left_bottom[0], v), mix(top, p.left_bottom[1], v)];
      var right = [mix(p.right_top[0], p.right_bottom[0], v), mix(top, p.right_bottom[1], v)];
      return [mix(left[0], right[0], u), mix(left[1], right[1], u)];
    };
  }
  function shirt(img, p) {
    var out = shrink(img, SHIRT_TALL, trunk(p)), top = Math.min(p.middle[1], p.left_top[1], p.right_top[1]);
    var arm = ((p.left_top[1] + p.right_top[1]) / 2 - top) / Math.max(1, (p.left_bottom[1] + p.right_bottom[1]) / 2 - top) * SHIRT_TALL;
    for (var x = 0; x < WIDE; x++) {        // ombro caído: acima dele já é o fundo da foto
      var side = Math.max(0, (Math.abs(x - 15.5) - 5) / 10.5), first = Math.min(SHIRT_TALL - 2, Math.floor(arm * (.12 + .38 * side) + 1));
      for (var y = 0; y < first; y++) out[y * WIDE + x] = out[first * WIDE + x];
    }
    return out;
  }
  // As costas que não aparecem na foto: a frente, sem a abertura da gola.
  function plainBack(front) {
    var out = front.slice();
    for (var y = 0; y < 9; y++) for (var x = 9; x < 23; x++) out[y * WIDE + x] = front[9 * WIDE + x];
    return out;
  }
  // O calção: abaixo do entrepernas, cada metade fica com uma perna e o vão entre elas não entra.
  function shorts(img, p) {
    return shrink(img, SHORTS_TALL, function (u, v) {
      u = mix(.03, .97, u); v = mix(.02, .97, v);
      var left = mix(p.left_top[0], p.left_bottom[0], v), right = mix(p.right_top[0], p.right_bottom[0], v);
      var y = mix(mix(p.left_top[1], p.left_bottom[1], v), mix(p.right_top[1], p.right_bottom[1], v), u);
      var gap = y > p.middle[1] ? (right - left) * .1 * (y - p.middle[1]) / Math.max(1, (p.left_bottom[1] + p.right_bottom[1]) / 2 - p.middle[1]) + (right - left) * .01 : 0;
      return [u < .5 ? mix(left, p.middle[0] - gap, u * 2) : mix(p.middle[0] + gap, right, u * 2 - 1), y];
    });
  }
  // O escudo, no lugar dele, com pelo menos 6 pontos para dar para reconhecer.
  function crest(img, box, p, art) {
    var where = trunk(p), best = [0, 0, 1e9], x, y, cx = (box[0] + box[2]) / 2, cy = (box[1] + box[3]) / 2;
    for (y = 0; y < SHIRT_TALL; y++) for (x = 0; x < WIDE; x++) {
      var q = where((x + .5) / WIDE, (y + .5) / SHIRT_TALL), far = Math.pow(q[0] - cx, 2) + Math.pow(q[1] - cy, 2);
      if (far < best[2]) best = [x, y, far];
    }
    var dot = [Math.abs(where(1, .5)[0] - where(0, .5)[0]) / WIDE, Math.abs(where(.5, 1)[1] - where(.5, 0)[1]) / SHIRT_TALL];
    var w = (box[2] - box[0]) / dot[0], h = (box[3] - box[1]) / dot[1], k = Math.min(10, Math.max(6, w, h)) / Math.max(w, h);
    w = Math.max(3, Math.round(w * k)); h = Math.max(3, Math.round(h * k));
    var left = Math.max(0, Math.min(WIDE - w, Math.round(best[0] + .5 - w / 2))), top = Math.max(0, Math.min(SHIRT_TALL - h, Math.round(best[1] + .5 - h / 2)));
    for (y = 0; y < h; y++) for (x = 0; x < w; x++) {
      var sum = [0, 0, 0];
      for (var j = 0; j < FINE; j++) for (var i = 0; i < FINE; i++) {
        var o = at(img, mix(box[0], box[2], (x + (i + .5) / FINE) / w) * img.width / 1000, mix(box[1], box[3], (y + (j + .5) / FINE) / h) * img.height / 1000);
        for (var c = 0; c < 3; c++) sum[c] += img.data[o + c];
      }
      art[(top + y) * WIDE + left + x] = sum.map(function (s) { return s / FINE / FINE; });
    }
  }

  // {front, back, shorts}: as cores [r, g, b] de cada ponto; shorts é null se fica na cor lisa.
  function cut(photo, ai) {
    function copy(img) { return new ImageData(new Uint8ClampedArray(img.data), img.width, img.height); }
    function erase(img, boxes) { boxes.forEach(function (box) { hide(img, box); }); return img; }
    var whole = copy(photo), clean;
    if (ai.use.erase) hide(whole, ai.erase);
    if (ai.use.cover) erase(whole, ai.cover);
    clean = ai.use.crest ? erase(copy(whole), [ai.crest]) : whole;
    var front = shirt(clean, ai.front);
    // As costas copiadas da frente nunca levam o patrocínio e o número dela.
    var back = ai.use.back ? shirt(clean, ai.back) : plainBack(ai.use.cover ? front : shirt(erase(copy(clean), ai.cover), ai.front));
    if (ai.use.crest) crest(whole, ai.crest, ai.front, front);
    return { front: front, back: back, shorts: ai.use.shorts ? shorts(clean, ai.shorts) : null };
  }

  // O que a IA respondeu, completo: a peça que ela não achou ganha um lugar para a pessoa poder marcar.
  function spec(id, r) {
    function copy(v) { return JSON.parse(JSON.stringify(v)); }
    var any = r.front || r.back || { left_top: [250, 350], right_top: [750, 350], left_bottom: [250, 900], right_bottom: [750, 900], middle: [500, 100] };
    var c = r.colors || {};
    return {
      id: id, front: copy(r.front || any), back: copy(r.back || any),
      shorts: copy(r.shorts || { left_top: [350, 600], right_top: [650, 600], left_bottom: [320, 850], right_bottom: [680, 850], middle: [500, 800] }),
      crest: copy(r.crest || [560, 300, 640, 400]), cover: copy(r.cover || []),
      erase: [mix(any.left_top[0], any.right_top[0], .15), any.left_top[1], mix(any.left_top[0], any.right_top[0], .85), mix(any.left_top[1], any.left_bottom[1], .35)].map(Math.round),
      use: { back: !!(r.front && r.back), shorts: !!r.shorts, crest: !!(r.front && r.crest), cover: true, erase: false },
      colors: { shirt: c.shirt || '#ffffff', collar: c.collar || c.shirt || '#ffffff', sleeve: c.sleeve || c.shirt || '#ffffff', cuff: c.cuff || c.sleeve || c.shirt || '#ffffff',
        shorts: c.shorts || '#ffffff', socks: c.socks || c.shirt || '#ffffff' }
    };
  }

  // Os pontos sobre a foto. changed() a cada movimento. Devolve draw(ai, peça, só ver).
  function editor(box, changed) {
    var svg = box.querySelector('svg'), ai = null, piece = 'front', dots = [];
    function path(p) { return [p.middle, p.right_top, p.right_bottom, p.left_bottom, p.left_top].map(function (q) { return q.join(','); }).join(' '); }
    function shortsPath(p) { return [p.left_top, p.right_top, p.right_bottom, p.middle, p.left_bottom].map(function (q) { return q.join(','); }).join(' '); }
    function corners(b) { return [[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]]].map(function (q) { return q.join(','); }).join(' '); }
    function outline() {
      svg.innerHTML = [['front', true, path], ['back', ai.use.back, path], ['shorts', ai.use.shorts, shortsPath], ['crest', ai.use.crest, corners], ['erase', ai.use.erase, corners]].map(function (row) {
        return row[1] ? '<polygon class="' + row[0] + (row[0] === piece ? ' on' : '') + '" points="' + row[2](ai[row[0]]) + '"/>' : '';
      }).join('');
      dots.forEach(function (dot) { var p = dot.read(); dot.el.style.left = p[0] / 10 + '%'; dot.el.style.top = p[1] / 10 + '%'; });
    }
    function add(name, read, write) {
      var el = document.createElement('button');
      el.type = 'button'; el.className = 'te-dot ' + piece; el.setAttribute('aria-label', 'Ponto ' + name + '. Arraste ou use as setas.');
      function move(x, y) { write(Math.max(0, Math.min(1000, Math.round(x))), Math.max(0, Math.min(1000, Math.round(y)))); outline(); changed(); }
      el.addEventListener('pointerdown', function (e) { e.preventDefault(); el.focus(); el.setPointerCapture(e.pointerId); });
      el.addEventListener('pointermove', function (e) {
        if (!el.hasPointerCapture(e.pointerId)) return;
        var r = box.getBoundingClientRect(); move((e.clientX - r.left) / r.width * 1000, (e.clientY - r.top) / r.height * 1000);
      });
      el.addEventListener('keydown', function (e) {
        var step = { ArrowLeft: [-4, 0], ArrowRight: [4, 0], ArrowUp: [0, -4], ArrowDown: [0, 4] }[e.key], p = read();
        if (step) { e.preventDefault(); move(p[0] + step[0], p[1] + step[1]); }
      });
      box.appendChild(el); dots.push({ el: el, read: read });
    }
    return function (next, which, locked) {
      dots.forEach(function (dot) { dot.el.remove(); }); dots = []; ai = next; piece = which;
      if (!ai) { svg.innerHTML = ''; return; }
      if (!locked && (piece === 'crest' || piece === 'erase')) {
        var b = ai[piece];
        add('do canto de cima, à esquerda', function () { return [b[0], b[1]]; }, function (x, y) { b[0] = Math.min(x, b[2] - 10); b[1] = Math.min(y, b[3] - 10); });
        add('do canto de baixo, à direita', function () { return [b[2], b[3]]; }, function (x, y) { b[2] = Math.max(x, b[0] + 10); b[3] = Math.max(y, b[1] + 10); });
      } else if (!locked) CORNERS.forEach(function (key) {
        add(NAMES[key], function () { return ai[piece][key]; }, function (x, y) { ai[piece][key] = [x, y]; });
      });
      outline();
    };
  }
  return { cut: cut, spec: spec, editor: editor };
})();
