/* Steam Achievement Tracker — front-end helpers (dark desktop UI). */
(function () {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }
  function escapeAttr(value) { return escapeHtml(value); }

  let toastTimer = null;
  function toast(msg, isError) {
    const el = $('#toast');
    if (!el) return;
    el.textContent = msg || '';
    el.classList.toggle('error', !!isError);
    el.classList.remove('hidden');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), 3600);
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

  // ------------------------------------------------------------------
  // Sync (dashboard)
  // ------------------------------------------------------------------
  let syncPoll = null;
  let syncWasRunning = false;
  let syncReloaded = false;

  function stopSyncPolling() {
    if (syncPoll) {
      clearInterval(syncPoll);
      syncPoll = null;
    }
  }

  function startSyncPolling() {
    stopSyncPolling();
    syncPoll = setInterval(() => pollSyncStatus(), 1500);
  }

  function setSyncButtonsDisabled(disabled) {
    const btn = $('#btn-sync');
    const btnFull = $('#btn-sync-full');
    if (btn) btn.disabled = disabled;
    if (btnFull) btnFull.disabled = disabled;
  }

  window.startSync = async function startSync(full) {
    const panel = $('#sync-panel');
    setSyncButtonsDisabled(true);
    if (panel) panel.classList.remove('hidden');
    syncWasRunning = true;
    syncReloaded = false;
    try {
      const r = await postJSON('/api/sync', { full: !!full });
      if (r && r.started === false) {
        toast('Синхронизация уже выполняется...');
      } else {
        toast(full ? 'Запущено полное обновление...' : 'Запущено обновление...');
      }
      startSyncPolling();
      pollSyncStatus();
    } catch (e) {
      toast(e.message || 'Ошибка запуска синхронизации', true);
      setSyncButtonsDisabled(false);
      syncWasRunning = false;
    }
  };

  function renderSyncStatus(s) {
    const panel = $('#sync-panel');
    if (!panel) return;
    if (s.running || s.phase === 'error' || s.phase === 'done') panel.classList.remove('hidden');

    const phase = $('#sync-phase');
    const msg = $('#sync-msg');
    const pct = $('#sync-pct');
    const bar = $('#sync-bar');
    if (phase) phase.textContent = s.phase || '';
    if (msg) msg.textContent = s.error ? ('Ошибка: ' + s.error) : (s.message || '—');
    const p = typeof s.progress === 'number' ? s.progress : 0;
    if (pct) pct.textContent = p + '%';
    if (bar) bar.style.width = Math.max(0, Math.min(100, p)) + '%';
  }

  async function pollSyncStatus() {
    const panel = $('#sync-panel');
    if (!panel) return;
    try {
      const res = await fetch('/api/sync/status', { headers: { 'Accept': 'application/json' } });
      if (!res.ok) return;
      const s = await res.json();
      renderSyncStatus(s);

      if (s.running) {
        syncWasRunning = true;
        setSyncButtonsDisabled(true);
        if (!syncPoll) startSyncPolling();
        return;
      }

      setSyncButtonsDisabled(false);
      stopSyncPolling();

      if (s.phase === 'error') {
        syncWasRunning = false;
        toast('Ошибка синхронизации: ' + (s.error || 'unknown'), true);
        return;
      }

      if (s.phase === 'done' && syncWasRunning) {
        // Only reload when this page actually watched a sync finish; a fresh
        // page load with a stale "done" status must not reload in a loop.
        syncWasRunning = false;
        if (!syncReloaded) {
          syncReloaded = true;
          toast('Синхронизация завершена. Обновляю страницу...');
          setTimeout(() => window.location.reload(), 1000);
        }
        return;
      }

      // Idle or stale "done" status: hide the progress panel.
      if (s.phase === 'idle' || s.phase === 'done') {
        panel.classList.add('hidden');
      }
    } catch (_) {
      /* network hiccup — next poll will retry */
    }
  }
  window.pollSyncStatus = pollSyncStatus;

  // ------------------------------------------------------------------
  // Dashboard history chart (canvas, no external deps)
  // ------------------------------------------------------------------
  function renderHistoryChart() {
    const canvas = $('#historyChart');
    const data = window.__SNAPSHOTS__;
    if (!canvas || !Array.isArray(data) || data.length < 2) return;

    const ctx = canvas.getContext('2d');
    const dpr = window.devicePixelRatio || 1;
    const cssW = canvas.clientWidth || 1000;
    const cssH = 280;
    canvas.width = Math.floor(cssW * dpr);
    canvas.height = Math.floor(cssH * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const W = cssW;
    const H = cssH;
    const pad = { l: 52, r: 20, t: 16, b: 34 };
    const iw = W - pad.l - pad.r;
    const ih = H - pad.t - pad.b;

    // Prefer the overall (total unlocked / total achievable) percentage.
    const vals = data.map((d) => {
      const total = Number(d.total_achievable || 0);
      const unlocked = Number(d.total_unlocked || 0);
      if (total > 0) return (unlocked / total) * 100;
      return Number(d.avg_completion || 0);
    });

    const maxVal = Math.max.apply(null, vals.concat([1]));
    const maxY = Math.max(10, Math.ceil(maxVal / 5) * 5);
    const xFor = (i) => pad.l + (i * iw / (data.length - 1));
    const yFor = (v) => pad.t + ih - (Math.max(0, Math.min(maxY, v)) / maxY) * ih;

    ctx.clearRect(0, 0, W, H);
    ctx.strokeStyle = '#1d2a38';
    ctx.lineWidth = 1;
    ctx.fillStyle = '#8fa0b0';
    ctx.font = '12px Inter, sans-serif';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';

    const steps = 5;
    for (let i = 0; i <= steps; i++) {
      const v = maxY * (i / steps);
      const y = yFor(v);
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(W - pad.r, y);
      ctx.stroke();
      ctx.fillText((Math.round(v * 10) / 10) + '%', pad.l - 8, y);
    }

    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const labelEvery = Math.max(1, Math.floor(data.length / 8));
    for (let i = 0; i < data.length; i++) {
      if (i % labelEvery !== 0 && i !== data.length - 1) continue;
      ctx.fillStyle = '#8fa0b0';
      ctx.fillText(String(data[i].snapshot_date || '').slice(5), xFor(i), H - pad.b + 8);
    }

    // area
    ctx.beginPath();
    ctx.moveTo(xFor(0), yFor(vals[0]));
    for (let i = 1; i < vals.length; i++) ctx.lineTo(xFor(i), yFor(vals[i]));
    ctx.lineTo(xFor(vals.length - 1), yFor(0));
    ctx.lineTo(xFor(0), yFor(0));
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, pad.t, 0, pad.t + ih);
    grad.addColorStop(0, 'rgba(102,192,244,0.30)');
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

    for (let i = 0; i < vals.length; i++) {
      ctx.beginPath();
      ctx.arc(xFor(i), yFor(vals[i]), 3, 0, Math.PI * 2);
      ctx.fillStyle = '#8fd3ff';
      ctx.fill();
    }
  }

  let resizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(renderHistoryChart, 150);
  });

  // ------------------------------------------------------------------
  // Game page: achievement filters
  // ------------------------------------------------------------------
  window.applyAchFilter = function applyAchFilter() {
    const onlyRemaining = $('#filter-remaining') && $('#filter-remaining').checked;
    const showUnach = !$('#filter-unachievable') || $('#filter-unachievable').checked;
    const cards = $$('.ach-card');
    let shown = 0;
    cards.forEach((card) => {
      const achieved = card.dataset.achieved === '1';
      const unach = card.dataset.unachievable === '1';
      let visible = true;
      if (onlyRemaining && achieved) visible = false;
      if (!showUnach && unach) visible = false;
      card.style.display = visible ? '' : 'none';
      if (visible) shown += 1;
    });
    const label = $('#ach-count');
    if (label) label.textContent = shown + ' / ' + cards.length;
  };

  // ------------------------------------------------------------------
  // Game page actions
  // ------------------------------------------------------------------
  window.toggleNowPlaying = async function toggleNowPlaying(appid) {
    try {
      const r = await postJSON('/game/' + appid + '/toggle-now-playing', {});
      toast(r.now_playing ? 'Добавлено в «Прохожу сейчас»' : 'Убрано из «Прохожу сейчас»');
      setTimeout(() => window.location.reload(), 350);
    } catch (e) { toast(e.message, true); }
  };

  window.toggleManualComplete = async function toggleManualComplete(appid) {
    try {
      const r = await postJSON('/game/' + appid + '/toggle-completed', {});
      toast(r.manual_completed ? 'Отмечено как пройденная' : 'Отметка снята');
      setTimeout(() => window.location.reload(), 350);
    } catch (e) { toast(e.message, true); }
  };

  window.refreshGuides = async function refreshGuides(appid) {
    const btn = $('#btn-refresh-guides');
    if (btn) { btn.disabled = true; btn.textContent = 'Обновляю...'; }
    try {
      const r = await postJSON('/game/' + appid + '/refresh-guides', {});
      const days = window.__GUIDE_CACHE_DAYS__ || 7;
      toast('Гайды обновлены: ' + (r.updated || 0) + ' из ' + (r.total || 0) + ' (кэш ' + days + ' дн.)');
      setTimeout(() => window.location.reload(), 700);
    } catch (e) {
      toast(e.message || 'Ошибка обновления гайдов', true);
      if (btn) { btn.disabled = false; btn.textContent = 'Обновить гайды/лайфхаки'; }
    }
  };

  window.refreshDlc = async function refreshDlc(appid) {
    const btn = $('#btn-refresh-dlc');
    if (btn) { btn.disabled = true; btn.textContent = 'Загружаю...'; }
    try {
      const r = await postJSON('/game/' + appid + '/refresh-dlc', {});
      toast('Названия DLC обновлены: ' + (r.updated || 0));
      setTimeout(() => window.location.reload(), 500);
    } catch (e) {
      toast(e.message || 'Ошибка загрузки DLC', true);
      if (btn) { btn.disabled = false; btn.textContent = 'Подгрузить названия DLC'; }
    }
  };

  // ------------------------------------------------------------------
  // Achievement modal
  // ------------------------------------------------------------------
  let currentAchievement = null;
  let currentGuideTab = 'ru';
  let currentAIGuide = null;

  function getAchievement(apiName) {
    const list = window.__ACHIEVEMENTS__ || [];
    return list.find((a) => a.api_name === apiName) || null;
  }

  function resetAIGuideDraft() {
    currentAIGuide = null;
    const wrap = $('#m-ai-guide-wrap');
    const text = $('#m-ai-guide-text');
    const status = $('#m-ai-guide-status');
    const model = $('#m-ai-guide-model');
    if (wrap) wrap.classList.add('hidden');
    if (text) text.textContent = '';
    if (status) status.textContent = '';
    if (model) model.textContent = '';
  }

  window.openAchievement = function openAchievement(apiName) {
    const a = getAchievement(apiName);
    if (!a) return;
    currentAchievement = a;
    currentGuideTab = 'ru';
    resetAIGuideDraft();

    const icon = a.achieved ? (a.icon || a.icon_gray) : (a.icon_gray || a.icon);
    const iconEl = $('#m-icon');
    if (iconEl) {
      iconEl.src = icon || '';
      iconEl.style.display = icon ? '' : 'none';
    }

    const nameEl = $('#m-name');
    if (nameEl) nameEl.textContent = a.display_name || a.api_name;

    const statusParts = [a.achieved ? 'Получено' : 'Не получено'];
    if (a.achieved && a.unlock_date) statusParts.push('дата: ' + a.unlock_date);
    if (a.unachievable) statusParts.push('НЕДОСТИЖИМО' + (a.unachievable_reason ? ': ' + a.unachievable_reason : ''));
    const statusEl = $('#m-status');
    if (statusEl) statusEl.textContent = statusParts.join(' · ');

    renderDescription(a);
    renderDlcInfo(a);
    renderGuide(a);
    renderLifehacks(a.lifehacks || []);
    renderChecklist(a.checklist || []);
    renderScreenshots(a);

    // Guides are searched on demand: when the card is opened and no guide is
    // cached yet. Reopening uses the cached result (or the stored reason).
    if (!hasGuide(a) && !a._guideLoading && !a._guideFetched) {
      fetchGuide(a, false);
    }

    const shareEl = $('#m-share-link');
    if (shareEl) shareEl.textContent = '';

    const unachEl = $('#m-unachievable');
    if (unachEl) unachEl.checked = !!a.unachievable;
    const reasonEl = $('#m-unachievable-reason');
    if (reasonEl) reasonEl.value = a.unachievable_reason || '';

    const modal = $('#ach-modal');
    if (modal) modal.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
  };

  window.closeAchievement = function closeAchievement() {
    const modal = $('#ach-modal');
    if (modal) modal.classList.add('hidden');
    document.body.style.overflow = '';
    currentAchievement = null;
  };

  function renderDescription(a) {
    const descEl = $('#m-desc');
    const spoilerBtn = $('#m-spoiler-btn');
    if (!descEl) return;
    const full = a.description || (a.hidden ? 'Описание скрыто разработчиком (hidden achievement).' : 'Нет описания.');
    descEl.dataset.full = full;
    const hide = !!a.hidden && !a.achieved;
    if (hide) {
      descEl.textContent = 'Скрытое достижение. Описание скрыто, чтобы избежать спойлеров.';
      descEl.dataset.revealed = '0';
      if (spoilerBtn) {
        spoilerBtn.classList.remove('hidden');
        spoilerBtn.textContent = 'Показать спойлер';
      }
    } else {
      descEl.textContent = full;
      descEl.dataset.revealed = '1';
      if (spoilerBtn) spoilerBtn.classList.add('hidden');
    }
  }

  window.toggleSpoiler = function toggleSpoiler() {
    const descEl = $('#m-desc');
    const btn = $('#m-spoiler-btn');
    if (!descEl) return;
    if (descEl.dataset.revealed === '1') {
      descEl.textContent = 'Скрытое достижение. Описание скрыто, чтобы избежать спойлеров.';
      descEl.dataset.revealed = '0';
      if (btn) btn.textContent = 'Показать спойлер';
    } else {
      descEl.textContent = descEl.dataset.full || 'Нет описания.';
      descEl.dataset.revealed = '1';
      if (btn) btn.textContent = 'Скрыть спойлер';
    }
  };

  function renderDlcInfo(a) {
    const el = $('#m-dlc');
    if (!el) return;
    const list = Array.isArray(a.dlc_names) ? a.dlc_names : [];
    if (!list.length) {
      el.innerHTML = '';
      return;
    }
    const parts = list.map((d) => {
      const check = d.requires_check ? ' <span class="badge badge-amber">требует проверки</span>' : '';
      return '<a href="https://store.steampowered.com/app/' + encodeURIComponent(d.appid) +
        '" target="_blank" rel="noopener">' + escapeHtml(d.name) + '</a>' + check;
    });
    el.innerHTML = 'Связанный DLC: ' + parts.join(', ');
  }

  function hasGuide(a) {
    return !!((a.guide_ru || '').trim() || (a.guide_en || '').trim() || (a.guide_url || '').trim());
  }

  function guideReasonText(a) {
    if (a._guideLoading) {
      return { ru: 'Ищем гайды…', en: 'Searching for guides…' };
    }
    const reason = (a.guide_reason || '').trim();
    if (a.guide_status === 'error') {
      return {
        ru: reason ? ('Ошибка поиска: ' + reason) : 'Ошибка поиска гайда.',
        en: reason ? ('Search error: ' + reason) : 'Guide search failed.',
      };
    }
    return {
      ru: reason ? ('Гайд не найден: ' + reason) : 'Гайд не найден. Можно добавить вручную ниже.',
      en: reason ? ('No guide found: ' + reason) : 'No guide found. You can add one manually below.',
    };
  }

  function renderGuide(a) {
    const ru = (a.guide_ru || '').trim();
    const en = (a.guide_en || '').trim();
    const ruEl = $('#m-guide-ru');
    const enEl = $('#m-guide-en');
    const empty = guideReasonText(a);
    if (ruEl) {
      ruEl.classList.toggle('guide-loading', !!a._guideLoading);
      ruEl.textContent = ru || (a._guideLoading
        ? empty.ru
        : (en ? 'Русская версия не найдена. Переключитесь на EN или добавьте перевод вручную ниже.' : empty.ru));
    }
    if (enEl) {
      enEl.classList.toggle('guide-loading', !!a._guideLoading);
      enEl.textContent = en || (a._guideLoading
        ? empty.en
        : (ru ? 'English version not found. Switch to RU or add it manually below.' : empty.en));
    }

    const srcEl = $('#m-guide-source');
    if (srcEl) {
      if (a._guideLoading) {
        srcEl.textContent = 'Ищем гайды…';
      } else if (a.guide_url) {
        srcEl.innerHTML = 'Источник: ' + escapeHtml(a.guide_source || 'link') +
          ' — <a href="' + escapeAttr(a.guide_url) + '" target="_blank" rel="noopener">' +
          escapeHtml(a.guide_url) + '</a>';
      } else if (a.guide_source) {
        srcEl.textContent = 'Источник: ' + a.guide_source;
      } else if (a.guide_status === 'manual') {
        srcEl.textContent = 'Гайд заполнен вручную.';
      } else {
        const reason = (a.guide_reason || '').trim();
        const label = a.guide_status === 'error'
          ? (reason ? 'Ошибка поиска: ' + escapeHtml(reason) : 'Ошибка поиска гайда.')
          : (reason ? 'Гайд не найден: ' + escapeHtml(reason) : 'Источник: не найден.');
        srcEl.innerHTML = label;
      }
    }

    const refetchBtn = $('#btn-refetch-guide');
    if (refetchBtn) {
      // A hand-written guide is never overwritten by an automatic re-search.
      refetchBtn.classList.toggle('hidden', a.guide_status === 'manual');
      refetchBtn.disabled = !!a._guideLoading;
      refetchBtn.textContent = a._guideLoading ? 'Ищем…' : '↻ Переискать гайд';
    }
    const translateBtn = $('#btn-translate-guide');
    if (translateBtn) translateBtn.disabled = !!a._guideLoading;

    $('#edit-guide-ru') && ($('#edit-guide-ru').value = a.guide_ru || '');
    $('#edit-guide-en') && ($('#edit-guide-en').value = a.guide_en || '');
    $('#edit-guide-source') && ($('#edit-guide-source').value = a.guide_source || '');
    $('#edit-guide-url') && ($('#edit-guide-url').value = a.guide_url || '');

    switchGuideTab(ru ? 'ru' : (en ? 'en' : 'ru'));
  }

  async function fetchGuide(a, force) {
    if (!a || a._guideLoading) return;
    a._guideLoading = true;
    a._guideFetched = true;
    if (currentAchievement === a) renderGuide(a);
    const appid = (window.__GAME__ || {}).appid;
    if (!appid) {
      a._guideLoading = false;
      return;
    }
    try {
      const r = await postJSON('/game/' + appid + '/guide', {
        apiName: a.api_name,
        force: !!force,
      });
      a._guideLoading = false;
      a.guide_ru = r.guide_ru || a.guide_ru || '';
      a.guide_en = r.guide_en || a.guide_en || '';
      a.guide_source = r.guide_source || a.guide_source || '';
      a.guide_url = r.guide_url || a.guide_url || '';
      a.guide_status = r.status || '';
      a.guide_reason = r.reason || '';
      if (Array.isArray(r.lifehacks)) a.lifehacks = r.lifehacks;
      if (Array.isArray(r.screenshots) && r.screenshots.length) a.guide_screenshots = r.screenshots;
      if (currentAchievement === a) {
        renderGuide(a);
        renderLifehacks(a.lifehacks || []);
        renderScreenshots(a);
      }
    } catch (e) {
      a._guideLoading = false;
      a.guide_status = 'error';
      a.guide_reason = e.message || 'сетевая ошибка';
      if (currentAchievement === a) renderGuide(a);
    }
  }

  window.retryGuide = function retryGuide() {
    if (currentAchievement) fetchGuide(currentAchievement, true);
  };

  window.switchGuideTab = function switchGuideTab(tab) {
    currentGuideTab = tab === 'en' ? 'en' : 'ru';
    const tabRu = $('#tab-ru');
    const tabEn = $('#tab-en');
    const guideRu = $('#m-guide-ru');
    const guideEn = $('#m-guide-en');
    if (tabRu) tabRu.classList.toggle('active', currentGuideTab === 'ru');
    if (tabEn) tabEn.classList.toggle('active', currentGuideTab === 'en');
    if (guideRu) guideRu.classList.toggle('hidden', currentGuideTab !== 'ru');
    if (guideEn) guideEn.classList.toggle('hidden', currentGuideTab !== 'en');
  };

  function renderLifehacks(list) {
    const el = $('#m-lifehacks');
    if (!el) return;
    if (!Array.isArray(list) || list.length === 0) {
      el.innerHTML = '<div class="muted">Не найдено. Можно добавить вручную ниже.</div>';
      return;
    }
    el.innerHTML = list.map((h) => {
      const risky = h.risky
        ? '<span class="hack-warn">⚠ Может отключить получение достижения (читы/консоль/моды)</span>'
        : '';
      const outdated = h.outdated
        ? '<span class="hack-outdated">Возможно неактуально (после патча)</span>'
        : '';
      const source = h.url
        ? '<a href="' + escapeAttr(h.url) + '" target="_blank" rel="noopener">' + escapeHtml(h.source || 'источник') + '</a>'
        : escapeHtml(h.source || 'источник');
      return '<div class="hack-item">' +
        '<div class="hack-text">' + escapeHtml(h.text || '') + '</div>' +
        '<div class="hack-meta"><span>Источник: ' + source + '</span>' +
        '<span>Дата: ' + escapeHtml(h.date || '—') + '</span>' + risky + outdated + '</div>' +
        '</div>';
    }).join('');
  }

  // ------------------------------------------------------------------
  // Checklists
  // ------------------------------------------------------------------
  function renderChecklist(list) {
    const el = $('#m-checklist');
    if (!el) return;
    const items = Array.isArray(list) ? list : [];
    if (items.length === 0) {
      el.innerHTML = '<div class="muted">Чек-лист пуст. Добавьте пункты (предмет, локация, координаты, заметка по карте).</div>';
      return;
    }
    el.innerHTML = items.map((item, idx) => {
      const done = !!item.done;
      const metaParts = [];
      if (item.location) metaParts.push('<span>📍 ' + escapeHtml(item.location) + '</span>');
      if (item.coords) metaParts.push('<span>· координаты: ' + escapeHtml(item.coords) + '</span>');
      if (item.mapNote) metaParts.push('<span>· ' + escapeHtml(item.mapNote) + '</span>');
      return '<div class="checklist-item ' + (done ? 'done' : '') + '" data-item-id="' + escapeAttr(item.id || '') + '">' +
        '<div class="checklist-check" onclick="toggleChecklistItem(this.closest(\'.checklist-item\').dataset.itemId, ' + (!done) + ')">' +
        (done ? '✓' : (idx + 1)) + '</div>' +
        '<div class="checklist-main">' +
          '<div class="checklist-text">' + escapeHtml(item.text || '') + '</div>' +
          (metaParts.length ? '<div class="checklist-meta muted small">' + metaParts.join('') + '</div>' : '') +
          '<div class="checklist-editor">' +
            '<input class="input" data-k="text" value="' + escapeAttr(item.text || '') + '" placeholder="Текст пункта">' +
            '<input class="input" data-k="location" value="' + escapeAttr(item.location || '') + '" placeholder="Локация">' +
            '<input class="input" data-k="coords" value="' + escapeAttr(item.coords || '') + '" placeholder="Координаты">' +
            '<input class="input" data-k="mapNote" value="' + escapeAttr(item.mapNote || '') + '" placeholder="Отметка на карте / заметка">' +
            '<button class="btn btn-ghost btn-small" onclick="removeChecklistItem(this.closest(\'.checklist-item\').dataset.itemId)">Удалить</button>' +
          '</div>' +
        '</div>' +
      '</div>';
    }).join('');
  }

  function collectChecklistFromDOM() {
    const items = [];
    $$('#m-checklist .checklist-item').forEach((row, i) => {
      const id = row.dataset.itemId || ('item_' + (i + 1));
      const get = (k) => {
        const el = row.querySelector('[data-k="' + k + '"]');
        return el ? el.value : '';
      };
      items.push({
        id,
        text: get('text').trim(),
        location: get('location').trim(),
        coords: get('coords').trim(),
        mapNote: get('mapNote').trim(),
        done: row.classList.contains('done'),
      });
    });
    return items.filter((it) => it.text);
  }

  window.addChecklistItem = function addChecklistItem() {
    if (!currentAchievement) return;
    const list = collectChecklistFromDOM();
    list.push({
      id: 'item_' + Date.now() + '_' + Math.random().toString(36).slice(2, 7),
      text: '', location: '', coords: '', mapNote: '', done: false,
    });
    currentAchievement.checklist = list;
    renderChecklist(list);
  };

  window.removeChecklistItem = function removeChecklistItem(itemId) {
    if (!currentAchievement) return;
    const list = collectChecklistFromDOM().filter((it) => it.id !== itemId);
    currentAchievement.checklist = list;
    renderChecklist(list);
  };

  window.toggleChecklistItem = async function toggleChecklistItem(itemId, done) {
    if (!currentAchievement) return;
    const list = collectChecklistFromDOM();
    const item = list.find((it) => it.id === itemId);
    if (item) item.done = !!done;
    currentAchievement.checklist = list;
    renderChecklist(list);
    // Persist the whole list so any in-progress text edits are not lost.
    try {
      await saveChecklistSilent();
    } catch (e) {
      toast(e.message || 'Ошибка сохранения чек-листа', true);
    }
  };

  async function saveChecklistSilent() {
    if (!currentAchievement) return;
    const list = collectChecklistFromDOM();
    currentAchievement.checklist = list;
    await postJSON('/api/achievement/checklist', {
      appid: window.__GAME__.appid,
      apiName: currentAchievement.api_name,
      checklist: list,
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
      await saveChecklistSilent();
      const r = await postJSON('/api/achievement/share', {
        appid: window.__GAME__.appid,
        apiName: currentAchievement.api_name,
      });
      const absolute = (window.__BASE_URL__ || window.location.origin) + r.url;
      const linkEl = $('#m-share-link');
      if (linkEl) {
        linkEl.innerHTML = 'Публичная ссылка (read-only): <a href="' + escapeAttr(r.url) +
          '" target="_blank" rel="noopener">' + escapeHtml(absolute) + '</a>';
      }
      try {
        await navigator.clipboard.writeText(absolute);
        toast('Ссылка скопирована в буфер обмена');
      } catch (_) {
        toast('Ссылка создана (скопируйте её из блока ниже)');
      }
    } catch (e) { toast(e.message || 'Ошибка создания ссылки', true); }
  };

  // ------------------------------------------------------------------
  // Screenshots
  // ------------------------------------------------------------------
  function renderScreenshots(a) {
    const el = $('#m-screenshots');
    if (!el) return;
    const manual = Array.isArray(a.screenshots) ? a.screenshots : [];
    const guide = Array.isArray(a.guide_screenshots) ? a.guide_screenshots : [];
    const all = [];
    manual.forEach((s) => { if (s && s.file_path) all.push({ src: s.file_path, label: 'загружено вами' }); });
    guide.forEach((src) => { if (src) all.push({ src, label: 'из гайда' }); });
    if (!all.length) {
      el.innerHTML = '<div class="muted">Скриншотов пока нет.</div>';
      return;
    }
    el.innerHTML = all.map((s) => (
      '<a class="screenshot" href="' + escapeAttr(s.src) + '" target="_blank" rel="noopener" title="' + escapeAttr(s.label) + '">' +
        '<img src="' + escapeAttr(s.src) + '" alt="screenshot" loading="lazy">' +
      '</a>'
    )).join('');
  }

  window.uploadScreenshot = async function uploadScreenshot() {
    if (!currentAchievement) return;
    const input = $('#screenshot-file');
    const file = input && input.files && input.files[0];
    if (!file) { toast('Выберите файл изображения', true); return; }
    if (file.size > 5 * 1024 * 1024) { toast('Файл слишком большой (макс. 5 МБ)', true); return; }
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const dataUrl = String(reader.result || '');
        const r = await postJSON('/game/' + window.__GAME__.appid + '/screenshot', {
          apiName: currentAchievement.api_name,
          dataUrl,
        });
        currentAchievement.screenshots = currentAchievement.screenshots || [];
        currentAchievement.screenshots.unshift({ file_path: r.screenshot.file_path });
        renderScreenshots(currentAchievement);
        if (input) input.value = '';
        toast('Скриншот загружен');
      } catch (e) { toast(e.message || 'Ошибка загрузки', true); }
    };
    reader.readAsDataURL(file);
  };

  // ------------------------------------------------------------------
  // Guides / lifehacks / status editing
  // ------------------------------------------------------------------
  window.saveGuideManual = async function saveGuideManual() {
    if (!currentAchievement) return;
    try {
      const payload = {
        appid: window.__GAME__.appid,
        apiName: currentAchievement.api_name,
        guideRu: ($('#edit-guide-ru') || {}).value || '',
        guideEn: ($('#edit-guide-en') || {}).value || '',
        guideSource: ($('#edit-guide-source') || {}).value || '',
        guideUrl: ($('#edit-guide-url') || {}).value || '',
      };
      await postJSON('/api/achievement/meta', payload);
      currentAchievement.guide_ru = payload.guideRu;
      currentAchievement.guide_en = payload.guideEn;
      currentAchievement.guide_source = payload.guideSource;
      currentAchievement.guide_url = payload.guideUrl;
      currentAchievement.guide_status = 'manual';
      currentAchievement.guide_reason = 'Гайд заполнен вручную.';
      renderGuide(currentAchievement);
      toast('Гайд сохранён');
    } catch (e) { toast(e.message || 'Ошибка сохранения гайда', true); }
  };

  function pickGuideTextForAI(a) {
    if (!a) return '';
    // Prefer the tab the user is reading / the richer text.
    const ru = (a.guide_ru || '').trim();
    const en = (a.guide_en || '').trim();
    if (currentGuideTab === 'en') return en || ru;
    return ru || en;
  }

  window.improveGuideWithAI = async function improveGuideWithAI() {
    if (!currentAchievement) return;
    const a = currentAchievement;
    const btn = $('#btn-ai-guide');
    const wrap = $('#m-ai-guide-wrap');
    const textEl = $('#m-ai-guide-text');
    const statusEl = $('#m-ai-guide-status');
    const modelEl = $('#m-ai-guide-model');

    // The model collects several guide sources itself; the currently displayed
    // text is only a fallback if no sources can be found.
    const sourceText = pickGuideTextForAI(a);

    if (btn) { btn.disabled = true; btn.textContent = '⏳ Собираю...'; }
    if (wrap) wrap.classList.remove('hidden');
    if (statusEl) statusEl.textContent = 'Ищу несколько гайдов и собираю из них один... (на CPU может занять 10–60 сек)';
    if (textEl) textEl.textContent = '';
    if (modelEl) modelEl.textContent = '';

    try {
      const r = await postJSON('/api/achievement/guide/ai', {
        appid: window.__GAME__.appid,
        apiName: a.api_name,
        language: currentGuideTab === 'en' ? 'en' : 'ru',
        multi: true,
        text: sourceText,
      });
      currentAIGuide = r;
      if (textEl) textEl.textContent = r.guide || '(пустой ответ)';
      if (modelEl) modelEl.textContent = r.model ? ('· ' + r.model) : '';
      if (statusEl) {
        const parts = [];
        if (r.short) parts.push('Готово: ' + r.short);
        else parts.push('Готово. Проверьте факты и примените вручную.');
        if (Array.isArray(r.sources) && r.sources.length) {
          parts.push('Источников: ' + r.sources.length + '.');
        }
        if (r.missing) parts.push('Не хватает: ' + r.missing);
        if (r.language_note) parts.push(r.language_note);
        statusEl.textContent = parts.join(' ');
      }
      toast('AI-черновик готов');
    } catch (e) {
      if (statusEl) statusEl.textContent = 'Ошибка: ' + (e.message || 'не удалось собрать гайд');
      toast(e.message || 'Ошибка AI-сборки', true);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '✨ Собрать гайд (ИИ)'; }
      const translateBtn = $('#btn-translate-guide');
      if (translateBtn) translateBtn.disabled = false;
    }
  };

  window.translateGuideToRussian = async function translateGuideToRussian() {
    if (!currentAchievement) return;
    const a = currentAchievement;
    // Prefer an English source; an English AI draft can be translated too.
    let source = (a.guide_en || '').trim();
    if (currentAIGuide && currentAIGuide.language === 'en' && currentAIGuide.guide) {
      source = currentAIGuide.guide;
    }
    if (!source) source = (a.guide_ru || '').trim();
    if (!source) { toast('Нет текста гайда для перевода', true); return; }
    const cyr = (source.match(/[А-Яа-яЁё]/g) || []).length;
    const lat = (source.match(/[A-Za-z]/g) || []).length;
    if (!lat || cyr > lat) {
      toast('Похоже, гайд уже на русском — перевод не нужен', true);
      return;
    }

    const btn = $('#btn-translate-guide');
    const aiBtn = $('#btn-ai-guide');
    const refetchBtn = $('#btn-refetch-guide');
    const wrap = $('#m-ai-guide-wrap');
    const textEl = $('#m-ai-guide-text');
    const statusEl = $('#m-ai-guide-status');
    const modelEl = $('#m-ai-guide-model');
    if (btn) { btn.disabled = true; btn.textContent = '⏳ Перевожу...'; }
    if (aiBtn) aiBtn.disabled = true;
    if (refetchBtn) refetchBtn.disabled = true;
    if (wrap) wrap.classList.remove('hidden');
    if (statusEl) statusEl.textContent = 'Перевожу гайд на русский... (на CPU может занять 10–60 сек)';
    if (textEl) textEl.textContent = '';
    if (modelEl) modelEl.textContent = '';

    try {
      const r = await postJSON('/api/achievement/guide/translate', {
        appid: window.__GAME__.appid,
        apiName: a.api_name,
        text: source,
      });
      currentAIGuide = r;
      if (textEl) textEl.textContent = r.guide || '(пустой ответ)';
      if (modelEl) modelEl.textContent = r.model ? ('· ' + r.model) : '';
      if (statusEl) {
        statusEl.textContent = r.short
          ? ('Перевод готов: ' + r.short)
          : 'Перевод готов. Проверьте факты и примените вручную.';
      }
      toast('Перевод готов');
    } catch (e) {
      if (statusEl) statusEl.textContent = 'Ошибка: ' + (e.message || 'не удалось перевести гайд');
      toast(e.message || 'Ошибка перевода', true);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '🇷🇺 Перевести на русский'; }
      if (aiBtn) aiBtn.disabled = false;
      if (refetchBtn && a.guide_status !== 'manual') refetchBtn.disabled = false;
    }
  };

  window.applyAIGuide = function applyAIGuide(lang) {
    if (!currentAchievement || !currentAIGuide || !currentAIGuide.guide) {
      toast('Сначала нажмите «Собрать гайд (ИИ)»', true);
      return;
    }
    const target = lang === 'en' ? 'en' : 'ru';
    if (target === 'en') {
      currentAchievement.guide_en = currentAIGuide.guide;
      const el = $('#edit-guide-en'); if (el) el.value = currentAIGuide.guide;
    } else {
      currentAchievement.guide_ru = currentAIGuide.guide;
      const el = $('#edit-guide-ru'); if (el) el.value = currentAIGuide.guide;
    }
    // Mark source so it's clear this was AI-assisted but still reviewable.
    const src = $('#edit-guide-source');
    if (src && !src.value.trim()) src.value = 'AI draft (local) from: ' + (currentAchievement.guide_source || 'web guide');
    renderGuide(currentAchievement);
    switchGuideTab(target);
    toast('Черновик вставлен в ' + target.toUpperCase() + '. Нажмите «Сохранить гайд», если всё ок.');
  };

  window.applyAIGuideAndSave = async function applyAIGuideAndSave() {
    if (!currentAIGuide || !currentAIGuide.guide) {
      toast('Сначала нажмите «Собрать гайд (ИИ)»', true);
      return;
    }
    const draftLang = currentAIGuide.language;
    const lang = draftLang === 'en' || draftLang === 'ru'
      ? draftLang
      : (currentGuideTab === 'en' ? 'en' : 'ru');
    window.applyAIGuide(lang);
    await window.saveGuideManual();
  };

  window.addLifehackManual = async function addLifehackManual() {
    if (!currentAchievement) return;
    const text = (($('#new-hack-text') || {}).value || '').trim();
    if (!text) { toast('Введите текст лайфхака', true); return; }
    const payload = {
      appid: window.__GAME__.appid,
      apiName: currentAchievement.api_name,
      text,
      source: (($('#new-hack-source') || {}).value || '').trim() || 'Manual',
      url: (($('#new-hack-url') || {}).value || '').trim(),
      risky: !!($('#new-hack-risky') && $('#new-hack-risky').checked),
      outdated: !!($('#new-hack-outdated') && $('#new-hack-outdated').checked),
    };
    try {
      await postJSON('/api/achievement/lifehack/add', payload);
      currentAchievement.lifehacks = currentAchievement.lifehacks || [];
      currentAchievement.lifehacks.push({
        text: payload.text,
        source: payload.source,
        url: payload.url,
        date: new Date().toISOString().slice(0, 10),
        risky: payload.risky,
        outdated: payload.outdated,
      });
      renderLifehacks(currentAchievement.lifehacks);
      if ($('#new-hack-text')) $('#new-hack-text').value = '';
      if ($('#new-hack-source')) $('#new-hack-source').value = '';
      if ($('#new-hack-url')) $('#new-hack-url').value = '';
      if ($('#new-hack-risky')) $('#new-hack-risky').checked = false;
      if ($('#new-hack-outdated')) $('#new-hack-outdated').checked = false;
      toast('Лайфхак добавлен');
    } catch (e) { toast(e.message || 'Ошибка добавления лайфхака', true); }
  };

  window.saveUnachievable = async function saveUnachievable() {
    if (!currentAchievement) return;
    const unachievable = !!($('#m-unachievable') && $('#m-unachievable').checked);
    const reason = (($('#m-unachievable-reason') || {}).value || '').trim();
    try {
      await postJSON('/api/achievement/unachievable', {
        appid: window.__GAME__.appid,
        apiName: currentAchievement.api_name,
        unachievable,
        reason,
      });
      currentAchievement.unachievable = unachievable;
      currentAchievement.unachievable_reason = reason;
      toast('Статус сохранён. Процент игры пересчитан.');
      setTimeout(() => window.location.reload(), 600);
    } catch (e) { toast(e.message || 'Ошибка сохранения статуса', true); }
  };

  // ------------------------------------------------------------------
  // Global listeners
  // ------------------------------------------------------------------
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') window.closeAchievement && window.closeAchievement();
  });

  document.addEventListener('DOMContentLoaded', () => {
    if ($('#sync-panel')) {
      // Show a running sync if the page was opened/refreshed mid-sync.
      pollSyncStatus();
    }
    renderHistoryChart();
    applyAchFilter();

    const modal = $('#ach-modal');
    if (modal) {
      modal.addEventListener('click', (event) => {
        if (event.target === modal) window.closeAchievement();
      });
    }
  });
})();
