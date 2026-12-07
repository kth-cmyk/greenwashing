(function () {
  'use strict';

  var MAX_UPLOAD_BYTES = 120 * 1024 * 1024;
  var progress = document.getElementById('progress');
  var fileWarning = document.getElementById('fileWarning');
  var overlay = document.getElementById('processOverlay');
  var overlayTitle = document.getElementById('processTitle');
  var overlayDetail = document.getElementById('processDetail');
  var overlayTime = document.getElementById('processTime');
  var overlayBar = document.getElementById('processBar');
  var cancelBtn = document.getElementById('cancelProcess');

  var state = {
    controller: null,
    jobId: newJobId(),
    processing: false,
    started: 0,
    timer: null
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
    if (overlayTime) { overlayTime.textContent = seconds + '초 경과'; }
    if (overlayBar) { overlayBar.style.width = Math.min(92, 6 + seconds * 1.4) + '%'; }
  }

  function showOverlay(fileName) {
    if (!overlay) { return; }
    overlay.hidden = false;
    if (overlayTitle) { overlayTitle.textContent = '카탈로그를 읽고 있습니다'; }
    if (overlayDetail) {
      overlayDetail.textContent = (fileName ? fileName + ' · ' : '')
        + '스캔 PDF의 OCR은 시간이 걸릴 수 있습니다.';
    }
    if (overlayBar) { overlayBar.style.width = '6%'; }
    if (cancelBtn) {
      cancelBtn.disabled = false;
      cancelBtn.textContent = '처리 취소';
    }
    state.processing = true;
    state.started = Date.now();
    updateTimer();
    clearInterval(state.timer);
    state.timer = setInterval(updateTimer, 1000);
  }

  function hideOverlay() {
    state.processing = false;
    clearInterval(state.timer);
    state.timer = null;
    if (overlay) { overlay.hidden = true; }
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

  function cancelProcessing() {
    if (!state.processing) { return; }
    state.processing = false;
    clearInterval(state.timer);
    state.timer = null;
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
        startUpload(form);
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
})();
