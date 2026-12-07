(function () {
  const $ = (sel, root = document) => root.querySelector(sel);
  const  = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function toast(msg, isError) {
    const el = #toast;
    if (!el) return;
    el.textContent = msg;
    el.classList.toggle('error', !!isError);
    el.classList.remove('hidden');
    clearTimeout(window.__toastTimer);
    window.__toastTimer = setTimeout(() => el.classList.add('hidden'), 3200);
  }
  window.toast = toast;

  async function postJSON(url, body) {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    return data;
  }
  window.postJSON = postJSON;

  // ---------------- Sync (dashboard) ----------------
  let syncPoll = null;
  window.startSync = async function startSync(full) {
    const btn = #btn-sync;
    const btnFull = #btn-sync-full;
    const panel = #sync-panel;
    if (btn) btn.disabled = true;
    if (btnFull) btnFull.disabled = true;
    if (panel) panel.classList.remove('hidden');
    try {
      await postJSON('/api/sync', { full: !!full });
      toast(full ? 'Запущено полное обновление...' : 'Запущено обновление...');
      if (syncPoll) clearInterval(syncPoll);
      syncPoll = setInterval(pollSyncStatus, 1500);
      pollSyncStatus();
    } catch (e) {
      toast(e.message || 'Ошибка запуска синхронизации', true);
      if (btn) btn.disabled = false;
      if (btnFull) btnFull.disabled = false;
    }
  };

  async function pollSyncStatus() {
    try {
      const res = await fetch('/api/sync/status');
      if (!res.ok) return;
      const s = await res.json();
      renderSyncStatus(s);
      if (!s.running) {
        if (syncPoll) { clearInterval(syncPoll); syncPoll = null; }
        const btn = #btn-sync;
        const btnFull = #btn-sync-full;
        if (btn) btn.disabled = false;
        if (btnFull) btnFull.disabled = false;
        if (s.phase === 'done') {
          toast('Синхронизация завершена. Обновляю страницу...');
          setTimeout(() => window.location.reload(), 1200);
        } else if (s.phase === 'error') {
          toast('Ошибка синхронизации: ' + (s.error || 'unknown'), true);
        }
      }
    } catch (_) { /* ignore */ }
  }

  function renderSyncStatus(s) {
    const panel = #sync-panel;
    if (!panel) return;
    if (s.running || s.phase === 'error' || s.phase === 'done') panel.classList.remove('hidden');
    const phase = #sync-phase;
    const msg = #sync-msg;
    const pct = #sync-pct;
    const bar = #sync-bar;
    if (phase) phase.textContent = s.phase || '';
    if (msg) msg.textContent = s.message || (s.error ? ('Ошибка: ' + s.error) : '—');
    const p = typeof s.progress === 'number' ? s.progress : 0;
    if (pct) pct.textContent = p + '%';
    if (bar) bar.style.width = Math.max(0, Math.min(100, p)) + '%';
  }

  // Auto-show sync status on dashboard load
  document.addEventListener('DOMContentLoaded', () => {
    if (#sync-panel) {
      pollSyncStatus();
      // keep polling in case a sync is already running
      syncPoll = setInterval(pollSyncStatus, 2000);
    }
    renderHistoryChart();
    applyAchFilter();
  });

  // ---------------- History chart (simple canvas, no deps) ----------------
  function renderHistoryChart() {
    const canvas = #historyChart;
    const data = window.__SNAPSHOTS__;
    if (!canvas || !Array.isArray(data) || data.length < 2) return;
    const ctx = canvas.getContext('2d');
    const dpr = window.devicePixelRatio || 1;
    const cssW = canvas.clientWidth || 1000;
    const cssH = 280;
    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    ctx.scale(dpr, dpr);
    const W = cssW, H = cssH;
    const pad = { l: 46, r: 20, t: 16, b: 34 };
    const iw = W - pad.l - pad.r;
    const ih = H - pad.t - pad.b;

    const vals = data.map(d => Number(d.avg_completion || 0));
    const minY = 0;
    const maxY = Math.max(100, Math.ceil(Math.max.apply(null, vals) / 10) * 10);
    const xFor = (i) => pad.l + (i * iw / (data.length - 1));
    const yFor = (v) => pad.t + ih - ((v - minY) / (maxY - minY || 1)) * ih;

    // bg
    ctx.clearRect(0, 0, W, H);
    // grid
    ctx.strokeStyle = '#1d2a38';
    ctx.lineWidth = 1;
    ctx.fillStyle = '#8fa0b0';
    ctx.font = '12px Inter, sans-serif';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    const steps = 5;
    for (let i = 0; i <= steps; i++) {
      const v = minY + (maxY - minY) * (i / steps);
      const y = yFor(v);
      ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(W - pad.r, y); ctx.stroke();
      ctx.fillText(Math.round(v) + '%', pad.l - 8, y);
    }
    // x labels
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const labelEvery = Math.max(1, Math.floor(data.length / 8));
    for (let i = 0; i < data.length; i++) {
      if (i % labelEvery !== 0 && i !== data.length - 1) continue;
      const x = xFor(i);
      const label = String(data[i].snapshot_date || '').slice(5); // MM-DD
      ctx.fillStyle = '#8fa0b0';
      ctx.fillText(label, x, H - pad.b + 8);
    }
    // area
    ctx.beginPath();
    ctx.moveTo(xFor(0), yFor(vals[0]));
    for (let i = 1; i < vals.length; i++) ctx.lineTo(xFor(i), yFor(vals[i]));
    ctx.lineTo(xFor(vals.length - 1), yFor(0));
    ctx.lineTo(xFor(0), yFor(0));
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, pad.t, 0, pad.t + ih);
    grad.addColorStop(0, 'rgba(102,192,244,0.28)');
    grad.addColorStop(1, 'rgba(102,192,244,0.02)');
    ctx.fillStyle = grad;
    ctx.fill();
    // line
    ctx.beginPath();
    ctx.moveTo(xFor(0), yFor(vals[0]));
    for (let i = 1; i < vals.length; i++) ctx.lineTo(xFor(i), yFor(vals[i]));
    ctx.strokeStyle = '#66c0f4';
    ctx.lineWidth = 2.5;
    ctx.stroke();
    // points
    for (let i = 0; i < vals.length; i++) {
      ctx.beginPath();
      ctx.arc(xFor(i), yFor(vals[i]), 3, 0, Math.PI * 2);
      ctx.fillStyle = '#8fd3ff';
      ctx.fill();
    }
  }
  // ---------------- Game page: filters ----------------
  window.applyAchFilter = function applyAchFilter() {
    const onlyRemaining = #filter-remaining?.checked;
    const showUnach = #filter-unachievable?.checked;
    const cards = ('.ach-card');
    let shown = 0;
    cards.forEach(card => {
      const achieved = card.dataset.achieved === '1';
      const unach = card.dataset.unachievable === '1';
      let visible = true;
      if (onlyRemaining && achieved) visible = false;
      if (!showUnach && unach) visible = false; // hide unachievable by default? better show by default; checkbox means "show" -> invert
      // Actually: checkbox "Показать недостижимые" checked => show them; unchecked => hide them
      card.style.display = visible ? '' : 'none';
      if (visible) shown++;
    });
    // If "show unachievable" is unchecked, hide unachievable
    if (!showUnach) {
      cards.forEach(card => {
        if (card.dataset.unachievable === '1') card.style.display = 'none';
      });
    }
    // recompute shown
    shown = cards.filter(c => c.style.display !== 'none').length;
    const label = #ach-count;
    if (label) label.textContent = shown + ' / ' + cards.length;
  };

  // ---------------- Game page: now playing / completed ----------------
  window.toggleNowPlaying = async function toggleNowPlaying(appid) {
    try {
      const r = await postJSON('/game/' + appid + '/toggle-now-playing', {});
      toast(r.now_playing ? 'Добавлено в «Прохожу сейчас»' : 'Убрано из «Прохожу сейчас»');
      const btn = #btn-now-playing;
      if (btn) btn.textContent = r.now_playing ? 'Убрать из «Прохожу сейчас»' : 'Отметить как «Прохожу сейчас»';
      setTimeout(() => location.reload(), 400);
    } catch (e) { toast(e.message, true); }
  };

  window.toggleManualComplete = async function toggleManualComplete(appid) {
    try {
      const r = await postJSON('/game/' + appid + '/toggle-completed', {});
      toast(r.manual_completed ? 'Отмечено как пройденная' : 'Отметка снята');
      const btn = #btn-manual-complete;
      if (btn) btn.textContent = r.manual_completed ? 'Снять отметку «Пройдена»' : 'Отметить как пройденную (вручную)';
      setTimeout(() => location.reload(), 400);
    } catch (e) { toast(e.message, true); }
  };

  window.refreshGuides = async function refreshGuides(appid) {
    const btn = #btn-refresh-guides;
    if (btn) { btn.disabled = true; btn.textContent = 'Обновляю...'; }
    try {
      const r = await postJSON('/game/' + appid + '/refresh-guides', {});
      toast('Гайды обновлены: ' + (r.updated || 0) + ' из ' + (r.total || 0) + ' (кэш ' + (window.__GUIDE_CACHE_DAYS__ || 7) + ' дн.)');
      setTimeout(() => location.reload(), 800);
    } catch (e) {
      toast(e.message || 'Ошибка обновления гайдов', true);
      if (btn) { btn.disabled = false; btn.textContent = 'Обновить гайды/лайфхаки'; }
    }
  };

  // ---------------- Achievement modal ----------------
  let currentAchievement = null;
  let currentGuideTab = 'ru';

  function getAchievement(apiName) {
    const list = window.__ACHIEVEMENTS__ || [];
    return list.find(a => a.api_name === apiName) || null;
  }

  window.openAchievement = function openAchievement(apiName) {
    const a = getAchievement(apiName);
    if (!a) return;
    currentAchievement = a;
    currentGuideTab = 'ru';

    #m-icon.src = a.achieved ? (a.icon || a.icon_gray) : (a.icon_gray || a.icon);
    #m-icon.style.display = (a.icon || a.icon_gray) ? '' : 'none';
    #m-name.textContent = a.display_name || a.api_name;
    const statusParts = [];
    statusParts.push(a.achieved ? 'Получено' : 'Не получено');
    if (a.achieved && a.unlock_time) {
      try { statusParts.push('дата: ' + new Date(Number(a.unlock_time) * 1000).toLocaleString('ru-RU')); } catch (_) {}
    }
    if (a.unachievable) statusParts.push('НЕДОСТИЖИМО' + (a.unachievable_reason ? ': ' + a.unachievable_reason : ''));
    #m-status.textContent = statusParts.join(' · ');

    // Description / spoiler for hidden
    const descEl = #m-desc;
    const spoilerBtn = #m-spoiler-btn;
    const isHiddenLocked = !!a.hidden && !a.achieved;
    descEl.textContent = a.description || (a.hidden ? 'Описание скрыто.' : 'Нет описания.');
    descEl.dataset.full = a.description || (a.hidden ? 'Описание скрыто разработчиком (hidden achievement).' : 'Нет описания.');
    if (isHiddenLocked && a.description) {
      descEl.textContent = 'Скрытое достижение. Описание скрыто, чтобы избежать спойлеров.';
      descEl.dataset.revealed = '0';
      spoilerBtn.classList.remove('hidden');
    } else {
      descEl.dataset.revealed = '1';
      spoilerBtn.classList.add('hidden');
    }

    // Guides
    #edit-guide-ru.value = a.guide_ru || '';
    #edit-guide-en.value = a.guide_en || '';
    #edit-guide-source.value = a.guide_source || '';
    #edit-guide-url.value = a.guide_url || '';
    renderGuide(a);

    // Lifehacks
    renderLifehacks(a.lifehacks || []);

    // Checklist
    renderChecklist(a.checklist || []);
    #m-share-link.textContent = '';

    // Screenshots
    renderScreenshots(a.screenshots || []);

    // Unachievable controls
    #m-unachievable.checked = !!a.unachievable;
    #m-unachievable-reason.value = a.unachievable_reason || '';

    #ach-modal.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
  };

  window.closeAchievement = function closeAchievement() {
    #ach-modal.classList.add('hidden');
    document.body.style.overflow = '';
    currentAchievement = null;
  };

  window.toggleSpoiler = function toggleSpoiler() {
    const descEl = #m-desc;
    if (!descEl) return;
    if (descEl.dataset.revealed === '1') {
      descEl.textContent = 'Скрытое достижение. Описание скрыто, чтобы избежать спойлеров.';
      descEl.dataset.revealed = '0';
      #m-spoiler-btn.textContent = 'Показать спойлер';
    } else {
      descEl.textContent = descEl.dataset.full || 'Нет описания.';
      descEl.dataset.revealed = '1';
      #m-spoiler-btn.textContent = 'Скрыть спойлер';
    }
  };

  function renderGuide(a) {
    const ru = (a.guide_ru || '').trim();
    const en = (a.guide_en || '').trim();
    const ruEl = #m-guide-ru;
    const enEl = #m-guide-en;
    ruEl.textContent = ru || (en ? 'Русская версия не найдена. Переключитесь на EN или добавьте перевод вручную.' : 'Гайд не найден. Можно добавить вручную ниже.');
    enEl.textContent = en || (ru ? 'English version not found. Switch to RU or add it manually.' : 'No guide found. You can add one manually below.');

    const src = [];
    if (a.guide_source) src.push('Источник: ' + a.guide_source);
    if (a.guide_url) src.push(a.guide_url);
    const srcEl = #m-guide-source;
    if (a.guide_url) {
      srcEl.innerHTML = 'Источник: ' + escapeHtml(a.guide_source || 'link') + ' — <a href="' + escapeAttr(a.guide_url) + '" target="_blank" rel="noopener">' + escapeHtml(a.guide_url) + '</a>';
    } else {
      srcEl.textContent = a.guide_source ? ('Источник: ' + a.guide_source) : 'Источник: не найден (можно заполнить вручную).';
    }

    // Default tab: prefer RU if present, else EN
    switchGuideTab(ru ? 'ru' : (en ? 'en' : 'ru'));
  }

  window.switchGuideTab = function switchGuideTab(tab) {
    currentGuideTab = tab;
    #tab-ru.classList.toggle('active', tab === 'ru');
    #tab-en.classList.toggle('active', tab === 'en');
    #m-guide-ru.classList.toggle('hidden', tab !== 'ru');
    #m-guide-en.classList.toggle('hidden', tab !== 'en');
  };

  function escapeHtml(s) {
    return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
  }
  function escapeAttr(s) { return escapeHtml(s).replace(/'/g, '&#39;'); }
  function renderLifehacks(list) {
    const el = #m-lifehacks;
    if (!el) return;
    if (!Array.isArray(list) || list.length === 0) {
      el.innerHTML = '<div class="muted">Не найдено. Можно добавить вручную ниже.</div>';
      return;
    }
    el.innerHTML = list.map(h => {
      const risky = h.risky ? '<span class="hack-warn">⚠ Может отключить получение достижения (читы/консоль/моды)</span>' : '';
      const outdated = h.outdated ? '<span class="hack-outdated">Возможно неактуально (после патча)</span>' : '';
      const src = h.url
        ? '<a href="' + escapeAttr(h.url) + '" target="_blank" rel="noopener">' + escapeHtml(h.source || 'источник') + '</a>'
        : escapeHtml(h.source || 'источник');
      return '<div class="hack-item">' +
        '<div class="hack-text">' + escapeHtml(h.text || '') + '</div>' +
        '<div class="hack-meta"><span>Источник: ' + src + '</span><span>Дата: ' + escapeHtml(h.date || '—') + '</span>' + risky + outdated + '</div>' +
      '</div>';
    }).join('');
  }

  function renderChecklist(list) {
    const el = #m-checklist;
    if (!el) return;
    const items = Array.isArray(list) ? list : [];
    if (items.length === 0) {
      el.innerHTML = '<div class="muted">Чек-лист пуст. Добавьте пункты (для коллекционных достижений: предмет, локация, координаты, заметка по карте).</div>';
      return;
    }
    el.innerHTML = items.map((item, idx) => {
      const done = !!item.done;
      const metaParts = [];
      if (item.location) metaParts.push('<span>📍 ' + escapeHtml(item.location) + '</span>');
      if (item.coords) metaParts.push('<span>· координаты: ' + escapeHtml(item.coords) + '</span>');
      if (item.mapNote) metaParts.push('<span>· ' + escapeHtml(item.mapNote) + '</span>');
      return '<div class="checklist-item ' + (done ? 'done' : '') + '" data-item-id="' + escapeAttr(item.id || '') + '">' +
        '<div class="checklist-check" onclick="toggleChecklistItem(\'' + escapeAttr(item.id || '') + '\', ' + (!done) + ')">' + (done ? '✓' : (idx + 1)) + '</div>' +
        '<div class="checklist-main">' +
          '<div class="checklist-text">' + escapeHtml(item.text || '') + '</div>' +
          (metaParts.length ? '<div class="checklist-meta muted small">' + metaParts.join('') + '</div>' : '') +
          '<div class="checklist-editor">' +
            '<input class="input" data-k="text" value="' + escapeAttr(item.text || '') + '" placeholder="Текст пункта">' +
            '<input class="input" data-k="location" value="' + escapeAttr(item.location || '') + '" placeholder="Локация">' +
            '<input class="input" data-k="coords" value="' + escapeAttr(item.coords || '') + '" placeholder="Координаты">' +
            '<input class="input" data-k="mapNote" value="' + escapeAttr(item.mapNote || '') + '" placeholder="Отметка на карте / заметка">' +
            '<button class="btn btn-ghost btn-small" onclick="removeChecklistItem(\'' + escapeAttr(item.id || '') + '\')">Удалить</button>' +
          '</div>' +
        '</div>' +
      '</div>';
    }).join('');
  }

  function collectChecklistFromDOM() {
    const items = [];
    ('#m-checklist .checklist-item').forEach((row, i) => {
      const id = row.dataset.itemId || ('item_' + (i + 1));
      const get = (k) => row.querySelector('[data-k="' + k + '"]')?.value || '';
      const wasDone = row.classList.contains('done');
      items.push({
        id,
        text: get('text').trim(),
        location: get('location').trim(),
        coords: get('coords').trim(),
        mapNote: get('mapNote').trim(),
        done: wasDone,
      });
    });
    return items.filter(it => it.text);
  }

  window.addChecklistItem = function addChecklistItem() {
    if (!currentAchievement) return;
    const list = collectChecklistFromDOM();
    list.push({ id: 'item_' + Date.now() + '_' + Math.random().toString(36).slice(2,7), text: '', location: '', coords: '', mapNote: '', done: false });
    // Render with editable empty row
    currentAchievement.checklist = list;
    renderChecklist(list);
  };

  window.removeChecklistItem = function removeChecklistItem(itemId) {
    if (!currentAchievement) return;
    const list = collectChecklistFromDOM().filter(it => it.id !== itemId);
    currentAchievement.checklist = list;
    renderChecklist(list);
  };

  window.toggleChecklistItem = async function toggleChecklistItem(itemId, done) {
    if (!currentAchievement) return;
    // update local
    const list = collectChecklistFromDOM();
    const item = list.find(it => it.id === itemId);
    if (item) item.done = !!done;
    currentAchievement.checklist = list;
    renderChecklist(list);
    // persist single toggle quickly
    try {
      await postJSON('/api/achievement/checklist/toggle', {
        appid: window.__GAME__.appid,
        apiName: currentAchievement.api_name,
        itemId: itemId,
        done: !!done
      });
    } catch (e) {
      // fallback: save full list
      try { await saveChecklistSilent(); } catch (_) {}
    }
  };

  async function saveChecklistSilent() {
    if (!currentAchievement) return;
    const list = collectChecklistFromDOM();
    currentAchievement.checklist = list;
    await postJSON('/api/achievement/checklist', {
      appid: window.__GAME__.appid,
      apiName: currentAchievement.api_name,
      checklist: list
    });
  }

  window.saveChecklist = async function saveChecklist() {
    if (!currentAchievement) return;
    try {
      await saveChecklistSilent();
      toast('Чек-лист сохранён');
    } catch (e) { toast(e.message || 'Ошибка сохранения чек-листа', true); }
  };

  window.shareChecklist = async function shareChecklist() {
    if (!currentAchievement) return;
    try {
      // Save first so shared view sees latest
      await saveChecklistSilent();
      const r = await postJSON('/api/achievement/share', {
        appid: window.__GAME__.appid,
        apiName: currentAchievement.api_name
      });
      const url = (window.__BASE_URL__ || window.location.origin) + r.url;
      #m-share-link.innerHTML = 'Публичная ссылка (read-only): <a href="' + escapeAttr(r.url) + '" target="_blank" rel="noopener">' + escapeHtml(url) + '</a>';
      try { await navigator.clipboard.writeText(url); toast('Ссылка скопирована в буфер обмена'); }
      catch (_) { toast('Ссылка создана (скопируйте её из блока ниже)'); }
    } catch (e) { toast(e.message || 'Ошибка создания ссылки', true); }
  };

  function renderScreenshots(list) {
    const el = #m-screenshots;
    if (!el) return;
    const items = Array.isArray(list) ? list : [];
    if (items.length === 0) {
      el.innerHTML = '<div class="muted">Скриншотов пока нет.</div>';
      return;
    }
    el.innerHTML = items.map(s => {
      const src = s.file_path || s.url || '';
      if (!src) return '';
      return '<a class="screenshot" href="' + escapeAttr(src) + '" target="_blank" rel="noopener"><img src="' + escapeAttr(src) + '" alt="screenshot" loading="lazy"></a>';
    }).join('');
  }

  window.uploadScreenshot = async function uploadScreenshot() {
    if (!currentAchievement) return;
    const input = #screenshot-file;
    const file = input && input.files && input.files[0];
    if (!file) { toast('Выберите файл изображения', true); return; }
    if (file.size > 5 * 1024 * 1024) { toast('Файл слишком большой (макс. 5 МБ)', true); return; }
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const dataUrl = String(reader.result || '');
        const r = await postJSON('/game/' + window.__GAME__.appid + '/achievement/' + encodeURIComponent(currentAchievement.api_name) + '/screenshot', { dataUrl });
        currentAchievement.screenshots = currentAchievement.screenshots || [];
        currentAchievement.screenshots.unshift({ file_path: r.screenshot.file_path });
        renderScreenshots(currentAchievement.screenshots);
        input.value = '';
        toast('Скриншот загружен');
      } catch (e) { toast(e.message || 'Ошибка загрузки', true); }
    };
    reader.readAsDataURL(file);
  };

  window.saveGuideManual = async function saveGuideManual() {
    if (!currentAchievement) return;
    try {
      const payload = {
        appid: window.__GAME__.appid,
        apiName: currentAchievement.api_name,
        guideRu: #edit-guide-ru.value,
        guideEn: #edit-guide-en.value,
        guideSource: #edit-guide-source.value,
        guideUrl: #edit-guide-url.value,
      };
      await postJSON('/api/achievement/meta', payload);
      currentAchievement.guide_ru = payload.guideRu;
      currentAchievement.guide_en = payload.guideEn;
      currentAchievement.guide_source = payload.guideSource;
      currentAchievement.guide_url = payload.guideUrl;
      renderGuide(currentAchievement);
      toast('Гайд сохранён');
    } catch (e) { toast(e.message || 'Ошибка сохранения гайда', true); }
  };

  window.addLifehackManual = async function addLifehackManual() {
    if (!currentAchievement) return;
    const text = (#new-hack-text.value || '').trim();
    if (!text) { toast('Введите текст лайфхака', true); return; }
    const payload = {
      appid: window.__GAME__.appid,
      apiName: currentAchievement.api_name,
      text,
      source: (#new-hack-source.value || '').trim() || 'Manual',
      url: (#new-hack-url.value || '').trim(),
      risky: #new-hack-risky.checked,
      outdated: #new-hack-outdated.checked,
    };
    try {
      await postJSON('/api/achievement/lifehack/add', payload);
      currentAchievement.lifehacks = currentAchievement.lifehacks || [];
      currentAchievement.lifehacks.push({
        text: payload.text, source: payload.source, url: payload.url,
        date: new Date().toISOString().slice(0,10), risky: payload.risky, outdated: payload.outdated
      });
      renderLifehacks(currentAchievement.lifehacks);
      #new-hack-text.value = '';
      #new-hack-source.value = '';
      #new-hack-url.value = '';
      #new-hack-risky.checked = false;
      #new-hack-outdated.checked = false;
      toast('Лайфхак добавлен');
    } catch (e) { toast(e.message || 'Ошибка добавления лайфхака', true); }
  };

  window.saveUnachievable = async function saveUnachievable() {
    if (!currentAchievement) return;
    const unachievable = #m-unachievable.checked;
    const reason = (#m-unachievable-reason.value || '').trim();
    try {
      await postJSON('/api/achievement/unachievable', {
        appid: window.__GAME__.appid,
        apiName: currentAchievement.api_name,
        unachievable,
        reason
      });
      currentAchievement.unachievable = unachievable;
      currentAchievement.unachievable_reason = reason;
      toast('Статус сохранён. Процент игры пересчитан.');
      setTimeout(() => location.reload(), 600);
    } catch (e) { toast(e.message || 'Ошибка сохранения статуса', true); }
  };

  // Close modal on Escape
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') window.closeAchievement && window.closeAchievement();
  });

})();
