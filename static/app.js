/* Пульт AI-host — интерфейс. Работает с /api/* и /v1 на сервере; локально открывается в демо-режиме. */
(() => {
  'use strict';

  const IS_DEMO = location.protocol === 'file:' || window.__PANEL_DEMO__ === true;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const VIEW_META = {
    models: { title: 'Модели', sub: 'Движок llama.cpp · одна модель в видеопамяти' },
    download: { title: 'Скачать', sub: 'Hugging Face · GGUF · автоматическое добавление в движок' },
    engines: { title: 'Движки', sub: 'llama.cpp или Strata — работает один, они делят видеокарту' },
    lora: { title: 'LoRA', sub: 'Адаптеры-надстройки: установка, конвертация и привязка к моделям' },
    keys: { title: 'API и ключи', sub: 'Использование и суточные лимиты' },
  };
  const ENGINE_NAMES = { llamacpp: 'llama.cpp', strata: 'Strata' };

  const KV_TYPES = ['f16', 'f32', 'bf16', 'q8_0', 'q5_1', 'q5_0', 'q4_1', 'q4_0', 'iq4_nl'];
  const FLASH_OPTIONS = [
    { value: 'auto', label: 'авто' },
    { value: 'on', label: 'включён' },
    { value: 'off', label: 'выключен' },
  ];
  const STATUS_LABELS = {
    loaded: 'В памяти',
    sleeping: 'Спит',
    loading: 'Загружается',
    unloading: 'Выгружается',
    unloaded: 'На диске',
    error: 'Ошибка',
    unknown: 'Движок недоступен',
  };
  const JOB_LABELS = {
    queued: 'В очереди',
    downloading: 'Скачивается',
    verifying: 'Проверяю SHA256',
    adding: 'Добавляю в конфиг',
    restarting: 'Перезапускаю движок',
    converting: 'Конвертирую в GGUF',
    done: 'Готово',
    error: 'Ошибка',
  };

  const state = {
    demo: IS_DEMO,
    authenticated: false,
    data: null,
    view: 'models',
    polling: false,
    pollTimer: null,
    hfDetail: null,
    lastOp: null,
    lastDownloads: new Map(),
    lastLoraJobs: new Map(),
    loraInspect: null,
  };

  const DEMO_STATE = {
    engine_ok: true,
    active_engine: 'llamacpp',
    engines: { llamacpp: true, strata: false, comfyui: true },
    gpu: { name: 'NVIDIA GeForce RTX 2080 Ti', total_mb: 22528, used_mb: 19840, temp_c: 57, power_w: 126 },
    usage: { day: '2026-12-17', keys: { 'demo-1': {requests: 35, measured: 35, input: 14736, output: 5298} },
      history: [12,23,45,19,32,28,35].map((requests,i) => ({ day: '2026-12-' + (11+i), requests, errors: 0, measured: requests, input: 14736, output: 5298, timed_tokens: 5298, decode_ms: 84100 })) },
    strata_models: [],
    operation: null,
    api_url: 'https://panel.example.org/v1',
    downloads: [],
    lora_jobs: [],
    loras: [
      {
        id: 'demo-lora', name: 'test-lora', file: 'test-lora.gguf', size: 37748736, created_at: 1765900000,
        kind: 'peft', source: 'owner/test-lora', base_model: 'Qwen/Qwen2.5-0.5B-Instruct',
        used_by: [], exists: true,
      },
    ],
    keys: [
      { id: 'demo-1', name: 'open-webui', prefix: 'sk-aih-AbCd…', created_at: 1765832400, last_used_at: 1765900000 },
      { id: 'demo-2', name: 'ноутбук', prefix: 'sk-aih-XyZw…', created_at: 1765836000, last_used_at: null },
    ],
    models: [
      {
        id: 'qwen4-35b-a3b-abliterated', label: 'Qwen4 · быстрый', status: 'loaded', context: 81920,
        size_bytes: 32025533952, managed: false, path: '/models/qwen4/weights.gguf',
        config: { c: '81920', 'n-gpu-layers': '99', 'n-cpu-moe': '', 'cache-type-k': 'q8_0', 'cache-type-v': 'q8_0', 'flash-attn': 'on', parallel: '1', 'kv-unified': 'true', loras: [{ file: 'test-lora.gguf', path: '/models/loras/test-lora.gguf', scale: 0.8 }] },
      },
      {
        id: 'qwen4-35b-a3b-abliterated-256k', label: 'Qwen4 · 256k', status: 'unloaded', context: 262144,
        size_bytes: 32025533952, managed: false, path: '/models/qwen4/weights.gguf',
        config: { c: '262144', 'n-gpu-layers': '', 'n-cpu-moe': '', 'cache-type-k': 'q8_0', 'cache-type-v': 'q8_0', 'flash-attn': 'on', parallel: '1', 'kv-unified': 'auto' },
      },
      {
        id: 'qwen4-35b-a3b-abliterated-1m', label: 'Qwen4 · 1M', status: 'unloaded', context: 1048576,
        size_bytes: 32025533952, managed: false, path: '/models/qwen4/weights.gguf',
        config: { c: '1048576', 'n-gpu-layers': '', 'n-cpu-moe': '', 'cache-type-k': 'q8_0', 'cache-type-v': 'q8_0', 'flash-attn': 'on', parallel: '1', 'kv-unified': 'auto' },
      },
    ],
  };

  if (IS_DEMO) {
    for (const [id,size] of [['inkling-2-mini-uncensored', 28500000000], ['inkling-2-mini-uncensored-q4k', 16500000000]]) {
      DEMO_STATE.models.push({id, label: id, path: `/models/${id}.gguf`, context: 220672, status: 'unloaded',
        size_bytes: size, managed: true, config: {...DEMO_STATE.models[1].config, c: '220672'}});
    }
    $('.brand-sub').textContent = 'Демо · примеры данных';
  }

  // ---------- utils ----------
  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
  }
  function nf(value, digits = 0) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '—';
    return new Intl.NumberFormat('ru-RU', { maximumFractionDigits: digits }).format(n);
  }
  function fmtBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return '0 ГБ';
    if (n >= 1e9) return `${new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 }).format(n / 1e9)} ГБ`;
    return `${new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 }).format(n / 1e6)} МБ`;
  }
  function fmtDate(ts) {
    if (!ts) return '—';
    try {
      return new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }).format(new Date(ts * 1000));
    } catch { return '—'; }
  }
  function safeId(value) { return String(value ?? '').replace(/[^a-zA-Z0-9._-]/g, '_'); }

  function toast(message, kind = 'info') {
    const root = $('#toast-root');
    if (!root) return;
    const el = document.createElement('div');
    el.className = `toast ${kind === 'error' ? 'is-error' : kind === 'success' ? 'is-success' : ''}`;
    el.textContent = message;
    root.appendChild(el);
    window.setTimeout(() => { el.style.opacity = '0'; el.style.transform = 'translateY(6px)'; }, 4200);
    window.setTimeout(() => el.remove(), 4600);
  }

  async function api(path, options = {}) {
    if (state.demo) throw new Error('Это демо-режим интерфейса — действия доступны на сервере.');
    const opts = { credentials: 'same-origin', ...options, headers: { ...(options.headers || {}) } };
    if (opts.body && typeof opts.body !== 'string') {
      opts.body = JSON.stringify(opts.body);
      opts.headers['Content-Type'] = 'application/json';
    }
    const res = await fetch(path, opts);
    let data = null;
    try { data = await res.json(); } catch { /* пустой ответ */ }
    if (res.status === 401) {
      showLogin();
      throw new Error('Нужно войти заново.');
    }
    if (!res.ok) {
      const detail = data && (data.detail || data.message);
      throw new Error(typeof detail === 'string' ? detail : `Ошибка ${res.status}`);
    }
    return data;
  }

  async function copyText(text, okMessage) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement('textarea');
        ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
      }
      toast(okMessage || 'Скопировано', 'success');
    } catch {
      toast('Не удалось скопировать — выдели и скопируй вручную.', 'error');
    }
  }

  // ---------- auth ----------
  function showLogin() {
    stopPolling();
    state.authenticated = false;
    state.data = null;
    state.seq = (state.seq || 0) + 1;
    closeModal();
    $('#new-key-value').textContent = '';
    $('#new-key-box').classList.add('hidden');
    $('#app').classList.add('hidden');
    $('#login-view').classList.remove('hidden');
    $('#boot').classList.add('hidden');
    window.setTimeout(() => $('#login-password')?.focus(), 50);
  }
  function showApp() {
    state.authenticated = true;
    $('#login-view').classList.add('hidden');
    $('#app').classList.remove('hidden');
    $('#boot').classList.add('hidden');
  }
  async function initAuth() {
    if (state.demo) {
      showApp();
      state.data = DEMO_STATE;
      setView(state.view, false);
      renderAll();
      return;
    }
    try {
      const session = await fetch('/api/session', { credentials: 'same-origin' }).then((r) => r.json());
      if (!session.authenticated) { showLogin(); return; }
      showApp();
      await loadState();
      setView(state.view, false);
      startPolling();
    } catch {
      showLogin();
    }
  }
  $('#login-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const input = $('#login-password');
    const err = $('#login-error');
    err.classList.add('hidden');
    const password = input.value;
    if (!password) { err.textContent = 'Введите пароль.'; err.classList.remove('hidden'); return; }
    try {
      if (state.demo) { showApp(); await loadState(); return; }
      const res = await fetch('/api/login', {
        method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || 'Неверный пароль');
      input.value = '';
      showApp();
      await loadState();
      setView(state.view, false);
      startPolling();
    } catch (e) {
      err.textContent = e.message || 'Неверный пароль';
      err.classList.remove('hidden');
    }
  });
  $('#logout-btn')?.addEventListener('click', async () => {
    if (state.demo) { showLogin(); return; }
    try { await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' }); } catch { /* ignore */ }
    showLogin();
  });

  // ---------- view switching ----------
  function setView(view, updateHash = true) {
    if (state.data?.lab && view !== 'keys') view = 'models';
    if (!Object.hasOwn(VIEW_META, view)) view = 'models';
    const changed = state.view !== view;
    state.view = view;
    if (view !== 'keys') { $('#new-key-value').textContent = ''; $('#new-key-box').classList.add('hidden'); }
    $$('.nav-item').forEach((b) => b.classList.toggle('is-active', b.dataset.view === view));
    $$('.view').forEach((section) => section.classList.toggle('hidden', section.id !== `view-${view}`));
    $('#view-title').textContent = VIEW_META[view].title;
    $('#view-sub').textContent = VIEW_META[view].sub;
    if (updateHash) { try { history.replaceState(null, '', `#${view}`); } catch { /* file:// */ } }
    if (changed && !state.demo) {
      if (view === 'models') state.renderedModels = null;
      if (view === 'keys') $('#usage').textContent = 'Загружаю статистику…';
      refreshState(true);
    }
    renderVisible();
    updateViewSub();
  }
  function renderVisible() {
    if (!state.data) return;
    const view = state.view;
    if (view === 'download') { renderDownloadLock(); renderDownloads(); }
    if (view === 'models') renderModels();
    if (view === 'engines') renderEngines();
    if (view === 'lora') { renderLoras(); renderLoraJobs(); }
    if (view === 'keys') { renderApiUrl(); renderKeys(); renderUsage(); }
  }
  $$('.nav-item').forEach((button) => button.addEventListener('click', () => setView(button.dataset.view)));

  // ---------- state polling ----------
  async function loadState() {
    if (state.demo) { state.data = DEMO_STATE; renderAll(); return; }
    const seq = state.seq = (state.seq || 0) + 1;
    const view = state.view;
    const data = await api(`/api/state?view=${encodeURIComponent(view)}`);
    if (state.seq !== seq || state.view !== view || !state.authenticated) return;
    state.data = data;
    $('#stale').classList.add('hidden');
    renderAll();
  }
  async function refreshState(force = false) {
    if (state.demo || !state.authenticated || document.hidden || (state.polling && !force)) return;
    const ticket = state.polling = {};
    try {
      await loadState();
    } catch (e) {
      if (state.authenticated && state.polling === ticket) $('#stale').classList.remove('hidden');
    } finally {
      if (state.polling === ticket) state.polling = false;
    }
  }
  function startPolling() {
    stopPolling();
    state.pollTimer = window.setInterval(refreshState, 2000);
  }
  function stopPolling() {
    if (state.pollTimer) window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }

  // ---------- render ----------
  function renderAll() {
    if (!state.data) return;
    if (state.data.lab) {
      document.body.classList.add('cpu-lab');
      $('.brand-sub').textContent = 'Демо · llama.cpp на CPU';
      if (!['models', 'keys'].includes(state.view)) setView('models');
    }
    renderGpu();
    renderEngine(state.data.engine_ok);
    renderOperation();
    const chat = $('#chat-link');
    chat.href = state.data.chat_url || location.origin.replace(/:\d+$/, '') + '/';
    chat.classList.toggle('hidden', state.demo || !!state.data.lab);
    renderVisible();
    updateViewSub();
  }

  function activeEngine() {
    return state.data?.active_engine || 'llamacpp';
  }

  function updateViewSub() {
    const sub = $('#view-sub');
    if (!sub) return;
    if (state.view === 'models') {
      const engine = ENGINE_NAMES[activeEngine()] || activeEngine();
      const active = state.data?.models?.find(m => m.status === 'loaded');
      sub.textContent = !state.data?.engine_ok ? 'Движок недоступен' :
        active ? `${engine}  ·  В памяти — ${active.label || active.id}` :
        activeEngine() === 'strata' ? 'Strata' : `${engine}  ·  Выбери режим для загрузки`;
    } else {
      sub.textContent = VIEW_META[state.view]?.sub || '';
    }
  }

  function renderGpu() {
    const gpu = state.data?.gpu;
    const value = $('#gpu-value');
    const fill = $('#gpu-fill');
    const name = $('#gpu-name');
    const temp = $('#gpu-temp');
    const meter = $('#gpu-meter');
    if (!gpu) {
      value.textContent = '—';
      fill.style.width = '0%';
      fill.classList.remove('is-high');
      meter.setAttribute('aria-valuenow', '0');
      name.textContent = 'Нет данных GPU';
      temp.textContent = '';
      return;
    }
    const used = Number(gpu.used_mb) || 0;
    const total = Number(gpu.total_mb) || 0;
    const percent = total > 0 ? Math.min(100, Math.max(0, (used / total) * 100)) : 0;
    value.textContent = `${nf(used / 1024, 1)} / ${nf(total / 1024, 1)} ГиБ`;
    fill.style.width = `${percent.toFixed(1)}%`;
    meter.setAttribute('aria-valuetext', value.textContent);
    meter.setAttribute('aria-valuenow', String(Math.round(percent)));
    name.textContent = (gpu.name || 'GPU').replace(/^NVIDIA GeForce /, '');
    const bits = [];
    if (gpu.temp_c != null) bits.push(`${nf(gpu.temp_c)} °C`);
    if (gpu.power_w != null) bits.push(`${nf(gpu.power_w)} Вт`);
    temp.textContent = bits.join(' · ');
  }

  function renderEngine(ok) {
    const dot = $('#engine-dot');
    const text = $('#engine-status-text');
    dot.classList.toggle('is-ok', !!ok);
    dot.classList.toggle('is-error', !ok);
    const engine = ENGINE_NAMES[activeEngine()] || activeEngine();
    text.textContent = ok ? `Движок: ${engine}` : 'Движок не отвечает';
  }

  function renderApiUrl() {
    const url = new URL(state.data?.api_url || '/v1', location.href).href;
    const el = $('#api-url');
    if (el) el.textContent = url;
  }

  function renderOperation() {
    const op = state.data?.operation;
    const prev = state.lastOp;
    if (op && prev && prev.id === op.id && prev.status === 'running') {
      if (op.status === 'done') toast('Готово', 'success');
      if (op.status === 'error') toast(op.error || 'Операция не удалась', 'error');
    }
    state.lastOp = op ? { ...op } : null;
    const banner = $('#op-banner');
    const text = $('#op-banner-text');
    const icon = banner.querySelector('use');
    const dismiss = $('#op-dismiss');
    if (!op || !['running', 'error'].includes(op.status)) {
      banner.classList.add('hidden');
      return;
    }
    const isError = op.status === 'error';
    banner.classList.remove('hidden');
    banner.classList.toggle('is-error', isError);
    banner.classList.toggle('is-done', false);
    text.textContent = isError ? `Ошибка: ${op.error || 'операция не удалась'}` : (op.message || 'Выполняется…');
    icon.setAttribute('href', isError ? '#i-alert' : '#i-refresh');
    icon.parentElement.classList.toggle('is-spinning', !isError);
    dismiss.classList.toggle('hidden', !isError);
  }

  function renderEngines() {
    const active = activeEngine();
    const engines = state.data?.engines || {};
    const engineOk = !!state.data?.engine_ok;
    const busy = !!(state.data?.operation && state.data.operation.status === 'running');
    for (const id of ['llamacpp', 'strata']) {
      const status = $(`#engine-status-${id}`);
      const btn = $(`#engine-switch-${id}`);
      if (!status || !btn) continue;
      const running = engines[id];
      let label = running == null ? 'Нет данных' : 'Остановлен';
      const classes = ['status'];
      if (id === active) {
        if (engineOk) { classes.push('status-loaded'); label = 'Активен'; }
        else { classes.push('status-error'); label = 'Активен, не отвечает'; }
      } else if (running) {
        classes.push('status-sleeping'); label = 'Запущен';
      }
      status.className = classes.join(' ');
      status.innerHTML = `<span class="status-dot"></span>${esc(label)}`;
      const needsStart = id === active && !engineOk;
      btn.textContent = id === active
        ? (needsStart ? 'Запустить' : 'Уже активен')
        : `Переключиться на ${ENGINE_NAMES[id] || id}`;
      btn.className = `btn ${id !== active || needsStart ? 'btn-primary' : 'btn-secondary'}`;
      btn.disabled = busy || (id === active && engineOk);
    }
    const comfy = engines.comfyui;
    const comfyNote = $('#engine-comfy-note');
    if (comfyNote) {
      comfyNote.textContent = `ComfyUI (генерация картинок): ${comfy == null ? 'нет данных' : comfy ? 'работает' : 'остановлен'}. При переключении на Strata он останавливается, при возврате к llama.cpp — запускается снова.`;
    }
  }

  function renderDownloadLock() {
    const active = activeEngine();
    const lock = $('#download-lock');
    if (lock) {
      if (active !== 'llamacpp') {
        lock.classList.remove('hidden');
        lock.innerHTML = `<span>Сейчас активен движок Strata. Скачивание и добавление моделей работают только с llama.cpp — переключи движок на вкладке «Движки».</span><button class="btn btn-secondary" type="button" data-goto-view="engines">Движки</button>`;
      } else {
        lock.classList.add('hidden');
        lock.innerHTML = '';
      }
    }
    const dlForm = $('#dl-form');
    if (dlForm) {
      const submit = dlForm.querySelector('button[type="submit"]');
      if (submit) {
        const locked = active !== 'llamacpp';
        submit.disabled = locked || submit.dataset.pending === 'yes';
        submit.title = locked ? 'Скачивание моделей доступно только с движком llama.cpp' : '';
      }
    }
  }

  function renderModels() {
    const models = state.data?.models || [];
    const grid = $('#models-grid');
    const empty = $('#models-empty');
    const note = $('#models-note');
    const gotoDownload = $('#goto-download');
    const busy = !!(state.data?.operation && state.data.operation.status === 'running');
    const engineOk = state.data?.engine_ok !== false;
    const stamp = JSON.stringify([models, state.data?.strata_models, activeEngine(), engineOk, busy]);
    if (stamp === state.renderedModels && grid.childElementCount) return;
    state.renderedModels = stamp;
    if (!grid) return;
    if (activeEngine() === 'strata') {
      const strataModels = state.data?.strata_models || [];
      empty.classList.add('hidden');
      grid.classList.remove('hidden');
      if (gotoDownload) gotoDownload.classList.add('hidden');
      if (note) {
        note.textContent = state.data?.engine_ok
          ? 'Активен движок Strata. Управление движком — на вкладке «Движки»; LoRA и развесовка доступны только в llama.cpp.'
          : 'Движок Strata не отвечает или остановлен. Проверь его на вкладке «Движки».';
      }
      if (!state.data?.engine_ok) {
        grid.innerHTML = `<div class="notice" style="grid-column: 1 / -1;"><span>Strata сейчас не отвечает. Управление движком — на вкладке «Движки».</span><button class="btn btn-secondary" type="button" data-goto-view="engines">Движки</button></div>`;
        return;
      }
      if (!strataModels.length) {
        grid.innerHTML = `<div class="notice" style="grid-column: 1 / -1;"><span>Strata работает, но не отдала список моделей.</span><button class="btn btn-secondary" type="button" data-goto-view="engines">Движки</button></div>`;
        return;
      }
      grid.innerHTML = strataModels.map((model) => strataCardHtml(model)).join('');
      return;
    }
    if (gotoDownload) gotoDownload.classList.remove('hidden');
    empty.classList.toggle('hidden', models.length > 0);
    grid.classList.toggle('hidden', models.length === 0);
    const groups = new Map();
    for (const model of models) {
      const file = model.path || model.id;
      if (!groups.has(file)) groups.set(file, []);
      groups.get(file).push(model);
    }
    if (note) note.textContent = busy ? 'Дождись завершения операции' :
      `Модели · ${groups.size}    /    Режимы · ${models.length}`;
    grid.innerHTML = [...groups.values()].map(group => {
      const first = group[0];
      const shared = group.length > 1;
      const title = shared ? (first.label || first.id).split(' · ')[0] : first.label || first.id;
      const detail = shared ? 'общие веса для всех режимов' : 'на диске';
      return `<section class="weights">
        <header><h3>${esc(title)}</h3><span>${first.size_bytes ? esc(fmtBytes(first.size_bytes)) : 'Размер неизвестен'} · ${detail}</span></header>
        ${group.map(m => modelCardHtml(m, busy, engineOk, shared)).join('')}
      </section>`;
    }).join('');
  }

  function strataCardHtml(model) {
    const raw = model.status?.value || 'loaded';
    const status = ['loaded', 'loading', 'error'].includes(raw) ? raw : 'loaded';
    const label = status === 'loaded' ? 'Работает' : status === 'loading' ? 'Загружается' : 'Ошибка';
    const context = model.context_length || model.max_model_len || 0;
    const labels = { text: 'текст', image: 'картинки', video: 'видео', audio: 'звук' };
    const inputs = (model.architecture?.input_modalities || ['text']).map((x) => labels[x] || x).join(' + ');
    return `
      <article class="model-card ${status === 'loaded' ? 'is-loaded' : ''}">
        <header class="model-head">
          <div>
            <h3>Qwen4-35B-A3B · Strata</h3>
            <code class="model-id">${esc(model.id || '—')}</code>
          </div>
          <span class="status status-${esc(status)}"><span class="status-dot"></span>${esc(label)}</span>
        </header>
        <dl class="spec-grid">
          <div><dt>Контекст</dt><dd class="num">${esc(nf(context))}</dd></div>
          <div><dt>Движок</dt><dd>Strata</dd></div>
          <div><dt>Вход</dt><dd>${esc(inputs)}</dd></div>
          <div><dt>Одновременно</dt><dd>1 запрос</dd></div>
        </dl>
        <p class="model-note">LoRA и ручная развесовка доступны только в llama.cpp.</p>
        <footer class="model-actions">
          <button class="btn btn-secondary" type="button" data-goto-view="engines">Управление движком</button>
        </footer>
      </article>`;
  }

  function statusLabel(status) {
    return STATUS_LABELS[status] || status || '—';
  }

  function modelCardHtml(model, busy, engineOk, shared) {
    const m = model;
    const status = m.status || 'unloaded';
    const disabled = busy || !engineOk;
    let actionHtml = '';
    if (status === 'loaded') {
      actionHtml = `<button class="btn btn-secondary" data-act="unload" ${disabled ? 'disabled' : ''}>Выгрузить</button>`;
    } else if (status === 'sleeping') {
      actionHtml = `<button class="btn btn-primary" data-act="load" ${disabled ? 'disabled' : ''}>Разбудить</button>
                    <button class="btn btn-secondary" data-act="unload" ${disabled ? 'disabled' : ''}>Выгрузить</button>`;
    } else if (status === 'loading' || status === 'unloading') {
      actionHtml = `<button class="btn btn-secondary" disabled>${esc(statusLabel(status))}…</button>`;
    } else {
      actionHtml = `<button class="btn btn-primary" data-act="load" ${disabled ? 'disabled' : ''}>Загрузить</button>`;
    }
    const cfg = m.config || {};
    const gpuLayers = cfg['n-gpu-layers'] ? cfg['n-gpu-layers'] : 'авто';
    const moe = cfg['n-cpu-moe'] ? `${cfg['n-cpu-moe']} сл.` : 'выкл';
    const kv = [cfg['cache-type-k'], cfg['cache-type-v']].filter(Boolean).join(' / ') || '—';
    const loras = Array.isArray(cfg.loras) ? cfg.loras : [];
    const loraNote = loras.length
      ? `<p class="model-note">LoRA: ${loras.map((item) => `${esc(item.file)}${item.scale != null ? ` × ${esc(nf(item.scale, 2))}` : ''}`).join(', ')}</p>`
      : '';
    const errorNote = status === 'error' && m.error ? `<p class="model-note" style="color:var(--color-danger)">${esc(m.error)}</p>` : '';
    const label = shared ? (m.label || m.id).split(' · ').pop() : 'Контекст';
    return `<article class="profile ${status === 'loaded' ? 'selected' : ''}" data-model="${esc(m.id)}">
      <div class="profile-main">
        <div class="profile-title"><strong>${esc(label)} · ${nf(m.context)} ток.</strong>
          <span class="status status-${esc(status)}"><span class="status-dot"></span>${esc(statusLabel(status))}</span></div>
        ${shared || m.id !== m.label ? `<code class="model-id">${esc(m.id)}</code>` : ''}
        ${loraNote}${errorNote}
      </div>
      <dl class="profile-spec">
        <div><dt>Слоёв GPU</dt><dd>${esc(gpuLayers)}</dd></div>
        <div><dt>MoE CPU</dt><dd>${esc(moe)}</dd></div>
        <div><dt>KV-кэш</dt><dd>${esc(kv)}</dd></div>
        <div><dt>Слоты</dt><dd>${esc(cfg.parallel || '—')}</dd></div>
      </dl>
      <div class="profile-actions">${actionHtml.replaceAll('btn-primary', 'btn-secondary')}
        <button class="btn btn-ghost" data-act="config" ${busy ? 'disabled' : ''}>
          <svg class="icon"><use href="#i-sliders"></use></svg>Настроить
        </button>
      </div>
    </article>`;
  }

  // ---------- model actions ----------
  $('#models-grid')?.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-act]');
    if (!button) return;
    const card = button.closest('[data-model]');
    if (!card) return;
    const model = (state.data?.models || []).find((m) => m.id === card.dataset.model);
    if (!model) return;
    const act = button.dataset.act;
    if (act === 'config') { openConfigModal(model); return; }
    if (state.demo) { toast('Демо-режим: действие доступно на сервере.'); return; }
    const current = state.data.models.find(m => m.status === 'loaded' && m.id !== model.id);
    if (act === 'load' && current && !window.confirm(`При загрузке «${model.label || model.id}» выгрузится «${current.label || current.id}». Текущие ответы могут прерваться. Продолжить?`)) return;
    const endpoint = act === 'load' ? 'load' : 'unload';
    button.disabled = true;
    const oldText = button.textContent;
    button.textContent = act === 'load' ? 'Загружаю…' : 'Выгружаю…';
    try {
      await api(`/api/models/${encodeURIComponent(model.id)}/${endpoint}`, { method: 'POST' });
      toast(act === 'load' ? `Загружаю ${model.label || model.id}…` : `Выгружаю ${model.label || model.id}…`);
      refreshState();
    } catch (e) {
      button.disabled = false; button.textContent = oldText;
      toast(e.message, 'error');
    }
  });

  function openConfigModal(model) {
    const cfg = model.config || {};
    const current = (keyName, fallback = '') => cfg[keyName] != null && cfg[keyName] !== '' ? cfg[keyName] : fallback;
    const options = (list, selected) => list.map((v) => `<option value="${esc(v.value ?? v)}" ${String(v.value ?? v) === String(selected) ? 'selected' : ''}>${esc(v.label ?? v)}</option>`).join('');
    const kvOptions = (selected) => {
      const values = [...KV_TYPES];
      if (selected && !values.includes(selected)) values.push(selected);
      return options(values, selected);
    };
    const installedLoras = state.data?.loras || [];
    const currentLoras = Array.isArray(cfg.loras) ? cfg.loras : [];
    const currentLoraMap = new Map(currentLoras.map((item) => [item.file, item.scale]));
    const loraRows = [];
    const seenLora = new Set();
    for (const lora of installedLoras) {
      if (!lora.exists) continue;
      loraRows.push({
        file: lora.file,
        title: lora.name || lora.file,
        checked: currentLoraMap.has(lora.file),
        scale: currentLoraMap.has(lora.file) ? currentLoraMap.get(lora.file) : 1,
      });
      seenLora.add(lora.file);
    }
    for (const lora of currentLoras) {
      if (seenLora.has(lora.file)) continue;
      loraRows.push({
        file: lora.file,
        title: lora.file,
        checked: true,
        scale: lora.scale != null ? lora.scale : 1,
      });
      seenLora.add(lora.file);
    }
    const loraRowsHtml = loraRows.length
      ? `<div class="lora-pick-list">${loraRows.map((item) => `
          <div class="lora-pick-row">
            <label>
              <input type="checkbox" data-lora-file="${esc(item.file)}" ${item.checked ? 'checked' : ''}>
              <span><span class="lora-pick-name">${esc(item.title)}</span></span>
            </label>
            <span class="lora-scale-label">сила</span>
            <input type="number" data-lora-scale="${esc(item.file)}" min="0" max="5" step="0.1" value="${esc(item.scale)}" aria-label="Сила LoRA ${esc(item.title)}">
          </div>`).join('')}</div>`
      : `<p class="modal-hint">LoRA пока нет. Установить адаптер можно на вкладке «LoRA».</p>`;
    const html = `
      <div class="modal-backdrop" data-close-modal="1">
        <div class="modal" role="dialog" aria-modal="true" aria-labelledby="cfg-title">
          <div class="modal-head">
            <div>
              <h2 id="cfg-title">Настройка модели</h2>
              <p>${esc(model.label || model.id)} · <code>${esc(model.id)}</code></p>
            </div>
            <button class="icon-btn modal-close" type="button" data-close-modal="1" aria-label="Закрыть">
              <svg class="icon"><use href="#i-x"></use></svg>
            </button>
          </div>
          <form id="config-form">
            <div class="modal-section">
              <h3>Память и развесовка</h3>
              <div class="form-grid">
                <label class="field">Слоёв на GPU
                  <input name="n-gpu-layers" type="number" step="1" min="-2" max="999" placeholder="авто" value="${esc(current('n-gpu-layers'))}">
                  <small>Пусто — llama.cpp сам решит, сколько слоёв положить на видеокарту.</small>
                </label>
                <label class="field">MoE-слоёв на CPU
                  <input name="n-cpu-moe" type="number" step="1" min="0" max="999" placeholder="выкл" value="${esc(current('n-cpu-moe'))}">
                  <small>Эксперты первых N слоёв останутся в оперативке. Пусто — не трогать.</small>
                </label>
                <label class="field">Контекст, токенов
                  <input name="c" type="number" step="512" min="512" max="16777216" required value="${esc(current('c', model.context || ''))}">
                  <small>Максимум промпта и ответа. Больше — больше памяти.</small>
                </label>
                <label class="field">Параллельных слотов
                  <input name="parallel" type="number" step="1" min="1" max="64" value="${esc(current('parallel', '1'))}">
                </label>
                <label class="field">KV-кэш K
                  <select name="cache-type-k">${kvOptions(current('cache-type-k', 'f16'))}</select>
                </label>
                <label class="field">KV-кэш V
                  <select name="cache-type-v">${kvOptions(current('cache-type-v', 'f16'))}</select>
                </label>
                <label class="field">Flash attention
                  <select name="flash-attn">${options(FLASH_OPTIONS, current('flash-attn', 'auto'))}</select>
                </label>
                <label class="field">Единый KV-кэш
                  <select name="kv-unified">${options([{ value: 'auto', label: 'авто' }, { value: 'true', label: 'включён' }, { value: 'false', label: 'выключен' }], current('kv-unified', 'auto'))}</select>
                </label>
              </div>
              <p class="modal-hint">После применения движок llama.cpp перезапустится, модель выгрузится из памяти и загрузится заново с новыми настройками. Обычно это 30–60 секунд.</p>
            </div>
            <div class="modal-section">
              <h3>LoRA-адаптеры</h3>
              ${loraRowsHtml}
              <p class="modal-hint">Отметь адаптеры, которые нужно применить к этой модели, и укажи силу (0–5; 1 — обычная, 0 — выключено). LoRA должна быть обучена на той же базовой модели, иначе загрузка упадёт.</p>
            </div>
            <div class="modal-foot">
              ${model.managed ? `<button class="btn btn-ghost" type="button" data-delete-model="1"><svg class="icon"><use href="#i-trash"></use></svg><span>Удалить модель</span></button>` : `<span></span>`}
              <div class="modal-actions">
                <button class="btn btn-secondary" type="button" data-close-modal="1">Отмена</button>
                <button class="btn btn-primary" type="submit">Применить и перезапустить</button>
              </div>
            </div>
          </form>
        </div>
      </div>`;
    openModal(html);
    const form = $('#config-form');
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const fd = new FormData(form);
      const payload = {};
      for (const k of ['c', 'n-gpu-layers', 'n-cpu-moe', 'cache-type-k', 'cache-type-v', 'flash-attn', 'parallel', 'kv-unified']) {
        payload[k] = String(fd.get(k) ?? '').trim();
      }
      const lorasPayload = [];
      let loraError = '';
      for (const row of form.querySelectorAll('.lora-pick-row')) {
        const cb = row.querySelector('input[type="checkbox"][data-lora-file]');
        if (!cb || !cb.checked) continue;
        const scaleInput = row.querySelector('input[type="number"][data-lora-scale]');
        const scale = Number(scaleInput ? scaleInput.value : 1);
        if (!Number.isFinite(scale) || scale < 0 || scale > 5) {
          loraError = 'Сила LoRA должна быть числом от 0 до 5.';
          break;
        }
        lorasPayload.push({ file: cb.dataset.loraFile, scale });
      }
      if (loraError) { toast(loraError, 'error'); return; }
      payload.loras = lorasPayload;
      if (!payload.c) { toast('Укажи размер контекста.', 'error'); return; }
      if (!window.confirm('Применить настройки? Движок перезапустится, текущая модель выгрузится из памяти.')) return;
      if (state.demo) { toast('Демо-режим: действие доступно на сервере.'); return; }
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true; submit.textContent = 'Применяю…';
      try {
        await api(`/api/models/${encodeURIComponent(model.id)}/config`, { method: 'POST', body: payload });
        closeModal();
        toast('Настройки применяются, движок перезапускается…', 'success');
        refreshState();
      } catch (e) {
        submit.disabled = false; submit.textContent = 'Применить и перезапустить';
        toast(e.message, 'error');
      }
    });
    form.querySelector('[data-delete-model]')?.addEventListener('click', async () => {
      if (!window.confirm(`Удалить модель «${model.label || model.id}» и её файлы с диска?`)) return;
      if (state.demo) { toast('Демо-режим: действие доступно на сервере.'); return; }
      try {
        await api(`/api/models/${encodeURIComponent(model.id)}/delete`, { method: 'POST' });
        closeModal();
        toast('Удаляю модель…');
        refreshState();
      } catch (e) { toast(e.message, 'error'); }
    });
  }

  // ---------- modal helpers ----------
  function openModal(html) {
    state.returnFocus = document.activeElement;
    $('#app').inert = true;
    $('#modal-root').innerHTML = html;
    const backdrop = $('#modal-root .modal-backdrop');
    backdrop?.addEventListener('click', (event) => {
      if (event.target.matches('[data-close-modal]') || event.target.closest('.modal-close')) closeModal();
    });
    window.setTimeout(() => {
      const first = $('#modal-root input, #modal-root select, #modal-root button');
      if (first) first.focus();
    }, 30);
  }
  function closeModal() {
    const root = $('#modal-root');
    if (root) root.innerHTML = '';
    $('#app').inert = false;
    state.returnFocus?.focus?.({preventScroll:true});
    state.returnFocus = null;
  }
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') closeModal();
  });

  // ---------- Hugging Face ----------
  function hfResultChips(item) {
    const chips = [];
    if (item.min_quant) {
      chips.push(`<span class="fit-tag fit-${esc(item.min_quant.fits)}">${esc(item.min_quant.quant)} · ${esc(fmtBytes(item.min_quant.size))}</span>`);
    }
    if (item.has_vision) {
      chips.push('<span class="fit-tag fit-vision">зрение</span>');
    }
    return chips.length ? `<span class="result-chips">${chips.join('')}</span>` : '';
  }

  $('#hf-search-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const query = $('#hf-query').value.trim();
    const status = $('#hf-search-status');
    const results = $('#hf-results');
    if (!query) { toast('Введи запрос или репозиторий.', 'error'); return; }
    const sort = $('#hf-sort')?.value || 'downloads';
    const minDownloads = $('#hf-min-downloads')?.value || '0';
    const fitOnly = !!$('#hf-fit-only')?.checked;
    const visionOnly = !!$('#hf-vision-only')?.checked;
    if (state.demo) {
      status.classList.remove('hidden'); status.textContent = 'Пример оценки для тестовой модели';
      await loadRepo('example/demo-8b');
      results.innerHTML = '';
      return;
    }
    status.classList.remove('hidden');
    status.textContent = (fitOnly || visionOnly)
      ? 'Ищу и проверяю файлы репозиториев — это может занять несколько секунд…'
      : 'Ищу на Hugging Face…';
    results.innerHTML = '';
    const params = new URLSearchParams({
      q: query, sort, min_downloads: String(minDownloads),
      fit_only: fitOnly ? 'true' : 'false', vision_only: visionOnly ? 'true' : 'false',
    });
    try {
      const data = await api(`/api/hf/search?${params.toString()}`);
      status.classList.add('hidden');
      const list = data.results || [];
      if (!list.length) {
        results.innerHTML = '<p class="muted small">Ничего не нашлось с такими фильтрами. Попробуй ослабить фильтры или другой запрос.</p>';
        return;
      }
      results.innerHTML = list.map((item) => `
        <button class="hf-result" type="button" data-repo="${esc(item.id)}">
          <span class="repo-main">
            <span class="repo">${esc(item.id)}</span>
            ${hfResultChips(item)}
          </span>
          <span class="repo-meta">${nf(item.downloads)} загрузок<br>${esc(item.last_modified || '')}</span>
        </button>`).join('');
    } catch (e) {
      status.classList.add('hidden');
      toast(e.message, 'error');
    }
  });
  $('#hf-results')?.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-repo]');
    if (!button) return;
    await loadRepo(button.dataset.repo);
  });

  function defaultModelName(repo) {
    let name = String(repo).split('/').pop() || 'model';
    name = name.replace(/-GGUF$/i, '').toLowerCase().replace(/[^a-z0-9._-]+/g, '-').replace(/^[-._]+|[-._]+$/g, '');
    if (!/^[a-z0-9]/.test(name)) name = `m-${name}`;
    return name.slice(0, 60).replace(/[-._]+$/g, '');
  }

  function normalizeModelName(value) {
    return String(value || '').trim().toLowerCase();
  }

  function quantBase(quant) {
    return String(quant || '').split('[')[0].trim().toUpperCase();
  }

  function preferredQuantIndex(quants) {
    const preferred = ['Q4_K_M', 'Q4_K', 'Q4_K_S', 'IQ4_XS', 'Q5_K_M', 'Q5_K', 'Q5_K_S', 'Q6_K', 'Q8_0'];
    for (const name of preferred) {
      const idx = quants.findIndex((q) => q.fits !== 'too_big' && quantBase(q.quant) === name);
      if (idx >= 0) return idx;
    }
    const idx = quants.findIndex((q) => q.fits !== 'too_big');
    return idx >= 0 ? idx : 0;
  }

  function quantHint(quant) {
    const q = quantBase(quant);
    if (/^Q4_K_M\b/.test(q)) return 'умеренное сжатие для повседневных задач';
    if (/^Q4_K_S\b/.test(q)) return 'чуть меньше и быстрее Q4_K_M, качество немного ниже';
    if (/^Q4_K\b/.test(q)) return 'хороший баланс качества и размера, близко к Q4_K_M';
    if (/^IQ4_XS\b/.test(q)) return 'компактнее Q4_K_M; хороший вариант, если не хватает памяти';
    if (/^Q5_K\b/.test(q)) return 'качественнее Q4, но больше и медленнее';
    if (/^Q6_K\b/.test(q)) return 'высокое качество, файл больше';
    if (/^Q8_0\b/.test(q)) return 'высокая точность, больше памяти';
    if (/^F16\b|^BF16\b/.test(q)) return '16 бит на вес, высокий расход памяти';
    if (/^IQ3|^Q3/.test(q)) return 'сильнее сжатие: быстрее, но качество заметно ниже';
    if (/^IQ2|^Q2/.test(q)) return 'очень сильное сжатие — только при нехватке памяти';
    if (/^IQ1|^Q1/.test(q)) return 'экстремальное сжатие — качество страдает';
    return 'вариант сжатия этой же модели';
  }

  async function loadRepo(repo) {
    if (state.demo) {
      state.hfDetail = {repo, nameDefault:'demo-8b', cache:{bytes_per_token:69632,types:'q8_0/q8_0'},
        quants:[{quant:'Q4_K_M',size:4900000000,fits:'fits'},{quant:'Q8_0',size:8600000000,fits:'fits'}],
        mmprojs:[{name:'mmproj-demo.gguf',size:745000000}]};
      renderRepoDetail();
      return;
    }
    const host = $('#hf-detail');
    host.innerHTML = '<div class="panel-card"><p class="muted">Читаю репозиторий…</p></div>';
    try {
      const data = await api(`/api/hf/files?repo=${encodeURIComponent(repo)}`);
      state.hfDetail = { ...data, nameDefault: defaultModelName(repo) };
      renderRepoDetail();
    } catch (e) {
      host.innerHTML = '';
      toast(e.message, 'error');
    }
  }

  function fitLabel(fit) {
    if (fit === 'fits') return 'Веса в пределах VRAM';
    if (fit === 'spills') return 'Веса больше VRAM';
    return 'Нет данных GPU';
  }

  function showEstimate(total, ctx, cache) {
    const capacity = Number(state.data?.gpu?.total_mb) * 1048576;
    const known = cache?.bytes_per_token && ctx >= 512 && ctx <= 16777216;
    const kv = known ? cache.bytes_per_token * ctx : 0;
    const sum = total + kv;
    const host = $('#memory-estimate');
    const parts = [`Файлы ${fmtBytes(total)}`];
    if (known) parts.push(`KV-кэш ${cache.types} ≈ ${fmtBytes(kv)}`);
    const over = capacity && sum > capacity;
    const hint = over ? 'Для полной загрузки на GPU места не хватит. Выбери меньший квант, сократи контекст или используй RAM.' :
      !known ? 'Нет данных для расчёта KV-кэша. Показан только размер файлов.' :
      'Оценка для одного слота без рабочих буферов и дополнительных состояний. Реальный расход может отличаться.';
    host.classList.toggle('over', !!over);
    host.innerHTML = `<strong>${known ? 'Оценка памяти' : 'Объём файлов'} · ${fmtBytes(sum)}</strong>
      ${capacity ? `<div class="capacity" aria-hidden="true"><i style="width:${Math.min(100,total/capacity*100)}%"></i><b style="width:${Math.min(100,kv/capacity*100)}%"></b></div>` : ''}
      <div>${esc(parts.join(' + '))}${capacity ? ' · Всего на GPU ' + fmtBytes(capacity) : ''}</div>
      <div>${esc(hint)}${!known && over ? ' KV-кэш не учтён.' : ''}</div>`;
  }

  function renderRepoDetail() {
    const data = state.hfDetail;
    const host = $('#hf-detail');
    if (!data) { host.innerHTML = ''; return; }
    const quants = data.quants || [];
    const mmprojs = data.mmprojs || [];
    if (!quants.length) {
      host.innerHTML = `<div class="panel-card hf-detail-card"><div class="hf-detail-head"><div><h2>${esc(data.repo)}</h2><p class="muted small">В этом репозитории не нашлось основных GGUF-файлов.</p></div></div></div>`;
      return;
    }
    const firstIndex = preferredQuantIndex(quants);
    const quantRows = quants.map((q, i) => `
      <label class="quant-row">
        <input type="radio" name="quant" value="${esc(q.quant)}" ${i === firstIndex ? 'checked' : ''}>
        <span class="quant-main">
          <span class="quant-name">${esc(q.quant)}</span>
          <span class="quant-size">${esc(fmtBytes(q.size))}${q.parts > 1 ? ` · ${q.parts} файла` : ''}</span>
        </span>
        <span class="fit-tag fit-${esc(q.fits)}">${esc(fitLabel(q.fits))}</span>
      </label>`).join('');
    const mmprojHtml = mmprojs.length ? `
      <label class="check-row">
        <input type="checkbox" name="mmproj" checked>
        <span>Скачать mmproj — модель сможет смотреть картинки<small>${esc(mmprojs.map((m) => m.name).join(', '))}. Если картинки не нужны, галочку можно снять.</small></span>
      </label>` : '';
    host.innerHTML = `
      <div class="panel-card hf-detail-card">
        <div class="hf-detail-head">
          <div>
            <h2>${esc(data.repo)}</h2>
            <p class="muted small">Выбери квант — я скачаю файлы, проверю SHA256 и добавлю модель в движок.</p>
          </div>
          <button class="btn btn-ghost" type="button" id="hf-detail-close">Закрыть</button>
        </div>
        <div class="quant-help">
          <p>Начни с <strong>Q4_K_M</strong> для баланса размера и качества. IQ4_XS компактнее, а Q5 и Q6 сохраняют больше точности. Размер весов указан без кэша.</p>
        </div>
        <form id="dl-form" class="dl-form">
          <div class="quant-list" role="radiogroup" aria-label="Квант">${quantRows}</div>
          <p id="dl-quant-hint" class="quant-hint"></p>
          <div class="form-grid dl-form-fields">
            <label class="field">Имя модели
              <input name="name" type="text" required pattern="[A-Za-z0-9][A-Za-z0-9._-]{1,62}" maxlength="63" value="${esc(data.nameDefault)}">
              <small>Латинские буквы, цифры, точка, дефис. Можно с заглавной — сохраню в нижнем. Это имя появится в чате и API.</small>
            </label>
            <label class="field">Контекст, токенов
              <input name="ctx" type="number" step="512" min="512" max="16777216" value="32768" required>
            </label>
            ${mmprojHtml}
          </div>
          <div id="memory-estimate" role="status"></div>
          <div class="dl-form-actions">
            <span class="dl-total" id="dl-total"></span>
            <button class="btn btn-primary" type="submit">Скачать и добавить</button>
          </div>
        </form>
      </div>`;
    const form = $('#dl-form');
    const updateTotal = () => {
      const quantName = form.querySelector('input[name="quant"]:checked')?.value;
      const q = quants.find((x) => x.quant === quantName);
      const hint = $('#dl-quant-hint');
      if (hint) hint.textContent = q ? `Выбрано: ${q.quant} — ${quantHint(q.quant)}` : '';
      let total = q ? q.size : 0;
      const mm = form.querySelector('input[name="mmproj"]');
      if (mm && mm.checked && data.mmprojs?.length) total += data.mmprojs[0].size || 0;
      showEstimate(total, Number(form.elements.ctx.value), data.cache);
      $('#dl-total').innerHTML = total ? `Будет скачано: <strong>${esc(fmtBytes(total))}</strong>` : '';
    };
    form.addEventListener('input', updateTotal);
    renderDownloadLock();
    updateTotal();
    $('#hf-detail-close')?.addEventListener('click', () => { state.hfDetail = null; closeRepoDetail(); });
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const fd = new FormData(form);
      const payload = {
        name: normalizeModelName(fd.get('name')),
        repo: data.repo,
        quant: String(fd.get('quant') || ''),
        ctx: Number(fd.get('ctx') || 0),
        mmproj: !!(form.querySelector('input[name="mmproj"]')?.checked),
      };
      if (!/^[a-z0-9][a-z0-9._-]{1,62}$/.test(payload.name)) { toast('Имя модели: латинские буквы, цифры, точка, дефис (2–63 символа). Регистр не важен.', 'error'); return; }
      if (!payload.quant) { toast('Выбери квант.', 'error'); return; }
      if (activeEngine() !== 'llamacpp') { toast('Скачивание моделей доступно только с движком llama.cpp.', 'error'); return; }
      if (state.demo) { toast('Демо-режим: скачивание доступно на сервере.'); return; }
      const submit = form.querySelector('button[type="submit"]');
      submit.dataset.pending = 'yes'; submit.disabled = true; submit.textContent = 'Запускаю…';
      try {
        await api('/api/downloads', { method: 'POST', body: payload });
        toast('Скачивание запущено', 'success');
        state.hfDetail = null;
        closeRepoDetail();
        setView('download');
        refreshState();
      } catch (e) {
        delete submit.dataset.pending; submit.disabled = false; submit.textContent = 'Скачать и добавить';
        toast(e.message, 'error');
      }
    });
  }
  function closeRepoDetail() {
    $('#hf-detail').innerHTML = '';
  }

  function renderDownloads() {
    const allJobs = state.data?.downloads || [];
    const list = allJobs.filter((job) => job.status !== 'done');
    const currentIds = new Set(allJobs.map((job) => job.id));
    for (const [id, prev] of state.lastDownloads.entries()) {
      if (!currentIds.has(id) && prev.status && prev.status !== 'error' && prev.status !== 'done') {
        toast(`Модель «${prev.name}» добавлена`, 'success');
      }
    }
    state.lastDownloads = new Map(list.map((job) => [job.id, { status: job.status, name: job.name }]));
    const host = $('#downloads-list');
    const empty = $('#downloads-empty');
    if (!host) return;
    empty.classList.toggle('hidden', list.length > 0);
    host.innerHTML = list.map((job) => {
      const total = Number(job.total_bytes) || 0;
      const done = Number(job.downloaded_bytes) || 0;
      const percent = total > 0 ? Math.min(100, Math.max(0, (done / total) * 100)) : 0;
      const label = JOB_LABELS[job.status] || job.status || '';
      const isError = job.status === 'error';
      return `
        <div class="job ${isError ? 'is-error' : ''}">
          <div class="job-head">
            <span class="job-title">${esc(job.name || job.repo || 'Загрузка')}</span>
            <span class="job-percent">${percent.toFixed(0)}%</span>
          </div>
          <div class="job-meta">${esc(job.repo || '')}${job.quant ? ` · ${esc(job.quant)}` : ''} · ${esc(fmtBytes(done))} из ${esc(fmtBytes(total))}</div>
          <div class="meter" aria-hidden="true"><span style="width:${percent.toFixed(1)}%"></span></div>
          <div class="job-phase">${esc(label)}${job.error ? ` — ${esc(job.error)}` : ''}</div>
        </div>`;
    }).join('');
  }

  // ---------- LoRA ----------
  function loraSlug(value) {
    let name = String(value || '').toLowerCase().replace(/[^a-z0-9._-]+/g, '-').replace(/^[-._]+|[-._]+$/g, '');
    if (!/^[a-z0-9]/.test(name)) name = `lora-${name}`;
    return name.slice(0, 60).replace(/[-._]+$/g, '') || 'lora';
  }

  function renderLoras() {
    const loras = state.data?.loras || [];
    const host = $('#loras-list');
    const empty = $('#loras-empty');
    if (!host) return;
    empty.classList.toggle('hidden', loras.length > 0);
    host.innerHTML = loras.map((lora) => {
      const used = Array.isArray(lora.used_by) ? lora.used_by : [];
      const source = lora.base_model ? `база: ${lora.base_model}` : (lora.source || '');
      return `
        <div class="key-row" data-lora-id="${esc(lora.id)}">
          <div class="key-info">
            <div class="key-name">${esc(lora.name || lora.file)}</div>
            <div class="key-meta">${esc(lora.file)} · ${esc(fmtBytes(lora.size))} · ${lora.kind === 'peft' ? 'PEFT → GGUF' : 'готовый GGUF'}${source ? ` · ${esc(source)}` : ''}</div>
            <div class="key-meta">${used.length ? `Привязан: ${used.map((x) => esc(x)).join(', ')}` : 'Не привязан к моделям'}${lora.exists === false ? ' · <span style="color:var(--color-danger)">файл отсутствует на диске</span>' : ''}</div>
          </div>
          <button class="btn btn-ghost key-revoke" type="button" data-delete-lora="${esc(lora.id)}">Удалить</button>
        </div>`;
    }).join('');
  }

  $('#loras-list')?.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-delete-lora]');
    if (!button) return;
    const row = button.closest('[data-lora-id]');
    const name = row?.querySelector('.key-name')?.textContent || 'LoRA';
    if (!window.confirm(`Удалить LoRA «${name}» с диска?`)) return;
    if (state.demo) { toast('Демо-режим: действие доступно на сервере.'); return; }
    try {
      await api(`/api/loras/${encodeURIComponent(button.dataset.deleteLora)}`, { method: 'DELETE' });
      toast('LoRA удалён', 'success');
      refreshState();
    } catch (e) { toast(e.message, 'error'); }
  });

  function renderLoraJobs() {
    const allJobs = state.data?.lora_jobs || [];
    const list = allJobs.filter((job) => job.status !== 'done');
    const currentIds = new Set(allJobs.map((job) => job.id));
    for (const [id, prev] of state.lastLoraJobs.entries()) {
      if (!currentIds.has(id) && prev.status && prev.status !== 'error' && prev.status !== 'done') {
        toast(`LoRA «${prev.name}» установлен`, 'success');
      }
    }
    state.lastLoraJobs = new Map(list.map((job) => [job.id, { status: job.status, name: job.name }]));
    const host = $('#lora-jobs-list');
    const empty = $('#lora-jobs-empty');
    if (!host) return;
    empty.classList.toggle('hidden', list.length > 0);
    host.innerHTML = list.map((job) => {
      const total = Number(job.total_bytes) || 0;
      const done = Number(job.downloaded_bytes) || 0;
      const percent = total > 0 ? Math.min(100, Math.max(0, (done / total) * 100)) : 0;
      const label = JOB_LABELS[job.status] || job.status || '';
      const isError = job.status === 'error';
      return `
        <div class="job ${isError ? 'is-error' : ''}">
          <div class="job-head">
            <span class="job-title">${esc(job.name || 'LoRA')}</span>
            <span class="job-percent">${job.status === 'converting' ? '…' : `${percent.toFixed(0)}%`}</span>
          </div>
          <div class="job-meta">${esc(job.repo || '')} · ${job.kind === 'peft' ? 'PEFT → GGUF' : 'GGUF'} · ${esc(fmtBytes(done))} из ${esc(fmtBytes(total))}</div>
          <div class="meter" aria-hidden="true"><span style="width:${job.status === 'converting' ? '100' : percent.toFixed(1)}%"></span></div>
          <div class="job-phase">${esc(label)}${job.error ? ` — ${esc(job.error)}` : ''}</div>
        </div>`;
    }).join('');
  }

  function renderLoraInspect() {
    const host = $('#lora-inspect-results');
    if (!host) return;
    const info = state.loraInspect;
    if (!info) { host.innerHTML = ''; return; }
    const ggufs = info.ggufs || [];
    const pefts = info.pefts || [];
    if (!ggufs.length && !pefts.length) {
      host.innerHTML = '<p class="muted small">В репозитории не нашлось ни GGUF-файлов, ни PEFT-адаптеров (adapter_config.json).</p>';
      return;
    }
    let html = '';
    if (ggufs.length) {
      html += '<div class="lora-group-title">Готовые GGUF-файлы</div>';
      html += '<p class="form-hint">Скачивай только LoRA-адаптер, а не основную модель. Если сомневаешься — лучше возьми PEFT-адаптер ниже: там точно адаптер.</p>';
      html += ggufs.map((item) => `
        <button class="lora-option" type="button" data-lora-kind="gguf" data-lora-path="${esc(item.path)}">
          <span class="lora-option-main">
            <span class="lora-option-title">${esc(item.name)}</span>
            <span class="lora-option-meta">${esc(fmtBytes(item.size))}</span>
          </span>
          <span class="lora-option-action">Установить →</span>
        </button>`).join('');
    }
    if (pefts.length) {
      html += '<div class="lora-group-title">PEFT-адаптеры — сконвертирую в GGUF</div>';
      html += pefts.map((item) => {
        const bits = [];
        if (item.base_model) bits.push(`база: ${item.base_model}`);
        if (item.rank) bits.push(`ранг: ${item.rank}`);
        bits.push(fmtBytes(item.size));
        if (!item.supported) bits.push(item.reason || 'не поддерживается');
        return `
          <button class="lora-option" type="button" data-lora-kind="peft" data-lora-dir="${esc(item.dir)}" ${item.supported ? '' : 'disabled'}>
            <span class="lora-option-main">
              <span class="lora-option-title">${esc(item.name)}</span>
              <span class="lora-option-meta">${esc(bits.join(' · '))}</span>
            </span>
            <span class="lora-option-action">${item.supported ? 'Установить и сконвертировать →' : 'Не поддерживается'}</span>
          </button>`;
      }).join('');
    }
    host.innerHTML = html;
  }

  $('#lora-inspect-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const repo = $('#lora-repo').value.trim();
    const status = $('#lora-inspect-status');
    const host = $('#lora-inspect-results');
    if (!repo) { toast('Вставь репозиторий Hugging Face.', 'error'); return; }
    if (state.demo) { status.classList.remove('hidden'); status.textContent = 'Демо-режим: поиск LoRA доступен на сервере.'; host.innerHTML = ''; return; }
    status.classList.remove('hidden'); status.textContent = 'Смотрю репозиторий…';
    host.innerHTML = '';
    try {
      const data = await api(`/api/loras/inspect?repo=${encodeURIComponent(repo)}`);
      state.loraInspect = data;
      status.classList.add('hidden');
      renderLoraInspect();
    } catch (e) {
      status.classList.add('hidden');
      toast(e.message, 'error');
    }
  });

  $('#lora-inspect-results')?.addEventListener('click', (event) => {
    const button = event.target.closest('.lora-option');
    if (!button || button.disabled) return;
    const info = state.loraInspect;
    if (!info) return;
    const kind = button.dataset.loraKind;
    if (kind === 'gguf') {
      const item = (info.ggufs || []).find((x) => x.path === button.dataset.loraPath);
      if (item) openLoraInstallModal(kind, item, info.repo);
    } else if (kind === 'peft') {
      const item = (info.pefts || []).find((x) => x.dir === button.dataset.loraDir);
      if (item) openLoraInstallModal(kind, item, info.repo);
    }
  });

  function openLoraInstallModal(kind, item, repo) {
    const defaultName = loraSlug(kind === 'gguf' ? item.name.replace(/\.gguf$/i, '') : (item.name || repo.split('/').pop()));
    const source = kind === 'gguf' ? item.name : (item.dir || repo.split('/').pop() || repo);
    const baseField = kind === 'peft'
      ? `<label class="field">Базовая модель для конвертера (необязательно)
           <input name="base_model" type="text" value="${esc(item.base_model || '')}" placeholder="Qwen/Qwen2.5-0.5B-Instruct">
           <small>Обычно берётся из adapter_config.json. Укажи, только если конвертер не смог её загрузить.</small>
         </label>`
      : '';
    const html = `
      <div class="modal-backdrop" data-close-modal="1">
        <div class="modal" role="dialog" aria-modal="true" aria-labelledby="lora-install-title">
          <div class="modal-head">
            <div>
              <h2 id="lora-install-title">${kind === 'peft' ? 'Установить и сконвертировать LoRA' : 'Установить LoRA'}</h2>
              <p>${esc(repo)} · <code>${esc(source)}</code></p>
            </div>
            <button class="icon-btn modal-close" type="button" data-close-modal="1" aria-label="Закрыть">
              <svg class="icon"><use href="#i-x"></use></svg>
            </button>
          </div>
          <form id="lora-install-form">
            <div class="form-grid">
              <label class="field">Имя LoRA
                <input name="name" type="text" required pattern="[A-Za-z0-9][A-Za-z0-9._-]{1,62}" maxlength="63" value="${esc(defaultName)}">
                <small>Латинские буквы, цифры, точка, дефис. Можно с заглавной — сохраню в нижнем. Файл сохранится как <code>loras/имя.gguf</code>.</small>
              </label>
              ${baseField}
            </div>
            <p class="modal-hint">${kind === 'peft' ? 'Сначала скачаю adapter_config.json и веса, затем сконвертирую их в GGUF. Это может занять несколько минут.' : 'Скачаю GGUF-файл в папку LoRA. Проверь, что это действительно LoRA-адаптер, а не основная модель.'} Сила и привязка к модели задаются потом в «Модели» → «Настроить».</p>
            <div class="modal-foot">
              <span></span>
              <div class="modal-actions">
                <button class="btn btn-secondary" type="button" data-close-modal="1">Отмена</button>
                <button class="btn btn-primary" type="submit">${kind === 'peft' ? 'Скачать и сконвертировать' : 'Скачать'}</button>
              </div>
            </div>
          </form>
        </div>
      </div>`;
    openModal(html);
    const form = $('#lora-install-form');
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const fd = new FormData(form);
      const name = normalizeModelName(fd.get('name'));
      if (!/^[a-z0-9][a-z0-9._-]{1,62}$/.test(name)) {
        toast('Имя LoRA: латинские буквы, цифры, точка, дефис (2–63 символа). Регистр не важен.', 'error');
        return;
      }
      if (state.demo) { toast('Демо-режим: установка LoRA доступна на сервере.'); return; }
      const payload = { repo, kind, name };
      if (kind === 'gguf') payload.file = item.path;
      else {
        payload.dir = item.dir;
        const base = String(fd.get('base_model') || '').trim();
        if (base) payload.base_model = base;
      }
      const submit = form.querySelector('button[type="submit"]');
      submit.dataset.pending = 'yes'; submit.disabled = true; submit.textContent = 'Запускаю…';
      try {
        await api('/api/loras/install', { method: 'POST', body: payload });
        closeModal();
        toast('Установка LoRA запущена', 'success');
        $('#lora-inspect-results').innerHTML = '';
        state.loraInspect = null;
        refreshState();
      } catch (e) {
        submit.disabled = false; submit.textContent = kind === 'peft' ? 'Скачать и сконвертировать' : 'Скачать';
        toast(e.message, 'error');
      }
    });
  }

  // ---------- keys ----------
  function keyUsage(key) {
    const day = state.data.usage?.keys?.[key.id] || {};
    const count = day.requests || 0;
    const max = key.daily_limit || 0;
    const ratio = max ? Math.min(100, count / max * 100) : 0;
    return `<strong>${nf(count)} ${max ? '/ ' + nf(max) : '· без лимита'}</strong>
      ${max ? `<div class="capacity ${ratio >= 100 ? 'over' : ''}"><i style="width:${ratio}%"></i></div>` : ''}
      <small>${day.measured ? nf(day.input + day.output) + ' ток.' : 'Нет данных о токенах'}${day.errors ? ' · Ошибок ' + nf(day.errors) : ''}</small>`;
  }

  function renderUsage() {
    const data = state.data?.usage;
    if (!data) return;
    const stamp = JSON.stringify(data.history) + data.day;
    if (stamp === state.renderedUsage && $('#usage').querySelector('h2')) return;
    state.renderedUsage = stamp;
    const byDay = new Map(data.history.map(d => [d.day, d]));
    const today = byDay.get(data.day) || {};
    const max = Math.max(1, ...data.history.map(d => d.requests));
    const days = Array.from({length: 7}, (_, i) => {
      const dt = new Date(data.day + 'T12:00:00Z');
      dt.setUTCDate(dt.getUTCDate() + i - 6);
      const n = byDay.get(dt.toISOString().slice(0,10))?.requests || 0;
      const label = dt.toLocaleDateString('ru-RU', {day:'2-digit', month:'2-digit', timeZone:'UTC'});
      return `<div class="day" title="${label} · ${nf(n)}"><span>${nf(n)}</span><i style="height:${Math.max(2, n/max*64)}px"></i><time>${label}</time></div>`;
    });
    const speed = today.decode_ms > 0 ? nf(today.timed_tokens * 1000 / today.decode_ms, 1) : '—';
    $('#usage').innerHTML = `<h2>Запросы за 7 дней</h2>
      <div class="flow num"><div class="week">${days.join('')}</div>
      <dl class="totals">
        <div><dt>Сегодня</dt><dd>${nf(today.requests || 0)}</dd></div>
        <div><dt>С ошибкой</dt><dd>${nf(today.errors || 0)}</dd></div>
        <div><dt>Токены входа</dt><dd>${today.measured ? nf(today.input) : '—'}</dd></div>
        <div><dt>Токены ответа</dt><dd>${today.measured ? nf(today.output) : '—'}</dd></div>
        <div class="rate"><dt>Генерация за сегодня</dt><dd>${speed} ток/с</dd></div>
      </dl></div>
      <p class="muted small">Учитываются принятые POST-запросы к /v1, включая ошибки. За сегодня движок сообщил токены для ${nf(today.measured || 0)} из ${nf(today.requests || 0)} запросов. Скорость доступна при наличии замеров движка.</p>`;
  }

  $('#keys-list').addEventListener('click', event => {
    const button = event.target.closest('[data-limit]');
    if (!button) return;
    const key = state.data.keys.find(k => k.id === button.dataset.limit);
    if (!key) return;
    openModal(`<div class="modal-backdrop" data-close-modal>
      <section class="modal quota" role="dialog" aria-modal="true" aria-labelledby="quota-title">
        <form id="quota-form"><header class="modal-head"><h2 id="quota-title">Лимит для «${esc(key.name)}»</h2></header>
        <label class="field">Запросов в сутки<input type="number" name="limit" min="0" max="10000000" step="1" value="${key.daily_limit || ''}" placeholder="Без лимита"></label>
        <p>Оставь поле пустым или введи 0 для снятия лимита. После исчерпания API вернёт ошибку 429 до полуночи по Москве. Уже сделанные запросы сохранятся.</p>
        ${key.name === 'open-webui' ? '<p class="notice">Этот ключ обслуживает чат. Лимит затронет всех его пользователей.</p>' : ''}
        <footer class="modal-foot"><button type="button" class="btn btn-secondary" data-close-modal>Отмена</button>
        <button class="btn btn-primary" type="submit">Сохранить</button></footer></form>
      </section></div>`);
    $('#quota-form').addEventListener('submit', async e => {
      e.preventDefault();
      const daily_limit = Number(e.currentTarget.elements.limit.value);
      try {
        if (state.demo) key.daily_limit = daily_limit;
        else await api(`/api/keys/${encodeURIComponent(key.id)}`, {method: 'PATCH', body:{daily_limit}});
        closeModal();
        if (state.demo) renderKeys(); else await refreshState(true);
        toast('Лимит сохранён', 'success');
      } catch (error) { toast(error.message, 'error'); }
    });
  });
  function renderKeys() {
    const keys = (state.data?.keys || []).slice().sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
    const host = $('#keys-list');
    const empty = $('#keys-empty');
    if (!host) return;
    const stamp = JSON.stringify([keys, state.data?.usage?.keys]);
    if (state.renderedKeys === stamp) return;
    state.renderedKeys = stamp;
    empty.classList.toggle('hidden', keys.length > 0);
    host.innerHTML = keys.map((key) => `
      <div class="key-row" data-key-id="${esc(key.id)}">
        <div class="key-info">
          <div class="key-name">${esc(key.name || 'Без названия')}</div>
          <div class="key-meta">${esc(key.prefix || '')} · создан ${esc(fmtDate(key.created_at))}${key.last_used_at ? ` · использован ${esc(fmtDate(key.last_used_at))}` : ''}</div>
        </div>
        <div class="key-count num">${keyUsage(key)}</div>
        <button class="btn btn-secondary" type="button" data-limit="${esc(key.id)}">Лимит</button>
        <button class="btn btn-ghost key-revoke" type="button" data-revoke="${esc(key.id)}">Отозвать</button>
      </div>`).join('');
  }
  $('#key-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const input = $('#key-name');
    const name = input.value.trim();
    if (!name) { toast('Придумай название ключу.', 'error'); return; }
    if (state.demo) { toast('Демо-режим: создание ключа доступно на сервере.'); return; }
    const button = event.submitter || event.target.querySelector('button[type="submit"]');
    if (button) button.disabled = true;
    try {
      const data = await api('/api/keys', { method: 'POST', body: { name, daily_limit: Number($('#key-limit').value) } });
      $('#key-limit').value = '';
      input.value = '';
      $('#new-key-value').textContent = data.key;
      $('#new-key-box').classList.remove('hidden');
      toast('Ключ создан', 'success');
      refreshState();
    } catch (e) { toast(e.message, 'error'); }
    finally { if (button) button.disabled = false; }
  });
  $('#keys-list')?.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-revoke]');
    if (!button) return;
    const row = button.closest('[data-key-id]');
    const name = row?.querySelector('.key-name')?.textContent || 'ключ';
    const consequence = name === 'open-webui' ? 'Чат Open WebUI потеряет доступ к моделям.' : 'Клиенты с этим ключом потеряют доступ.';
    if (!window.confirm(`Отозвать ключ «${name}»? ${consequence}`)) return;
    if (state.demo) { toast('Демо-режим: действие доступно на сервере.'); return; }
    try {
      await api(`/api/keys/${encodeURIComponent(button.dataset.revoke)}`, { method: 'DELETE' });
      toast('Ключ отозван', 'success');
      refreshState();
    } catch (e) { toast(e.message, 'error'); }
  });
  $('#copy-new-key')?.addEventListener('click', () => copyText($('#new-key-value').textContent, 'Ключ скопирован'));
  $('#copy-api-url')?.addEventListener('click', () => copyText($('#api-url').textContent, 'Адрес скопирован'));

  // ---------- misc wiring ----------
  $$('[data-switch-engine]').forEach((button) => button.addEventListener('click', async () => {
    const target = button.dataset.switchEngine;
    const active = activeEngine();
    const targetName = ENGINE_NAMES[target] || target;
    let question;
    if (target === 'strata') {
      question = active === 'strata'
        ? 'Запустить Strata? Llama.cpp и ComfyUI должны быть остановлены; это займёт около минуты.'
        : 'Переключить движок на Strata? Llama.cpp и ComfyUI будут остановлены, чат и API будут недоступны 1–2 минуты, а список моделей в Open WebUI изменится. Продолжить?';
    } else {
      question = active === 'llamacpp'
        ? 'Запустить llama.cpp и ComfyUI? Это займёт немного времени.'
        : 'Переключить движок на llama.cpp? Strata будет остановлена, llama.cpp и ComfyUI запустятся заново. Чат будет недоступен около минуты. Продолжить?';
    }
    if (!window.confirm(question)) return;
    if (state.demo) { toast('Демо-режим: переключение движка доступно на сервере.'); return; }
    button.disabled = true;
    try {
      await api('/api/engines/switch', { method: 'POST', body: { engine: target } });
      toast(`Переключаю движок на ${targetName}…`);
      refreshState();
    } catch (e) {
      button.disabled = false;
      toast(e.message, 'error');
    }
  }));

  document.addEventListener('click', (event) => {
    const link = event.target.closest('[data-goto-view]');
    if (!link) return;
    event.preventDefault();
    closeModal();
    setView(link.dataset.gotoView);
  });

  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshState(); });
  window.addEventListener('focus', () => { refreshState(); });

  const gotoDownload = () => setView('download');
  $('#goto-download')?.addEventListener('click', gotoDownload);
  $('#empty-download')?.addEventListener('click', gotoDownload);
  $('#op-dismiss')?.addEventListener('click', async () => {
    if (state.demo) { state.data.operation = null; renderAll(); return; }
    try { await api('/api/operation/clear', { method: 'POST' }); refreshState(); } catch (e) { toast(e.message, 'error'); }
  });

  const initialHash = (location.hash || '').replace('#', '');
  if (Object.hasOwn(VIEW_META, initialHash)) state.view = initialHash;
  if (window.__PANEL_DEMO_VIEW__ && VIEW_META[window.__PANEL_DEMO_VIEW__]) state.view = window.__PANEL_DEMO_VIEW__;

  initAuth();
})();
