/* Lazy-loaded client-side PDF.js reader for LiteJelly Books (Apache-2.0 pdfjs-dist 3.11.174). */
(function () {
  'use strict';

  var libPromise = null;
  var activeDoc = null;
  var activeBookId = '';
  var activeTasks = [];
  var renderSeq = 0;

  function ensurePdfJs() {
    if (window.pdfjsLib) {
      if (!window.pdfjsLib.GlobalWorkerOptions.workerSrc) {
        window.pdfjsLib.GlobalWorkerOptions.workerSrc = '/static/vendor/pdfjs/pdf.worker.min.js';
      }
      return Promise.resolve(window.pdfjsLib);
    }
    if (libPromise) { return libPromise; }
    libPromise = new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = '/static/vendor/pdfjs/pdf.min.js';
      s.async = true;
      s.onload = function () {
        if (!window.pdfjsLib) {
          libPromise = null;
          reject(new Error('pdf.js failed to initialize'));
          return;
        }
        window.pdfjsLib.GlobalWorkerOptions.workerSrc = '/static/vendor/pdfjs/pdf.worker.min.js';
        resolve(window.pdfjsLib);
      };
      s.onerror = function () {
        libPromise = null;
        reject(new Error('Failed to load pdf.js'));
      };
      document.head.appendChild(s);
    });
    return libPromise;
  }

  function cancelActiveTasks() {
    while (activeTasks.length) {
      var t = activeTasks.pop();
      try { if (t && typeof t.cancel === 'function') { t.cancel(); } } catch (e) {}
    }
  }

  function resetDoc() {
    cancelActiveTasks();
    if (activeDoc) {
      try { activeDoc.destroy(); } catch (e) {}
      activeDoc = null;
    }
    activeBookId = '';
  }

  function destroy() {
    renderSeq += 1;
    resetDoc();
  }

  function loadDocument(book) {
    if (activeDoc && activeBookId === book.id) {
      return Promise.resolve(activeDoc);
    }
    resetDoc();
    return ensurePdfJs().then(function (pdfjs) {
      var url = '/media/book/file?id=' + encodeURIComponent(book.id);
      var task = pdfjs.getDocument({
        url: url,
        withCredentials: true
      });
      return task.promise.then(function (doc) {
        activeDoc = doc;
        activeBookId = book.id;
        return doc;
      });
    });
  }

  function extractOutline(doc) {
    return doc.getOutline().then(function (outline) {
      if (!outline || !outline.length) { return []; }
      var entries = [];
      function walk(items, depth) {
        var p = Promise.resolve();
        items.forEach(function (item) {
          p = p.then(function () {
            var destPromise = typeof item.dest === 'string'
              ? doc.getDestination(item.dest)
              : Promise.resolve(item.dest);
            return destPromise.then(function (dest) {
              if (!dest || !dest[0]) { return; }
              return doc.getPageIndex(dest[0]).then(function (idx) {
                var prefix = depth > 0 ? new Array(depth + 1).join('\u00b7 ') : '';
                entries.push({ chapter: idx + 1, title: prefix + (item.title || ('Page ' + (idx + 1))) });
              }).catch(function () {});
            }).catch(function () {});
          }).then(function () {
            if (item.items && item.items.length && depth < 2) {
              return walk(item.items, depth + 1);
            }
          });
        });
        return p;
      }
      return walk(outline, 0).then(function () { return entries; });
    }).catch(function () { return []; });
  }

  function renderPageCanvas(doc, pageNum, stageBox, opts, seq) {
    var canvas = document.createElement('canvas');
    canvas.className = 'reader-pdf-canvas';
    canvas.setAttribute('aria-label', 'Page ' + pageNum);
    return doc.getPage(pageNum).then(function (page) {
      if (seq !== renderSeq) { return null; }
      var baseVp = page.getViewport({ scale: 1 });
      var fit = opts.fit || 'screen';
      var isDouble = !!opts.double;
      var maxW = Math.max(240, (stageBox.w - (isDouble ? 40 : 28)) / (isDouble ? 2 : 1));
      var maxH = Math.max(240, stageBox.h - 24);
      var scale;
      if (fit === 'width' || opts.mode === 'webtoon') {
        scale = maxW / baseVp.width;
      } else if (fit === 'orig') {
        scale = 1.25;
      } else {
        scale = Math.min(maxW / baseVp.width, maxH / baseVp.height);
      }
      scale = Math.max(0.35, Math.min(3.0, scale));
      var dpr = Math.min(2, window.devicePixelRatio || 1);
      var cssVp = page.getViewport({ scale: scale });
      var drawVp = page.getViewport({ scale: scale * dpr });
      canvas.width = Math.floor(drawVp.width);
      canvas.height = Math.floor(drawVp.height);
      canvas.style.width = Math.floor(cssVp.width) + 'px';
      canvas.style.height = Math.floor(cssVp.height) + 'px';
      var ctx = canvas.getContext('2d', { alpha: false });
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      var task = page.render({ canvasContext: ctx, viewport: drawVp });
      activeTasks.push(task);
      return task.promise.then(function () {
        if (seq !== renderSeq) { return null; }
        return canvas;
      }).catch(function (err) {
        if (err && err.name === 'RenderingCancelledException') { return null; }
        throw err;
      });
    });
  }

  function render(opts) {
    var book = opts.book;
    var container = opts.container;
    var seq = ++renderSeq;
    cancelActiveTasks();

    var stageEl = document.getElementById('reader-stage');
    var stageRect = stageEl ? stageEl.getBoundingClientRect() : { width: window.innerWidth, height: window.innerHeight };
    var stageBox = {
      w: Math.max(320, stageRect.width || window.innerWidth),
      h: Math.max(320, (stageRect.height || window.innerHeight) - 136)
    };

    var loading = document.createElement('p');
    loading.className = 'reader-pdf-loading';
    loading.textContent = 'Opening PDF\u2026';
    if (!container.firstChild) {
      container.appendChild(loading);
    }

    return loadDocument(book).then(function (doc) {
      if (seq !== renderSeq) { return; }
      var total = doc.numPages || 1;
      if (typeof opts.onMeta === 'function') {
        opts.onMeta(total);
        extractOutline(doc).then(function (toc) {
          if (seq === renderSeq && typeof opts.onOutline === 'function') {
            opts.onOutline(toc);
          }
        });
      }
      var curPage = Math.max(1, Math.min(total, Number(opts.page) || 1));
      var mode = opts.mode || 'single';
      var isDouble = mode === 'double' && curPage < total && !(opts.coverOffset && curPage === 1);
      var pagesToDraw = [];
      if (mode === 'webtoon') {
        for (var i = 1; i <= total; i++) { pagesToDraw.push(i); }
      } else if (isDouble) {
        pagesToDraw = opts.direction === 'rtl' ? [curPage + 1, curPage] : [curPage, curPage + 1];
      } else {
        pagesToDraw = [curPage];
      }

      if (mode === 'webtoon') {
        while (container.firstChild) { container.removeChild(container.firstChild); }
        var chain = Promise.resolve();
        pagesToDraw.forEach(function (pn) {
          chain = chain.then(function () {
            if (seq !== renderSeq) { return; }
            return renderPageCanvas(doc, pn, stageBox, { mode: mode, fit: opts.fit, double: false }, seq).then(function (cv) {
              if (cv && seq === renderSeq) { container.appendChild(cv); }
            });
          });
        });
        return chain;
      }

      return Promise.all(pagesToDraw.map(function (pn) {
        return renderPageCanvas(doc, pn, stageBox, { mode: mode, fit: opts.fit, double: isDouble }, seq);
      })).then(function (canvases) {
        if (seq !== renderSeq) { return; }
        while (container.firstChild) { container.removeChild(container.firstChild); }
        canvases.forEach(function (cv) {
          if (cv) { container.appendChild(cv); }
        });
      });
    }).catch(function (err) {
      if (seq !== renderSeq) { return; }
      while (container.firstChild) { container.removeChild(container.firstChild); }
      var box = document.createElement('div');
      box.className = 'reader-pdf-notice';
      var h = document.createElement('h3');
      h.textContent = 'Could not open PDF';
      var p = document.createElement('p');
      p.textContent = (err && err.message) ? err.message : 'The PDF file could not be rendered in this browser.';
      box.appendChild(h);
      box.appendChild(p);
      container.appendChild(box);
    });
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.pdfReader = {
    render: render,
    destroy: destroy
  };
})();
