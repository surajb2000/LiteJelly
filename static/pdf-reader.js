/* Lazy-loaded client-side PDF.js reader for LiteJelly Books (Apache-2.0 pdfjs-dist 3.11.174). */
(function () {
  'use strict';

  var libPromise = null;
  var activeDoc = null;
  var activeBookId = '';
  var activeLoadingTask = null;
  var activeLoadBookId = '';
  var activeDocPromise = null;
  var activeTasks = [];
  var activeObserver = null;
  var docSeq = 0;
  var renderSeq = 0;
  var MAX_WEBTOON_CANVASES = 10;
  var WEBTOON_ROOT_MARGIN = '600px 0px';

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

  function teardownObserver() {
    if (activeObserver) {
      try { activeObserver.disconnect(); } catch (e) {}
      activeObserver = null;
    }
  }

  function cancelActiveTasks() {
    while (activeTasks.length) {
      var t = activeTasks.pop();
      try { if (t && typeof t.cancel === 'function') { t.cancel(); } } catch (e) {}
    }
  }

  function removeTask(task) {
    var idx = activeTasks.indexOf(task);
    if (idx !== -1) { activeTasks.splice(idx, 1); }
  }

  function clearContainer(el) {
    while (el.firstChild) {
      var child = el.firstChild;
      if (child.tagName === 'CANVAS') {
        child.width = 0;
        child.height = 0;
      } else if (child.querySelectorAll) {
        var cvs = child.querySelectorAll('canvas');
        for (var i = 0; i < cvs.length; i++) {
          cvs[i].width = 0;
          cvs[i].height = 0;
        }
      }
      el.removeChild(child);
    }
  }

  function resetDoc() {
    docSeq += 1;
    teardownObserver();
    cancelActiveTasks();
    if (activeLoadingTask) {
      var lt = activeLoadingTask;
      activeLoadingTask = null;
      try { if (typeof lt.destroy === 'function') { lt.destroy(); } } catch (e) {}
    }
    activeLoadBookId = '';
    activeDocPromise = null;
    if (activeDoc) {
      var oldDoc = activeDoc;
      activeDoc = null;
      try { oldDoc.destroy(); } catch (e) {}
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
    if (activeDocPromise && activeLoadBookId === book.id) {
      return activeDocPromise;
    }
    resetDoc();
    var myDocSeq = docSeq;
    activeLoadBookId = book.id;
    var promise = ensurePdfJs().then(function (pdfjs) {
      if (myDocSeq !== docSeq) { return null; }
      var url = '/media/book/file?id=' + encodeURIComponent(book.id);
      var task = pdfjs.getDocument({
        url: url,
        withCredentials: true,
        isEvalSupported: false
      });
      activeLoadingTask = task;
      return task.promise.then(function (doc) {
        if (myDocSeq !== docSeq) {
          try { doc.destroy(); } catch (e) {}
          return null;
        }
        activeLoadingTask = null;
        activeDocPromise = null;
        activeLoadBookId = '';
        activeDoc = doc;
        activeBookId = book.id;
        return doc;
      });
    }).catch(function (err) {
      if (myDocSeq === docSeq) {
        activeLoadingTask = null;
        activeDocPromise = null;
        activeLoadBookId = '';
        throw err;
      }
      return null;
    });
    activeDocPromise = promise;
    return promise;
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

  function computePageScale(baseVp, stageBox, opts) {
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
    return Math.max(0.35, Math.min(3.0, scale));
  }

  function renderPageCanvas(doc, pageNum, stageBox, opts, seq) {
    var canvas = document.createElement('canvas');
    canvas.className = 'reader-pdf-canvas';
    canvas.setAttribute('aria-label', 'Page ' + pageNum);
    return doc.getPage(pageNum).then(function (page) {
      if (seq !== renderSeq || doc !== activeDoc) { return null; }
      var baseVp = page.getViewport({ scale: 1 });
      var scale = computePageScale(baseVp, stageBox, opts);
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
        removeTask(task);
        if (seq !== renderSeq || doc !== activeDoc) {
          canvas.width = 0;
          canvas.height = 0;
          return null;
        }
        return canvas;
      }).catch(function (err) {
        removeTask(task);
        canvas.width = 0;
        canvas.height = 0;
        if (err && err.name === 'RenderingCancelledException') { return null; }
        throw err;
      });
    });
  }

  function renderWebtoonVirtualized(doc, total, curPage, container, stageEl, stageBox, opts, seq) {
    return doc.getPage(1).then(function (firstPage) {
      if (seq !== renderSeq || doc !== activeDoc) { return; }
      var baseVp = firstPage.getViewport({ scale: 1 });
      var baseScale = computePageScale(baseVp, stageBox, { mode: 'webtoon', fit: opts.fit, double: false });
      var defaultVp = firstPage.getViewport({ scale: baseScale });
      var defaultW = Math.floor(defaultVp.width);
      var defaultH = Math.floor(defaultVp.height);

      clearContainer(container);
      var slots = [];
      for (var i = 1; i <= total; i++) {
        var slot = document.createElement('div');
        slot.className = 'reader-pdf-slot';
        slot.setAttribute('data-page', String(i));
        slot.setAttribute('role', 'img');
        slot.setAttribute('aria-label', 'Page ' + i);
        slot.style.width = defaultW + 'px';
        slot.style.height = defaultH + 'px';
        container.appendChild(slot);
        slots.push(slot);
      }

      if (curPage > 1 && slots[curPage - 1] && typeof slots[curPage - 1].scrollIntoView === 'function') {
        slots[curPage - 1].scrollIntoView({ block: 'start' });
      }

      var rendered = Object.create(null);
      var inMargin = Object.create(null);
      var queued = Object.create(null);
      var queue = [];
      var pumping = false;
      var touchCounter = 0;
      var centerPage = curPage;

      function isSlotInViewport(slotEl) {
        var rootRect = stageEl ? stageEl.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
        var r = slotEl.getBoundingClientRect();
        return r.bottom > rootRect.top && r.top < rootRect.bottom;
      }

      function computeCenterPage() {
        var rootRect = stageEl ? stageEl.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
        var rootMid = (rootRect.top + rootRect.bottom) / 2;
        var bestPage = centerPage;
        var bestDist = Infinity;
        var keys = Object.keys(rendered);
        for (var k = 0; k < keys.length; k++) {
          var pn = Number(keys[k]);
          var entry = rendered[pn];
          if (!entry) { continue; }
          var r = entry.slot.getBoundingClientRect();
          var dist = Math.abs(((r.top + r.bottom) / 2) - rootMid);
          if (dist < bestDist) {
            bestDist = dist;
            bestPage = pn;
          }
        }
        return bestPage;
      }

      function releaseSlotCanvas(pn) {
        var entry = rendered[pn];
        if (!entry) { return; }
        delete rendered[pn];
        try {
          entry.canvas.width = 0;
          entry.canvas.height = 0;
          if (entry.canvas.parentNode) {
            entry.canvas.parentNode.removeChild(entry.canvas);
          }
        } catch (e) {}
      }

      function evictFarCanvases() {
        var keys = Object.keys(rendered);
        if (keys.length <= MAX_WEBTOON_CANVASES) { return; }
        var anchor = computeCenterPage();
        var candidates = [];
        for (var k = 0; k < keys.length; k++) {
          var pn = Number(keys[k]);
          var entry = rendered[pn];
          if (!entry) { continue; }
          var offMargin = !inMargin[pn];
          var offScreen = !isSlotInViewport(entry.slot);
          if (!offMargin && !offScreen) { continue; }
          candidates.push({
            pageNum: pn,
            offMargin: offMargin ? 1 : 0,
            dist: Math.abs(pn - anchor),
            touch: entry.touch
          });
        }
        candidates.sort(function (a, b) {
          if (a.offMargin !== b.offMargin) { return b.offMargin - a.offMargin; }
          if (a.dist !== b.dist) { return b.dist - a.dist; }
          return a.touch - b.touch;
        });
        var excess = keys.length - MAX_WEBTOON_CANVASES;
        for (var c = 0; c < excess && c < candidates.length; c++) {
          releaseSlotCanvas(candidates[c].pageNum);
        }
      }

      function enqueue(pn) {
        if (rendered[pn] || queued[pn]) { return; }
        queued[pn] = true;
        queue.push(pn);
      }

      function pickNextPage() {
        var bestIdx = -1;
        var bestDist = Infinity;
        for (var idx = queue.length - 1; idx >= 0; idx--) {
          var pn = queue[idx];
          if (rendered[pn] || !inMargin[pn]) {
            delete queued[pn];
            queue.splice(idx, 1);
            continue;
          }
          var dist = Math.abs(pn - centerPage);
          if (dist < bestDist) {
            bestDist = dist;
            bestIdx = idx;
          }
        }
        if (bestIdx === -1) { return 0; }
        var next = queue.splice(bestIdx, 1)[0];
        delete queued[next];
        return next;
      }

      function pumpQueue() {
        if (pumping || seq !== renderSeq || doc !== activeDoc) { return; }
        var pn = pickNextPage();
        if (!pn) { return; }
        var slot = slots[pn - 1];
        if (!slot || !slot.isConnected) {
          pumpQueue();
          return;
        }
        pumping = true;
        renderPageCanvas(doc, pn, stageBox, { mode: 'webtoon', fit: opts.fit, double: false }, seq).then(function (cv) {
          pumping = false;
          if (!cv || seq !== renderSeq || doc !== activeDoc || !slot.isConnected) { return; }
          slot.style.width = cv.style.width;
          slot.style.height = cv.style.height;
          clearContainer(slot);
          slot.appendChild(cv);
          rendered[pn] = { slot: slot, canvas: cv, touch: ++touchCounter };
          evictFarCanvases();
          pumpQueue();
        }).catch(function () {
          pumping = false;
          if (seq === renderSeq && doc === activeDoc) { pumpQueue(); }
        });
      }

      if (typeof IntersectionObserver !== 'function') {
        var start = Math.max(1, curPage - 2);
        var end = Math.min(total, curPage + 2);
        for (var fp = start; fp <= end; fp++) {
          inMargin[fp] = true;
          enqueue(fp);
        }
        pumpQueue();
        return;
      }

      var observer = new IntersectionObserver(function (entries) {
        if (seq !== renderSeq || doc !== activeDoc) { return; }
        var sum = 0;
        var count = 0;
        for (var e = 0; e < entries.length; e++) {
          var ent = entries[e];
          var pn = Number(ent.target.getAttribute('data-page')) || 0;
          if (!pn) { continue; }
          if (ent.isIntersecting) {
            inMargin[pn] = true;
            sum += pn;
            count += 1;
            enqueue(pn);
          } else {
            delete inMargin[pn];
          }
        }
        if (count > 0) { centerPage = Math.round(sum / count); }
        evictFarCanvases();
        pumpQueue();
      }, { root: stageEl || null, rootMargin: WEBTOON_ROOT_MARGIN, threshold: 0.01 });
      activeObserver = observer;

      for (var s = 0; s < slots.length; s++) {
        observer.observe(slots[s]);
      }
      // Seed the initial page window immediately so first paint starts without waiting.
      var seedEnd = Math.min(total, curPage + 2);
      for (var sp = curPage; sp <= seedEnd; sp++) {
        inMargin[sp] = true;
        enqueue(sp);
      }
      pumpQueue();
    });
  }

  function render(opts) {
    var book = opts.book;
    var container = opts.container;
    var seq = ++renderSeq;
    teardownObserver();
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
      if (!doc || seq !== renderSeq) { return; }
      var total = doc.numPages || 1;
      if (typeof opts.onMeta === 'function') {
        opts.onMeta(total);
        extractOutline(doc).then(function (toc) {
          if (seq === renderSeq && doc === activeDoc && typeof opts.onOutline === 'function') {
            opts.onOutline(toc);
          }
        });
      }
      var curPage = Math.max(1, Math.min(total, Number(opts.page) || 1));
      var mode = opts.mode || 'single';
      var isDouble = mode === 'double' && curPage < total && !(opts.coverOffset && curPage === 1);

      if (mode === 'webtoon') {
        return renderWebtoonVirtualized(doc, total, curPage, container, stageEl, stageBox, opts, seq);
      }

      var pagesToDraw = isDouble
        ? (opts.direction === 'rtl' ? [curPage + 1, curPage] : [curPage, curPage + 1])
        : [curPage];

      return Promise.all(pagesToDraw.map(function (pn) {
        return renderPageCanvas(doc, pn, stageBox, { mode: mode, fit: opts.fit, double: isDouble }, seq);
      })).then(function (canvases) {
        if (seq !== renderSeq || doc !== activeDoc) { return; }
        clearContainer(container);
        canvases.forEach(function (cv) {
          if (cv) { container.appendChild(cv); }
        });
      });
    }).catch(function (err) {
      if (seq !== renderSeq) { return; }
      clearContainer(container);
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

  var thumbCache = Object.create(null);
  var thumbQueue = Promise.resolve();

  function renderThumbnail(bookId, maxWidth) {
    if (!bookId) { return Promise.resolve(''); }
    if (Object.prototype.hasOwnProperty.call(thumbCache, bookId)) {
      return Promise.resolve(thumbCache[bookId]);
    }
    var targetW = Math.max(120, Math.min(480, Number(maxWidth) || 360));
    var job = thumbQueue.then(function () {
      if (Object.prototype.hasOwnProperty.call(thumbCache, bookId)) {
        return thumbCache[bookId];
      }
      return ensurePdfJs().then(function (pdfjs) {
        var task = pdfjs.getDocument({
          url: '/media/book/file?id=' + encodeURIComponent(bookId),
          withCredentials: true,
          isEvalSupported: false,
          disableAutoFetch: true
        });
        return task.promise.then(function (doc) {
          return doc.getPage(1).then(function (page) {
            var base = page.getViewport({ scale: 1 });
            var scale = Math.max(0.25, Math.min(2.0, targetW / Math.max(1, base.width)));
            var vp = page.getViewport({ scale: scale });
            var canvas = document.createElement('canvas');
            canvas.width = Math.max(1, Math.round(vp.width));
            canvas.height = Math.max(1, Math.round(vp.height));
            var ctx = canvas.getContext('2d', { alpha: false });
            if (!ctx) { return ''; }
            ctx.fillStyle = '#ffffff';
            ctx.fillRect(0, 0, canvas.width, canvas.height);
            return page.render({ canvasContext: ctx, viewport: vp }).promise.then(function () {
              var dataUrl = canvas.toDataURL('image/jpeg', 0.82);
              canvas.width = 0;
              canvas.height = 0;
              thumbCache[bookId] = dataUrl;
              return dataUrl;
            });
          }).finally(function () {
            try { doc.destroy(); } catch (e) {}
            try { task.destroy(); } catch (e) {}
          });
        }).catch(function () {
          try { task.destroy(); } catch (e) {}
          thumbCache[bookId] = '';
          return '';
        });
      }).catch(function () {
        return '';
      });
    });
    thumbQueue = job.catch(function () {});
    return job;
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.pdfReader = {
    render: render,
    renderThumbnail: renderThumbnail,
    destroy: destroy
  };
})();
