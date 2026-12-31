// Uniformes do time (/temporada/<id>/uniformes) e as camisas dos cards (/temporada).
// Os dois modos terminam no mesmo lugar: a camisa aberta, um PNG de 128 x 256 com os pontos
// na posição em que o jogo os lê. O mapa (app/team_editor/kit.py: browser_map) diz, para cada
// ponto, a parte, quanto ele escurece o tecido, a coluna da estampa e a cor original.
(function () {
  var W = 128, H = 256, ZOOM = 4;
  var KEPT = 0, SHIRT = 1, COLLAR = 2, SHORTS = 3, SLEEVE = 4, SOCKS = 5, KEEPER = 6, KEEPER_COLLAR = 7, NUMBER = 8, EMPTY = 9;
  var GUIDE = [[SHIRT, 'Camisa', '#ef4444'], [COLLAR, 'Gola', '#f59e0b'], [SLEEVE, 'Mangas', '#3b82f6'], [SHORTS, 'Calção', '#22c55e'],
    [SOCKS, 'Meião', '#a855f7'], [KEEPER, 'Goleiro', '#14b8a6'], [KEEPER_COLLAR, 'Gola do goleiro', '#0f766e'], [KEPT, 'Não muda', '#4b5563']];
  // u: -16 a 15 (0 = meio da camisa); y: 0 a 29. Verdadeiro = segunda cor.
  var PATTERNS = {
    lisa: ['Lisa', function () { return false; }],
    listras: ['Listras em pé', function (u) { return Math.floor((u + 18) / 4) % 2 === 0; }],
    horizontal: ['Listras deitadas', function (u, y) { return Math.floor(y / 5) % 2 === 1; }],
    metade: ['Metade e metade', function (u) { return u < 0; }],
    faixa: ['Faixa no meio', function (u) { return u >= -4 && u < 4; }],
    peito: ['Faixa no peito', function (u, y) { return y >= 11 && y < 18; }],
    diagonal: ['Faixa diagonal', function (u, y) { return Math.abs(u - (14 - y)) < 4; }],
    xadrez: ['Xadrez', function (u, y) { return (Math.floor((u + 16) / 6) + Math.floor(y / 6)) % 2 === 0; }],
    laterais: ['Laterais', function (u) { return Math.abs(u) > 10; }]
  };
  function rgb(hex) { return [1, 3, 5].map(function (i) { return parseInt(hex.substr(i, 2), 16); }); }
  function canvasOf(w, h) { var c = document.createElement('canvas'); c.width = w; c.height = h; return c; }
  function image(url) {
    return new Promise(function (done) {
      if (!url) { done(null); return; }
      var img = new Image();
      img.onload = function () { done(img); };
      img.onerror = function () { done(null); };
      img.src = url;
    });
  }
  function pixels(source, w, h) {
    var c = canvasOf(w, h), g = c.getContext('2d', { willReadFrequently: true });
    g.drawImage(source, 0, 0);
    return g.getImageData(0, 0, w, h);
  }

  // Boneco: cada peça é um pedaço da camisa aberta, ampliado sem borrar.
  function mannequin(g, sheet, x, y, k, back, keeper) {
    function piece(sx, sy, w, h, dx, dy, dw, dh) { g.drawImage(sheet, sx, sy, w, h, x + dx * k, y + dy * k, (dw || w) * k, (dh || h) * k); }
    g.imageSmoothingEnabled = false;
    var left = keeper ? 64 : 0;
    // Mangas: a fatia de tecido inclinada para fora (as do goleiro ficam na parte de baixo da folha).
    [-1, 1].forEach(function (side) {
      g.save();
      g.translate(x + (side < 0 ? 9 : 35) * k, y + 1 * k);
      g.rotate(side * -.5);
      if (keeper) g.drawImage(sheet, 34, 184, 12, 7, (side < 0 ? -8 : 0) * k, 0, 8 * k, 15 * k);
      else g.drawImage(sheet, side < 0 ? 8 : 40, 66, 12, 14, (side < 0 ? -8 : 0) * k, 0, 8 * k, 13 * k);
      g.restore();
    });
    piece(0, 30, 32, 18, 8, 29, 28, 15);                                                          // calção
    if (back) { piece(left + 38, 5, 26, 25, 8, 0, 22.75, 30); piece(left, 5, 6, 25, 30.75, 0, 5.25, 30); }      // o alto das costas é calção
    else piece(left + 6, 0, 32, 30, 8, 0, 28, 30);
    g.fillStyle = '#c68863'; g.fillRect(x + 12 * k, y + 44 * k, 6 * k, 3 * k); g.fillRect(x + 26 * k, y + 44 * k, 6 * k, 3 * k);
    piece(4, 48, 12, 18, 11.5, 47, 7, 14); piece(4, 48, 12, 18, 25.5, 47, 7, 14);                  // meião
  }

  // Frente, costas e goleiro lado a lado, com o número na cor dele.
  function paint(canvas, sheet, number) {
    var g = canvas.getContext('2d'), k = 4;
    g.clearRect(0, 0, canvas.width, canvas.height);
    ['Frente', 'Costas', 'Goleiro'].forEach(function (label, n) {
      var x = 26 + n * 190;
      mannequin(g, sheet, x, 40, k, n === 1, n === 2);
      g.fillStyle = number; g.textAlign = 'center'; g.font = '800 ' + (n === 1 ? 56 : 18) + 'px system-ui,sans-serif';
      if (n === 1) g.fillText('10', x + 22 * k, 40 + 20 * k);
      else if (n === 0) g.fillText('10', x + 28 * k, 40 + 39 * k);
      g.fillStyle = '#9ca3af'; g.font = '14px system-ui,sans-serif'; g.fillText(label, x + 22 * k, 20);
    });
  }

  // O time de outra pessoa: os uniformes como foram salvos.
  document.querySelectorAll('canvas[data-kit-view]').forEach(function (canvas) {
    image(canvas.dataset.kitView).then(function (img) { if (img) paint(canvas, img, canvas.dataset.number); });
  });
  // Cards da temporada: só a camisa titular de frente.
  document.querySelectorAll('canvas[data-kit]').forEach(function (canvas) {
    image(canvas.dataset.kit).then(function (img) { if (img) mannequin(canvas.getContext('2d'), img, 10, 0, 1, false, false); });
  });

  var form = document.querySelector('[data-kit-editor]');
  if (!form) return;
  var script = document.querySelector('script[data-map]'), map = null, side = 'home', drawing = 0;
  function read(name) { return JSON.parse(form.querySelector('[data-' + name + ']').textContent); }
  var saved = read('design') || {}, flag = read('flag') || {};
  var first = flag.a || '#1d4ed8', second = flag.b || '#ffffff';
  if (first === second) second = first === '#ffffff' ? '#111827' : '#ffffff';
  function start(a, b) {
    return { mode: 'simple', pattern: 'lisa', shirt: a, shirt2: b, sleeve: a, collar: b, shorts: b, socks: a, keeper: '#f59e0b',
      number: b, place: 'chest', image: '', painted: '' };
  }
  var design = { home: Object.assign(start(first, second), saved.home), away: Object.assign(start(second, first), saved.away) };
  var sheets = { home: null, away: null };

  function part(i) { return map[i * 6]; }

  // Camisa aberta a partir das escolhas (o molde pintado, se houver, entra por cima das partes do time).
  function compose(kit) {
    return Promise.all([image(kit.image), kit.mode === 'advanced' ? image(kit.painted) : null]).then(function (loaded) {
      var out = new ImageData(W, H), d = out.data, colors = {}, number = rgb(kit.number);
      colors[COLLAR] = rgb(kit.collar); colors[SHORTS] = rgb(kit.shorts); colors[SLEEVE] = rgb(kit.sleeve);
      colors[SOCKS] = rgb(kit.socks); colors[KEEPER] = rgb(kit.keeper); colors[KEEPER_COLLAR] = [32, 32, 32];
      var shirt = rgb(kit.shirt), shirt2 = rgb(kit.shirt2), pattern = (PATTERNS[kit.pattern] || PATTERNS.lisa)[1];
      var art = loaded[0] && pixels(loaded[0], loaded[0].width, loaded[0].height), print = kit.place === 'print';
      for (var i = 0; i < W * H; i++) {
        var p = part(i), shade = map[i * 6 + 1] / 255, x = i % W, y = (i - x) / W, o = i * 4, color;
        if (p === EMPTY) continue;
        if (p === KEPT) color = [map[i * 6 + 3], map[i * 6 + 4], map[i * 6 + 5]];
        else if (p === NUMBER) color = number;
        else {
          var column = map[i * 6 + 2];
          color = (p === SHIRT ? (pattern(column - 16, y) ? shirt2 : shirt) : colors[p]).map(function (c) { return c * shade; });
          if (art) {
            var u = -1, v = -1, soft = .35 + .65 * shade;                      // a imagem escurece menos que o tecido
            if (print && x < 64 && (p === SHIRT || p === COLLAR)) { u = column; v = y; }
            if (!print && p === SHIRT) { u = x - (22 - (art.width >> 1)); v = y - 11; }
            if (u >= 0 && v >= 0 && u < art.width && v < art.height) {
              var q = (v * art.width + u) * 4, a = art.data[q + 3] / 255;
              color = color.map(function (c, n) { return art.data[q + n] * soft * a + c * (1 - a); });
            }
          }
        }
        d[o] = color[0]; d[o + 1] = color[1]; d[o + 2] = color[2]; d[o + 3] = 255;
      }
      if (loaded[1]) {
        var painted = pixels(loaded[1], W, H).data;
        for (i = 0; i < W * H; i++) {
          p = part(i); o = i * 4;
          if (p >= SHIRT && p <= KEEPER_COLLAR && painted[o + 3] > 127) for (var n = 0; n < 3; n++) d[o + n] = painted[o + n];
        }
      }
      var canvas = canvasOf(W, H);
      canvas.getContext('2d').putImageData(out, 0, 0);
      return canvas;
    });
  }

  function preview(sheet) {
    paint(form.querySelector('[data-preview]'), sheet, design[side].number);
    var open = form.querySelector('[data-sheet]').getContext('2d');
    open.clearRect(0, 0, W, H); open.drawImage(sheet, 0, 0);
  }
  function refresh() {
    var turn = ++drawing;
    return compose(design[side]).then(function (sheet) {
      if (turn !== drawing) return;
      sheets[side] = sheet; preview(sheet);
    });
  }
  function show() {
    var kit = design[side], advanced = kit.mode === 'advanced';
    form.querySelectorAll('[data-side]').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.side === side); });
    form.querySelectorAll('[data-mode]').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.mode === kit.mode); });
    form.querySelectorAll('[data-panel]').forEach(function (p) { p.hidden = p.dataset.panel !== kit.mode; });
    form.querySelectorAll('[data-field]').forEach(function (f) { f.value = kit[f.dataset.field]; });
    form.querySelector('[data-image-clear]').hidden = !kit.image;
    form.querySelector('[data-painted-clear]').hidden = !kit.painted;
    form.querySelector('[data-painted-note]').textContent = kit.painted ? 'Vale o molde enviado.' : 'Nenhum molde enviado: vale o uniforme do modo simples.';
    form.querySelector('[data-title]').textContent = (side === 'home' ? 'Uniforme 1' : 'Uniforme 2') + (advanced && kit.painted ? ' (molde pintado)' : '');
    return refresh();
  }

  function shrinkTo(bitmap, maxW, maxH, cover) {
    // Reduz pela metade várias vezes: de uma vez só, os traços finos somem.
    var w = bitmap.width, h = bitmap.height, sx = 0, sy = 0, sw = w, sh = h;
    if (cover) { var r = Math.max(maxW / w, maxH / h); sw = maxW / r; sh = maxH / r; sx = (w - sw) / 2; sy = 0; }
    var k = cover ? 1 : Math.min(maxW / w, maxH / h), tw = cover ? maxW : Math.max(1, Math.round(w * k)), th = cover ? maxH : Math.max(1, Math.round(h * k));
    var now = canvasOf(Math.max(tw, Math.min(1024, Math.round(sw))), 1);
    now.height = Math.max(th, Math.round(now.width * sh / sw));
    now.getContext('2d').drawImage(bitmap, sx, sy, sw, sh, 0, 0, now.width, now.height);
    while (now.width > tw || now.height > th) {
      var next = canvasOf(Math.max(tw, now.width >> 1), Math.max(th, now.height >> 1)), g = next.getContext('2d');
      g.imageSmoothingQuality = 'high'; g.drawImage(now, 0, 0, next.width, next.height);
      now = next;
    }
    return now;
  }
  // Tira a borda transparente, para o escudo ocupar o espaço todo.
  function trim(bitmap) {
    var c = shrinkTo(bitmap, Math.min(512, bitmap.width), Math.min(512, bitmap.height)), d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
    var x0 = c.width, y0 = c.height, x1 = -1, y1 = -1;
    for (var i = 3; i < d.length; i += 4) if (d[i] > 12) {
      var x = (i >> 2) % c.width, y = Math.floor((i >> 2) / c.width);
      x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y);
    }
    if (x1 < 0) return c;
    var out = canvasOf(x1 - x0 + 1, y1 - y0 + 1);
    out.getContext('2d').drawImage(c, -x0, -y0);
    return out;
  }
  var originals = { home: null, away: null };
  function setImage(kit, source) {
    kit.image = (kit.place === 'print' ? shrinkTo(source, 32, 30, true) : shrinkTo(trim(source), 18, 14)).toDataURL('image/png');
  }
  function complain(input, text) { input.value = ''; input.setCustomValidity(text); input.reportValidity(); setTimeout(function () { input.setCustomValidity(''); }, 4000); }
  function save(canvas, name) {
    canvas.toBlob(function (blob) {
      var a = document.createElement('a');
      a.href = URL.createObjectURL(blob); a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 5000);
    }, 'image/png');
  }
  function enlarge(sheet) {
    var big = canvasOf(W * ZOOM, H * ZOOM), g = big.getContext('2d');
    g.imageSmoothingEnabled = false; g.drawImage(sheet, 0, 0, big.width, big.height);
    return big;
  }
  function guide() {
    var out = new ImageData(W, H), color = {};
    GUIDE.forEach(function (row) { color[row[0]] = rgb(row[2]); });
    for (var i = 0; i < W * H; i++) {
      var p = part(i); if (p === EMPTY) continue;
      var c = color[p === NUMBER ? KEPT : p]; out.data.set([c[0], c[1], c[2], 255], i * 4);
    }
    var canvas = canvasOf(W, H); canvas.getContext('2d').putImageData(out, 0, 0);
    return canvas;
  }

  Object.keys(PATTERNS).forEach(function (key) { form.querySelector('[data-field=pattern]').add(new Option(PATTERNS[key][0], key)); });
  form.querySelector('[data-legend]').innerHTML = GUIDE.map(function (row) { return '<span><i style="background:' + row[2] + '"></i>' + row[1] + '</span>'; }).join('');
  form.querySelectorAll('[data-side]').forEach(function (b) { b.addEventListener('click', function () { side = b.dataset.side; show(); }); });
  form.querySelectorAll('[data-mode]').forEach(function (b) { b.addEventListener('click', function () { design[side].mode = b.dataset.mode; show(); }); });
  form.querySelectorAll('[data-field]').forEach(function (f) {
    f.addEventListener('input', function () {
      var kit = design[side];
      kit[f.dataset.field] = f.value;
      if (f.dataset.field === 'place' && kit.image) {
        if (originals[side]) setImage(kit, originals[side]);
        else image(kit.image).then(function (img) { if (img) { setImage(kit, img); refresh(); } });
      }
      refresh();
    });
  });
  form.querySelector('[data-image]').addEventListener('change', function () {
    var input = this, kit = design[side], at = side;
    input.setCustomValidity('');
    if (!input.files[0]) return;
    createImageBitmap(input.files[0]).then(function (bitmap) { originals[at] = bitmap; setImage(kit, bitmap); input.value = ''; show(); })
      .catch(function () { complain(input, 'Não foi possível abrir essa imagem.'); });
  });
  form.querySelector('[data-image-clear]').addEventListener('click', function () { design[side].image = ''; originals[side] = null; show(); });
  form.querySelector('[data-template]').addEventListener('click', function () { save(enlarge(sheets[side]), 'molde-' + form.dataset.name + '-' + (side === 'home' ? 1 : 2) + '.png'); });
  form.querySelector('[data-guide]').addEventListener('click', function () { save(enlarge(guide()), 'guia-das-partes.png'); });
  form.querySelector('[data-painted]').addEventListener('change', function () {
    var input = this, kit = design[side];
    input.setCustomValidity('');       // o aviso do arquivo anterior não pode segurar o Salvar
    if (!input.files[0]) return;
    createImageBitmap(input.files[0]).then(function (bitmap) {
      if (bitmap.width * 2 !== bitmap.height || bitmap.width < W || bitmap.width % W) {
        complain(input, 'O molde precisa manter o tamanho: ' + W * ZOOM + ' x ' + H * ZOOM + ' pontos (veio com ' + bitmap.width + ' x ' + bitmap.height + ').');
        return;
      }
      // Média de cada quadrado do molde: volta exatamente ao ponto do jogo.
      var n = bitmap.width / W, from = pixels(bitmap, bitmap.width, bitmap.height).data, out = new ImageData(W, H);
      for (var y = 0; y < H; y++) for (var x = 0; x < W; x++) {
        var sum = [0, 0, 0], weight = 0, o = (y * W + x) * 4;
        for (var v = 0; v < n; v++) for (var u = 0; u < n; u++) {
          var i = ((y * n + v) * bitmap.width + x * n + u) * 4, a = from[i + 3];
          weight += a; for (var c = 0; c < 3; c++) sum[c] += from[i + c] * a;
        }
        if (weight) for (c = 0; c < 3; c++) out.data[o + c] = Math.round(sum[c] / weight);
        out.data[o + 3] = weight / (n * n) > 127 ? 255 : 0;
      }
      var canvas = canvasOf(W, H); canvas.getContext('2d').putImageData(out, 0, 0);
      kit.painted = canvas.toDataURL('image/png'); input.value = ''; show();
    }).catch(function () { complain(input, 'Não foi possível abrir essa imagem.'); });
  });
  form.querySelector('[data-painted-clear]').addEventListener('click', function () { design[side].painted = ''; show(); });
  form.addEventListener('submit', function (e) {
    if (form.dataset.sent) return;
    e.preventDefault();
    Promise.all(['home', 'away'].map(function (key, n) {
      return compose(design[key]).then(function (sheet) {
        return new Promise(function (done) {
          sheet.toBlob(function (blob) {
            var files = new DataTransfer();
            files.items.add(new File([blob], key + '.png', { type: 'image/png' }));
            form.elements['uniforme' + (n + 1)].files = files.files; done();
          }, 'image/png');
        });
      });
    })).then(function () {
      form.elements.desenho.value = JSON.stringify(design);
      form.dataset.sent = '1'; form.submit();
    });
  });
  fetch(script.dataset.map).then(function (r) { if (!r.ok) throw r; return r.arrayBuffer(); }).then(function (buffer) {
    map = new Uint8Array(buffer);
    var button = form.querySelector('[data-save]'); if (button) button.disabled = false;
    return show();
  }).catch(function () { form.querySelector('[data-title]').textContent = 'O molde do uniforme não carregou. Recarregue a página.'; });
})();
