(function () {
  'use strict';

  var MAX_UPLOAD_BYTES = 120 * 1024 * 1024;
  var PDF_TEXT_MAX_PAGES = 60;
  var PDF_SCAN_MAX_PAGES = 30;
  var PDF_TEXT_MAX_BYTES = 50 * 1024 * 1024;
  var PDF_SCAN_MAX_BYTES = 30 * 1024 * 1024;
  var mobileQuery = window.matchMedia('(max-width: 760px)');
  var touchQuery = window.matchMedia('(pointer: coarse)');

  function syncEnvironment() {
    var root = document.documentElement;
    root.classList.toggle('is-mobile', mobileQuery.matches);
    root.classList.toggle('is-touch', touchQuery.matches);
  }

  function onMediaChange(query, handler) {
    if (typeof query.addEventListener === 'function') {
      query.addEventListener('change', handler);
    } else if (typeof query.addListener === 'function') {
      query.addListener(handler);
    }
  }

  syncEnvironment();
  onMediaChange(mobileQuery, syncEnvironment);
  onMediaChange(touchQuery, syncEnvironment);

  var progress = document.getElementById('progress');
  var fileWarning = document.getElementById('fileWarning');
  var overlay = document.getElementById('processOverlay');
  var overlayTitle = document.getElementById('processTitle');
  var overlayDetail = document.getElementById('processDetail');
  var overlayTime = document.getElementById('processTime');
  var overlayBar = document.getElementById('processBar');
  var cancelBtn = document.getElementById('cancelProcess');
  var uploadWarningOverlay = document.getElementById('uploadWarningOverlay');
  var uploadWarningClose = document.getElementById('uploadWarningClose');
  var clientWarningOverlay = document.getElementById('clientWarningOverlay');
  var clientWarningDetail = document.getElementById('clientWarningDetail');
  var clientWarningClose = document.getElementById('clientWarningClose');

  var state = {
    controller: null,
    jobId: newJobId(),
    processing: false,
    started: 0,
    timer: null,
    pollTimer: null,
    progDone: 0,
    progTotal: 0,
    progStage: '',
    progMsg: ''
  };

  function newJobId() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    return 'job-' + Date.now() + '-' + Math.random().toString(36).slice(2, 10);
  }

  function tooLarge(file) {
    return !!file && file.size > MAX_UPLOAD_BYTES;
  }

  function warningMessage(file) {
    var mb = (file.size / 1048576).toFixed(1);
    return '파일이 너무 큽니다. 현재 ' + mb + 'MB입니다. 최대 120MB까지 업로드할 수 있습니다.';
  }

  function isPdf(file) {
    return !!file && (file.type === 'application/pdf' || /\.pdf$/i.test(file.name || ''));
  }

  function mbText(bytes) {
    return (bytes / 1048576).toFixed(1);
  }

  function pdfLimitMessage(info) {
    // 용량 초과만 차단한다. 쪽수 초과는 부분 분석으로 진행한다.
    if (info.isText) {
      if (info.bytes > PDF_TEXT_MAX_BYTES) {
        return 'PDF는 최대 50MB까지 업로드할 수 있습니다. 이 파일은 '
          + mbText(info.bytes) + 'MB입니다.';
      }
    } else {
      if (info.bytes > PDF_SCAN_MAX_BYTES) {
        return '스캔 PDF는 OCR 기준 최대 30MB까지 업로드할 수 있습니다. 이 파일은 '
          + mbText(info.bytes) + 'MB입니다.';
      }
    }
    return '';
  }

  function pdfPartialMessage(info) {
    if (info.isText && info.pages > PDF_TEXT_MAX_PAGES) {
      return '텍스트 PDF가 ' + info.pages + '쪽입니다. 앞 ' + PDF_TEXT_MAX_PAGES
        + '쪽까지만 분석하고 나머지는 검증되지 않습니다. 계속하시겠습니까?';
    }
    if (!info.isText && info.pages > PDF_SCAN_MAX_PAGES) {
      return '스캔 PDF가 ' + info.pages + '쪽입니다. OCR은 앞 ' + PDF_SCAN_MAX_PAGES
        + '쪽까지만 분석하고 나머지는 검증되지 않습니다. 계속하시겠습니까?';
    }
    return '';
  }

  function showClientWarning(message) {
    if (clientWarningOverlay && clientWarningDetail) {
      clientWarningDetail.textContent = message;
      clientWarningOverlay.hidden = false;
    } else {
      window.alert(message);
    }
    var fileInput = document.querySelector('#uploadForm input[type="file"]');
    if (fileInput) { fileInput.value = ''; }
    if (fileName) { fileName.hidden = true; }
    hideFileWarning();
  }

  function readFileAsArrayBuffer(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onerror = function () {
        reject(reader.error || new Error('파일을 읽지 못했습니다.'));
      };
      reader.onload = function () { resolve(reader.result); };
      reader.readAsArrayBuffer(file);
    });
  }

  function inspectPdf(file) {
    return readFileAsArrayBuffer(file).then(function (buffer) {
      if (!window.pdfjsLib || typeof window.pdfjsLib.getDocument !== 'function') {
        throw new Error('PDF 검사 라이브러리를 사용할 수 없습니다.');
      }
      window.pdfjsLib.GlobalWorkerOptions.workerSrc = '/js/pdf.worker.min.js';
      return window.pdfjsLib.getDocument({ data: buffer }).promise;
    }).then(function (pdf) {
      var total = pdf.numPages;
      var indexes = [];
      [0, Math.floor(total / 4), Math.floor(total / 2),
        Math.floor((total * 3) / 4), total - 1].forEach(function (index) {
        if (index >= 0 && index < total && indexes.indexOf(index) < 0) {
          indexes.push(index);
        }
      });
      var samples = 0;
      var textPages = 0;
      var chain = Promise.resolve();
      indexes.forEach(function (index) {
        chain = chain.then(function () {
          return pdf.getPage(index + 1).then(function (page) {
            return page.getTextContent().then(function (content) {
              var chars = 0;
              content.items.forEach(function (item) {
                if (item && item.str) { chars += item.str.length; }
              });
              if (chars >= 20) { textPages += 1; }
              samples += 1;
              if (typeof page.cleanup === 'function') { page.cleanup(); }
            });
          });
        });
      });
      return chain.then(function () {
        var result = {
          pages: total,
          isText: samples > 0 && textPages * 2 > samples,
          bytes: file.size
        };
        pdf.destroy();
        return result;
      }).catch(function (error) {
        try { pdf.destroy(); } catch (ignored) { /* no-op */ }
        throw error;
      });
    });
  }

  function showFileWarning(message) {
    if (!fileWarning) { return; }
    fileWarning.textContent = message;
    fileWarning.hidden = false;
  }

  function hideFileWarning() {
    if (!fileWarning) { return; }
    fileWarning.hidden = true;
    fileWarning.textContent = '';
  }

  function cancelUrl() {
    return '/verify/cancel?jobId=' + encodeURIComponent(state.jobId);
  }

  function sendCancel() {
    if (!state.jobId) { return; }
    var url = cancelUrl();
    try {
      if (navigator.sendBeacon) { navigator.sendBeacon(url); }
    } catch (ignored) { /* fallback below */ }
    try {
      fetch(url, { method: 'POST', keepalive: true, credentials: 'same-origin' })
        .catch(function () { /* 화면은 이미 취소로 처리 */ });
    } catch (ignored) { /* no-op */ }
  }

  function updateTimer() {
    if (!state.processing) { return; }
    var seconds = Math.max(0, Math.floor((Date.now() - state.started) / 1000));
    if (state.progTotal > 0) {
      var pct = Math.min(100, Math.round((state.progDone / state.progTotal) * 100));
      if (overlayTime) {
        overlayTime.textContent = seconds + '초 경과 · '
          + state.progDone + ' / ' + state.progTotal + '쪽 (' + pct + '%)';
      }
      if (overlayBar) {
        overlayBar.style.width = Math.max(4, Math.min(99, pct)) + '%';
      }
      return;
    }
    if (overlayTime) {
      overlayTime.textContent = seconds + '초 경과'
        + (state.progMsg ? ' · ' + state.progMsg : '');
    }
    if (overlayBar) {
      var soft = Math.max(6, Math.min(88, Math.round(88 * (1 - Math.exp(-seconds / 45)))));
      overlayBar.style.width = soft + '%';
    }
  }

  function pollProgress() {
    if (!state.processing || !state.jobId) { return; }
    fetch('/verify/progress?jobId=' + encodeURIComponent(state.jobId), {
      method: 'GET',
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    }).then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (info) {
      if (!state.processing || !info) { return; }
      var total = Number(info.total || 0);
      var done = Number(info.done || 0);
      state.progStage = info.stage || '';
      state.progMsg = info.message || '';
      if (total > 0) {
        state.progTotal = total;
        state.progDone = done;
        var pct = Math.min(100, Math.round((done / total) * 100));
        if (overlayTitle) { overlayTitle.textContent = '스캔 PDF를 OCR로 읽고 있습니다'; }
        if (overlayDetail) {
          overlayDetail.textContent = done > 0
            ? ('총 ' + total + '쪽 중 ' + done + '쪽 완료 (' + pct + '%) · 계속 진행 중입니다.')
            : ('총 ' + total + '쪽 OCR을 시작했습니다. 첫 페이지 처리 중입니다.');
        }
        updateTimer();
      } else if (info.message && overlayDetail) {
        overlayDetail.textContent = info.message;
      }
    }).catch(function () { /* 일시적 폴링 오류는 무시 */ }).finally(function () {
      if (state.processing) {
        state.pollTimer = setTimeout(pollProgress, 2000);
      }
    });
  }

  function showOverlay(fileName) {
    if (!overlay) { return; }
    overlay.hidden = false;
    if (overlayTitle) { overlayTitle.textContent = '카탈로그를 읽고 있습니다'; }
    if (overlayDetail) {
      overlayDetail.textContent = (fileName ? fileName + ' · ' : '')
        + '스캔 PDF의 OCR은 시간이 걸릴 수 있습니다.';
    }
    if (overlayBar) {
      overlayBar.style.width = '6%';
      overlayBar.classList.add('is-live');
    }
    if (cancelBtn) {
      cancelBtn.hidden = false;
      cancelBtn.disabled = false;
      cancelBtn.textContent = '처리 취소';
    }
    state.processing = true;
    state.started = Date.now();
    state.progDone = 0;
    state.progTotal = 0;
    state.progStage = '';
    state.progMsg = '';
    updateTimer();
    clearInterval(state.timer);
    clearTimeout(state.pollTimer);
    state.timer = setInterval(updateTimer, 1000);
    state.pollTimer = setTimeout(pollProgress, 1500);
  }

  function showChecking(fileName) {
    showOverlay(fileName);
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
    if (overlayTitle) { overlayTitle.textContent = 'PDF 정보를 확인하고 있습니다'; }
    if (overlayDetail) {
      overlayDetail.textContent = (fileName ? fileName + ' · ' : '')
        + '쪽수와 텍스트/스캔 유형을 확인합니다.';
    }
    if (cancelBtn) { cancelBtn.hidden = true; }
  }

  function hideOverlay() {
    state.processing = false;
    clearInterval(state.timer);
    clearTimeout(state.pollTimer);
    state.timer = null;
    state.pollTimer = null;
    if (overlayBar) { overlayBar.classList.remove('is-live'); }
    if (overlay) { overlay.hidden = true; }
    if (cancelBtn) { cancelBtn.hidden = false; }
  }

  function resetButton(form) {
    if (!form) { return; }
    var btn = form.querySelector('button[type="submit"]');
    if (btn && btn.dataset.label) {
      btn.disabled = false;
      btn.textContent = btn.dataset.label;
      delete btn.dataset.label;
    }
  }

  function startUpload(form) {
    var fileInput = form.querySelector('input[type="file"]');
    var file = fileInput && fileInput.files && fileInput.files[0];
    if (!file) { return; }

    state.jobId = newJobId();
    var fd = new FormData(form);
    fd.set('jobId', state.jobId);
    state.controller = new AbortController();

    showOverlay(file.name);
    var btn = form.querySelector('button[type="submit"]');
    if (btn) {
      btn.dataset.label = btn.textContent;
      btn.disabled = true;
      btn.textContent = '처리 중…';
    }

    fetch(form.action, {
      method: 'POST',
      body: fd,
      signal: state.controller.signal,
      credentials: 'same-origin'
    }).then(function (response) {
      if (!response.ok) {
        sendCancel();
        throw new Error('서버 응답 ' + response.status);
      }
      return response.text();
    }).then(function (html) {
      hideOverlay();
      document.open();
      document.write(html);
      document.close();
    }).catch(function (error) {
      if (error && error.name === 'AbortError') { return; }
      hideOverlay();
      resetButton(form);
      showFileWarning('처리 중 오류가 발생했습니다: ' + (error && error.message ? error.message : error));
    });
  }

  function startFetchUrl(form) {
    if (state.processing) { return; }
    var urlInput = form.querySelector('input[name="url"]');
    var urlValue = urlInput ? urlInput.value.trim() : '';
    if (!urlValue) { return; }

    state.jobId = newJobId();
    var fd = new FormData(form);
    fd.set('jobId', state.jobId);
    state.controller = new AbortController();

    showOverlay(urlValue.length > 48 ? urlValue.slice(0, 48) + '…' : urlValue);
    if (overlayDetail) {
      overlayDetail.textContent = '페이지를 읽고 있습니다. 이미지 뷰어 OCR은 시간이 걸릴 수 있습니다.';
    }
    var btn = form.querySelector('button[type="submit"]');
    if (btn) {
      btn.dataset.label = btn.textContent;
      btn.disabled = true;
      btn.textContent = '불러오는 중…';
    }

    fetch(form.action, {
      method: 'POST',
      body: fd,
      signal: state.controller.signal,
      credentials: 'same-origin'
    }).then(function (response) {
      if (!response.ok) {
        sendCancel();
        throw new Error('서버 응답 ' + response.status);
      }
      return response.text();
    }).then(function (html) {
      hideOverlay();
      document.open();
      document.write(html);
      document.close();
    }).catch(function (error) {
      if (error && error.name === 'AbortError') { return; }
      hideOverlay();
      resetButton(form);
      showFileWarning('URL 읽기 오류가 발생했습니다: ' + (error && error.message ? error.message : error));
    });
  }

  function cancelProcessing() {
    if (!state.processing) { return; }
    state.processing = false;
    clearInterval(state.timer);
    clearTimeout(state.pollTimer);
    state.timer = null;
    state.pollTimer = null;
    sendCancel();
    if (state.controller) { state.controller.abort(); }
    if (cancelBtn) {
      cancelBtn.disabled = true;
      cancelBtn.textContent = '취소 중…';
    }
    if (overlayTitle) { overlayTitle.textContent = '처리를 취소하고 있습니다'; }
    if (overlayDetail) { overlayDetail.textContent = '서버에 취소를 보냈습니다. 잠시만 기다려 주세요.'; }
    if (overlayBar) { overlayBar.style.width = '0%'; }
    setTimeout(function () {
      window.location.href = '/?tab=verify&cancelled=1';
    }, 700);
  }

  document.querySelectorAll('form').forEach(function (form) {
    form.addEventListener('submit', function (event) {
      var fileInput = form.querySelector('input[type="file"]');
      if (fileInput && fileInput.files && fileInput.files.length
          && tooLarge(fileInput.files[0])) {
        event.preventDefault();
        var message = warningMessage(fileInput.files[0]);
        showFileWarning(message);
        window.alert(message);
        return;
      }
      if (form.id === 'uploadForm' && fileInput && fileInput.files && fileInput.files.length) {
        event.preventDefault();
        var file = fileInput.files[0];
        if (isPdf(file) && file.size > PDF_TEXT_MAX_BYTES) {
          showClientWarning('PDF는 최대 50MB까지 업로드할 수 있습니다. 이 파일은 '
            + mbText(file.size) + 'MB입니다.');
          return;
        }
        if (isPdf(file) && window.pdfjsLib) {
          if (form.dataset.checking === '1') { return; }
          form.dataset.checking = '1';
          var checkBtn = form.querySelector('button[type="submit"]');
          if (checkBtn) {
            checkBtn.dataset.label = checkBtn.textContent;
            checkBtn.disabled = true;
            checkBtn.textContent = '확인 중…';
          }
          showChecking(file.name);
          inspectPdf(file).then(function (info) {
            form.dataset.checking = '';
            var message = pdfLimitMessage(info);
            hideOverlay();
            resetButton(form);
            if (message) {
              showClientWarning(message);
              return;
            }
            var partialMessage = pdfPartialMessage(info);
            if (partialMessage && !window.confirm(partialMessage)) {
              return;
            }
            startUpload(form);
          }).catch(function () {
            // 브라우저에서 PDF를 읽지 못하면 서버 사전 확인으로 넘긴다.
            form.dataset.checking = '';
            hideOverlay();
            resetButton(form);
            startUpload(form);
          });
          return;
        }
        startUpload(form);
        return;
      }
      if (form.id === 'urlForm') {
        event.preventDefault();
        startFetchUrl(form);
        return;
      }
      if (progress) { progress.classList.add('is-active'); }
      var btn = form.querySelector('button[type="submit"]');
      if (btn) {
        btn.dataset.label = btn.textContent;
        btn.disabled = true;
        btn.textContent = '처리 중…';
      }
    });
  });

  if (cancelBtn) {
    cancelBtn.addEventListener('click', cancelProcessing);
  }

  if (uploadWarningOverlay && uploadWarningClose) {
    uploadWarningClose.addEventListener('click', function () {
      uploadWarningOverlay.hidden = true;
      var fileInput = document.querySelector('#uploadForm input[type="file"]');
      if (fileInput) { fileInput.value = ''; }
    });
  }

  if (clientWarningOverlay && clientWarningClose) {
    clientWarningClose.addEventListener('click', function () {
      clientWarningOverlay.hidden = true;
      var fileInput = document.querySelector('#uploadForm input[type="file"]');
      if (fileInput) { fileInput.value = ''; }
    });
  }

  window.addEventListener('pagehide', function () {
    if (state.processing) { sendCancel(); }
  });

  window.addEventListener('pageshow', function () {
    hideOverlay();
    document.querySelectorAll('button[data-label]').forEach(function (btn) {
      btn.disabled = false;
      btn.textContent = btn.dataset.label;
      delete btn.dataset.label;
    });
    state.jobId = newJobId();
    state.controller = null;
  });

  var zone = document.getElementById('dropzone');
  var input = zone ? zone.querySelector('input[type="file"]') : null;
  var fileName = document.getElementById('fileName');

  function showFile() {
    if (!input || !input.files || !input.files.length) {
      if (fileName) { fileName.hidden = true; }
      hideFileWarning();
      return;
    }
    var file = input.files[0];
    if (tooLarge(file)) {
      if (fileName) { fileName.hidden = true; }
      var message = warningMessage(file);
      showFileWarning(message);
      window.alert(message);
      input.value = '';
      return;
    }
    hideFileWarning();
    if (fileName) {
      fileName.textContent = file.name + ' · ' + (file.size / 1048576).toFixed(1) + ' MB';
      fileName.hidden = false;
    }
  }

  if (zone && input) {
    input.addEventListener('change', showFile);

    ['dragenter', 'dragover'].forEach(function (type) {
      zone.addEventListener(type, function (event) {
        event.preventDefault();
        zone.classList.add('is-drag');
      });
    });

    ['dragleave', 'drop'].forEach(function (type) {
      zone.addEventListener(type, function (event) {
        event.preventDefault();
        zone.classList.remove('is-drag');
      });
    });

    zone.addEventListener('drop', function (event) {
      if (event.dataTransfer && event.dataTransfer.files.length) {
        input.files = event.dataTransfer.files;
        showFile();
      }
    });
  }

  /* 모바일에서는 검색 필터를 접어 두고, 활성 필터가 있으면 펼친다. */
  var filterToggle = document.getElementById('filterToggle');
  var filterBar = document.getElementById('filterBar');

  function activeFilterCount() {
    if (!filterBar) { return 0; }
    var count = 0;
    var fields = filterBar.querySelectorAll('select, input');
    for (var i = 0; i < fields.length; i += 1) {
      var field = fields[i];
      if (field.tagName === 'SELECT') {
        var value = (field.value || '').toLowerCase();
        if (value && value !== 'all' && value !== 'name' && value !== 'asc'
            && value !== '50') {
          count += 1;
        }
      } else if (field.type !== 'hidden' && field.value && field.value.trim()) {
        count += 1;
      }
    }
    return count;
  }

  function filterLabel(count) {
    return count ? '검색 필터 ' + count : '검색 필터';
  }

  function syncFilterVisibility() {
    if (!filterToggle || !filterBar) { return; }
    if (!mobileQuery.matches) {
      document.documentElement.classList.remove('filters-open');
      filterToggle.hidden = true;
      return;
    }
    filterToggle.hidden = false;
    // 결과를 먼저 보여 주고, 필터는 사용자가 열 때만 펼친다.
    document.documentElement.classList.remove('filters-open');
    filterToggle.setAttribute('aria-expanded', 'false');
    filterToggle.textContent = filterLabel(activeFilterCount());
  }

  if (filterToggle && filterBar) {
    filterToggle.addEventListener('click', function () {
      var open = document.documentElement.classList.toggle('filters-open');
      filterToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      filterToggle.textContent = open ? '검색 필터 접기' : filterLabel(activeFilterCount());
    });
    onMediaChange(mobileQuery, syncFilterVisibility);
    syncFilterVisibility();
  }

  /* 텍스트 입력 카드 1클릭 체험 예시 버튼 */
  var verifyTextarea = document.getElementById('verifyTextarea');
  var sampleButtons = document.querySelectorAll('.sample-btn[data-sample]');
  if (verifyTextarea && sampleButtons.length) {
    for (var sIdx = 0; sIdx < sampleButtons.length; sIdx += 1) {
      sampleButtons[sIdx].addEventListener('click', function () {
        verifyTextarea.value = this.getAttribute('data-sample') || '';
        verifyTextarea.focus();
      });
    }
  }
})();
