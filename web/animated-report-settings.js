/* 动态战报：独立主题设置、样例预览和真实场次弹窗。
   依赖 app.js 的 $ / $$ / api / toast / navTo；主题草稿由底部统一保存。 */
'use strict';

let athData = null;
let athPreviewUrl = null;
let athPreviewDirty = false;

function athMeta() {
  return athData ? athData.meta : { colors: [], sections: [], cards: [], orientations: [] };
}

function athOriMeta() {
  const orientations = athMeta().orientations;
  const key = $('#athOrientation').value || 'portrait';
  return orientations.find((o) => o.key === key) || orientations[0] || {
    widths: [1080], card_cols: [3], default_width: 1080, default_card_cols: 3
  };
}

function rebuildAthSizeOptions(adoptDefault) {
  const meta = athOriMeta();
  const width = $('#athWidth');
  const cols = $('#athCardCols');
  const oldWidth = Number(width.value || (athData && athData.theme.width));
  const oldCols = Number(cols.value || (athData && athData.theme.card_cols));
  width.innerHTML = meta.widths.map((w) => `<option value="${w}">${w} px</option>`).join('');
  cols.innerHTML = meta.card_cols.map((n) => `<option value="${n}">每行 ${n} 个</option>`).join('');
  if (adoptDefault) {
    width.value = String(meta.default_width);
    cols.value = String(meta.default_card_cols);
    return;
  }
  if (!meta.widths.includes(oldWidth)) {
    width.insertAdjacentHTML('afterbegin',
      `<option value="${oldWidth}">${oldWidth} px（当前值）</option>`);
  }
  if (!meta.card_cols.includes(oldCols)) {
    cols.insertAdjacentHTML('afterbegin',
      `<option value="${oldCols}">每行 ${oldCols} 个（当前值）</option>`);
  }
  width.value = String(oldWidth);
  cols.value = String(oldCols);
}

function fillAth() {
  if (!athData) return;
  const { theme, meta } = athData;
  $('#athColors').innerHTML = meta.colors.map((c) => `
    <div class="th-color">
      <input type="color" data-ath-color="${c.key}" value="${(theme[c.key] || '#000000').toLowerCase()}">
      <input type="text" class="input th-hex" data-ath-hex="${c.key}"
             value="${theme[c.key] || ''}" maxlength="7" spellcheck="false">
      <span class="th-color-name">${c.label}</span>
    </div>`).join('');
  $('#athOrientation').innerHTML = meta.orientations.map((o) =>
    `<option value="${o.key}">${o.label}</option>`).join('');
  $('#athOrientation').value = theme.orientation || 'portrait';
  rebuildAthSizeOptions(false);
  const scale = Array.from($('#athFontScale').options)
    .find((o) => Number(o.value) === Number(theme.font_scale));
  $('#athFontScale').value = scale ? scale.value : '1.0';
  const athFonts = meta.fonts && meta.fonts.length ? meta.fonts : state.fontPresets;
  for (const [presetSel, pathInput, field] of [
    ['#athFontRegularPreset', '#athFontRegular', 'font_regular'],
    ['#athFontBoldPreset', '#athFontBold', 'font_bold'],
  ]) {
    $(presetSel).innerHTML = fontOptions(athFonts, { includeEmpty: true });
    setFontPicker($(presetSel), $(pathInput), theme[field] || '',
                   { emptyNoto: true });
  }
  $('#athBrand').value = theme.brand || '';
  $('#athFooter').value = theme.footer_note || '';
  $('#athDuration').value = theme.duration || 24;
  $('#athFps').value = String(theme.fps || 30);
  $('#athShowCover').checked = theme.show_cover !== false;
  $('#athShowTopTexts').checked = theme.show_top_texts !== false;
  $('#athShowTopSc').checked = theme.show_top_sc !== false;
  $('#athShowTopMedals').checked = theme.show_top_medals !== false;
  $('#athShowFooter').checked = theme.show_footer !== false;
  $('#athCards').innerHTML = meta.cards.map((c) => `
    <label class="th-switch">
      <input type="checkbox" data-ath-card="${c.key}"
             ${theme['card_' + c.key] !== false ? 'checked' : ''}>
      <span>${c.label}</span>
    </label>`).join('');
  renderAthSections();
  if (savedStyles.animated) $('#athResult').textContent = '';
}

function renderAthSections() {
  if (!athData) return;
  const labels = Object.fromEntries(athData.meta.sections.map((s) => [s.key, s.label]));
  $('#athSections').innerHTML = athData.theme.sections.map((key, i) => `
    <div class="th-sec-row">
      <label class="th-switch">
        <input type="checkbox" data-ath-sec="${key}"
               ${athData.theme['show_' + key] !== false ? 'checked' : ''}>
        <span>${labels[key] || key}</span>
      </label>
      <span class="th-order">
        <button class="btn btn-sm" type="button" data-ath-up="${key}" ${i === 0 ? 'disabled' : ''}>↑</button>
        <button class="btn btn-sm" type="button" data-ath-down="${key}"
                ${i === athData.theme.sections.length - 1 ? 'disabled' : ''}>↓</button>
      </span>
    </div>`).join('');
}

function syncAthSections() {
  $$('#athSections [data-ath-sec]').forEach((cb) => {
    athData.theme['show_' + cb.dataset.athSec] = cb.checked;
  });
}

function validAthHex(value) {
  return /^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(String(value).trim());
}

function normAthHex(value) {
  let hex = String(value).trim();
  if (/^#[0-9a-fA-F]{3}$/.test(hex)) {
    hex = '#' + hex[1] + hex[1] + hex[2] + hex[2] + hex[3] + hex[3];
  }
  return hex.toUpperCase();
}

function collectAth() {
  const theme = { ...athData.theme };
  syncAthSections();
  $$('#athColors [data-ath-color]').forEach((input) => {
    theme[input.dataset.athColor] = normAthHex(input.value);
  });
  theme.font_regular = fontPickerValue($('#athFontRegularPreset'), $('#athFontRegular'));
  theme.font_bold = fontPickerValue($('#athFontBoldPreset'), $('#athFontBold'));
  theme.font_scale = Number($('#athFontScale').value);
  theme.orientation = $('#athOrientation').value || 'portrait';
  theme.width = Number($('#athWidth').value);
  theme.card_cols = Number($('#athCardCols').value);
  theme.brand = $('#athBrand').value.trim();
  theme.footer_note = $('#athFooter').value.trim();
  theme.duration = Number($('#athDuration').value);
  theme.fps = Number($('#athFps').value);
  theme.show_cover = $('#athShowCover').checked;
  theme.show_top_texts = $('#athShowTopTexts').checked;
  theme.show_top_sc = $('#athShowTopSc').checked;
  theme.show_top_medals = $('#athShowTopMedals').checked;
  theme.show_footer = $('#athShowFooter').checked;
  $$('#athCards [data-ath-card]').forEach((cb) => {
    theme['card_' + cb.dataset.athCard] = cb.checked;
  });
  return theme;
}

async function loadAth() {
  if (athData) return;
  try {
    athData = await api('/api/animated-report-theme');
    if (athData.meta?.fonts?.length) state.fontPresets = athData.meta.fonts;
    fillAth();
    rememberSavedStyle('animated', athData.theme);
  } catch (err) {
    $('#athResult').textContent = `动态样式加载失败：${err.message}`;
  }
}

$('#athOrientation').addEventListener('change', () => {
  rebuildAthSizeOptions(true);
  markStyleDirty('animated');
});

$('#athColors').addEventListener('input', (e) => {
  if (!e.target.matches('[data-ath-color]')) return;
  const key = e.target.dataset.athColor;
  const hex = $(`#athColors [data-ath-hex="${key}"]`);
  hex.value = e.target.value.toUpperCase();
  hex.classList.remove('bad');
  athPreviewDirty = true;
});
$('#athColors').addEventListener('change', (e) => {
  if (!e.target.matches('[data-ath-hex]')) return;
  const input = e.target;
  if (validAthHex(input.value)) {
    input.value = normAthHex(input.value);
    $(`#athColors [data-ath-color="${input.dataset.athHex}"]`).value = input.value.toLowerCase();
    input.classList.remove('bad');
  } else input.classList.add('bad');
  athPreviewDirty = true;
});

$('#athSections').addEventListener('click', (e) => {
  const up = e.target.closest('[data-ath-up]');
  const down = e.target.closest('[data-ath-down]');
  if (!up && !down) return;
  syncAthSections();
  const key = (up || down).dataset.athUp || (down && down.dataset.athDown);
  const list = athData.theme.sections;
  const i = list.indexOf(key);
  const j = up ? i - 1 : i + 1;
  if (i < 0 || j < 0 || j >= list.length) return;
  [list[i], list[j]] = [list[j], list[i]];
  renderAthSections();
  markStyleDirty('animated');
  athPreviewDirty = true;
});

$$('[data-ath-preset]').forEach((button) => button.addEventListener('click', () => {
  if (!athData) return;
  const preset = athData.presets[button.dataset.athPreset];
  if (!preset) return;
  $$('#athColors [data-ath-color]').forEach((input) => {
    input.value = normAthHex(preset[input.dataset.athColor]).toLowerCase();
  });
  $$('#athColors [data-ath-hex]').forEach((input) => {
    input.value = normAthHex(preset[input.dataset.athHex]);
    input.classList.remove('bad');
  });
  athPreviewDirty = true;
  markStyleDirty('animated');
  toast('已套用动态战报配色，点击页面底部「保存配置」后生效', 'ok');
}));

$('#btnAthReset').addEventListener('click', () => {
  if (!athData?.defaults) return toast('默认样式尚未加载完成', 'err');
  if (!confirm('把动态战报表单恢复为默认样式？点击底部保存配置后才会写入，静态战报不会改变。')) return;
  athData.theme = cloneStyle(athData.defaults);
  fillAth();
  markStyleDirty('animated');
  $('#athResult').textContent = '已填入默认样式，点击页面底部「保存配置」后生效';
});

function revokeAthPreviewUrl() {
  if (athPreviewUrl) URL.revokeObjectURL(athPreviewUrl);
  athPreviewUrl = null;
}

function stopAthPreview() {
  const frame = $('#athPreviewFrame');
  try {
    if (frame.contentWindow) {
      frame.contentWindow.postMessage({ lddReport: 'pause' }, '*');
      frame.contentWindow.postMessage({ lddReport: 'cancelRecording' }, '*');
    }
  } catch (_) { /* 页面尚未加载时无需处理 */ }
}

async function genAthPreview() {
  if (!athData) return toast('动态样式尚未加载完成', 'err');
  if ($$('#athColors .th-hex.bad').length) {
    return toast('存在不合法的颜色值，应为 #RRGGBB 格式', 'err');
  }
  const buttons = [$('#btnAthPreview'), $('#btnAthPreviewAgain')];
  buttons.forEach((button) => { button.disabled = true; button.textContent = '生成中…'; });
  try {
    const response = await fetch('/api/animated-report-theme/preview', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(collectAth())
    });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(detail.detail || response.statusText);
    }
    const html = await response.text();
    $('#athPreviewBox').dataset.orientation = $('#athOrientation').value;
    revokeAthPreviewUrl();
    athPreviewUrl = URL.createObjectURL(new Blob([html], { type: 'text/html;charset=utf-8' }));
    $('#athPreviewFrame').src = athPreviewUrl;
    $('#athPreviewBox').hidden = false;
    athPreviewDirty = false;
    requestAnimationFrame(() => $('#athPreviewBox')
      .scrollIntoView({ behavior: 'smooth', block: 'start' }));
  } catch (err) { toast(err.message, 'err'); }
  finally {
    $('#btnAthPreview').textContent = '生成动态预览';
    $('#btnAthPreviewAgain').textContent = '重新生成';
    buttons.forEach((button) => { button.disabled = false; });
  }
}

$('#btnAthPreview').addEventListener('click', genAthPreview);
$('#btnAthPreviewAgain').addEventListener('click', genAthPreview);
$('#btnAthPreviewClose').addEventListener('click', () => {
  stopAthPreview();
  $('#athPreviewFrame').removeAttribute('src');
  $('#athPreviewBox').hidden = true;
  revokeAthPreviewUrl();
});
$('#btnAthOpenTab').addEventListener('click', () => {
  if (!athPreviewUrl) return;
  const a = document.createElement('a');
  a.href = athPreviewUrl;
  a.target = '_blank';
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();
});
$('#athPreviewFrame').addEventListener('load', () => {
  $('#athResult').textContent = athPreviewDirty ? '' : '预览已生成，可直接播放';
});

/* 真实场次动态战报 */
let arCur = null;
let arSummary = null;
let arHtml = '';
let arUrl = null;
let arTabUrl = '';
let arRequestSeq = 0;
let arFrameState = null;
let arMp4Job = null;
let arMp4Timer = null;
let arMp4Key = '';
let arMp4Failures = 0;

window.addEventListener('message', (event) => {
  if (!event.data || !event.data.lddReportState) return;
  if (event.source === $('#animatedReportFrame').contentWindow) {
    arFrameState = event.data;
    if (event.data.lddReportState === 'ready') {
      const ratio = Number(event.data.width) / Math.max(1, Number(event.data.height));
      $('#animatedReportMask').dataset.orientation = ratio > 1.2 ? 'landscape' : 'portrait';
    }
  }
});

function arPost(action) {
  const frame = $('#animatedReportFrame');
  try {
    if (frame.contentWindow) frame.contentWindow.postMessage({ lddReport: action }, '*');
  } catch (_) { /* 忽略未就绪 iframe */ }
}

function revokeArUrl() {
  if (arUrl) URL.revokeObjectURL(arUrl);
  arUrl = null;
}

function stopMp4Polling() {
  if (arMp4Timer) clearTimeout(arMp4Timer);
  arMp4Timer = null;
}

function setMp4Progress(text, state = '', canOpenDir = false) {
  const el = $('#animatedMp4Progress');
  el.hidden = !text;
  $('#animatedMp4Text').textContent = text || '';
  $('#animatedMp4OpenDir').hidden = !canOpenDir;
  el.dataset.state = state;
}

function closeAnimatedReport() {
  arRequestSeq += 1;
  stopMp4Polling();
  arPost('cancelRecording');
  arPost('pause');
  $('#animatedReportMask').hidden = true;
  $('#animatedReportMask').dataset.orientation = '';
  $('#animatedReportFrame').removeAttribute('src');
  revokeArUrl();
  arCur = null;
  arHtml = '';
  arSummary = null;
  arTabUrl = '';
  arMp4Job = null;
  arMp4Key = '';
  setMp4Progress('');
}

async function openAnimatedReport(kind, path) {
  const seq = ++arRequestSeq;
  stopMp4Polling();
  arMp4Job = null;
  arMp4Failures = 0;
  arMp4Key = `${kind}\n${path}`;
  setMp4Progress('');
  $('#animatedReportMp4').disabled = true;
  $('#animatedReportMp4').textContent = '生成 MP4';
  arCur = { kind, path };
  arSummary = null;
  arHtml = '';
  arTabUrl = '';
  revokeArUrl();
  const base = path.split(/[\\/]/).pop();
  const initialTitle = `动态战报 · ${base}`;
  $('#animatedReportTitle').textContent = initialTitle;
  $('#animatedReportTitle').title = initialTitle;
  $('#animatedReportLoading').hidden = false;
  $('#animatedReportLoading').textContent = '正在汇总完整场次数据并准备播放器…';
  $('#animatedReportFrame').removeAttribute('src');
  $('#animatedReportFrame').style.height = '';
  $('#animatedReportMask').dataset.orientation = '';
  $('#animatedReportOpenTab').disabled = true;
  $('#animatedReportMask').hidden = false;

  try {
    const response = await fetch('/api/report/animated?with_meta=1', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind, path })
    });
    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      throw new Error(detail.detail || response.statusText);
    }
    const result = await response.json();
    if (seq !== arRequestSeq) return;
    const summary = result.meta || {};
    const html = result.html || '';
    arSummary = summary;
    arHtml = html;
    arTabUrl = result.tab_url || '';
    arUrl = URL.createObjectURL(new Blob([html], { type: 'text/html;charset=utf-8' }));
    $('#animatedReportFrame').src = arUrl;
    $('#animatedReportLoading').hidden = true;
    $('#animatedReportOpenTab').disabled = false;
    $('#animatedReportMp4').disabled = false;
    restoreMp4Job(kind, path, seq);
    const who = summary.anchor || summary.vup || base;
    const fullTitle = `动态战报 · ${who} · ${summary.date || ''}`;
    $('#animatedReportTitle').textContent = fullTitle;
    $('#animatedReportTitle').title = fullTitle;
  } catch (err) {
    if (seq !== arRequestSeq) return;
    $('#animatedReportLoading').hidden = false;
    $('#animatedReportLoading').textContent = `生成失败：${err.message}`;
    $('#animatedReportMp4').disabled = true;
    toast(err.message, 'err');
  }
}

async function restoreMp4Job(kind, path, seq) {
  const key = `${kind}\n${path}`;
  try {
    const job = await api('/api/report/animated/mp4-job?kind=' +
      encodeURIComponent(kind) + '&path=' + encodeURIComponent(path));
    if (seq !== arRequestSeq || key !== arMp4Key) return;
    arMp4Job = job.status === 'none' ? null : job;
    arMp4Failures = 0;
    if (job.status === 'queued' || job.status === 'running') {
      pollMp4Job(job.id, key);
    } else if (job.status === 'done') {
      const name = String(job.result?.path || '').split(/[\\/]/).pop();
      setMp4Progress(name ? `最近一次 MP4 已生成：${name}` : '最近一次 MP4 已生成', 'done', true);
    } else if (job.status === 'error') {
      setMp4Progress(`最近一次 MP4 生成失败：${job.error || '未知错误'}`, 'error');
    }
  } catch (_) {
    // 查询失败不阻塞战报预览；点击生成时仍可重新提交。
  }
}

function updateMp4Button(running) {
  const button = $('#animatedReportMp4');
  button.disabled = running || !arCur || !arHtml;
  button.textContent = running ? 'MP4 生成中…' : '生成 MP4';
}

async function pollMp4Job(jobId, key) {
  stopMp4Polling();
  if (key !== arMp4Key || $('#animatedReportMask').hidden) return;
  try {
    const job = await api(`/api/report/animated/mp4/${encodeURIComponent(jobId)}`);
    if (key !== arMp4Key) return;
    arMp4Job = job;
    arMp4Failures = 0;
    if (job.status === 'queued' || job.status === 'running') {
      const total = Number(job.total) || 0;
      const done = Number(job.progress) || 0;
      const percent = total > 0 ? Math.min(100, Math.round(done * 100 / total)) : 0;
      setMp4Progress(total > 0
        ? `正在后台生成 MP4：${done}/${total} 帧（${percent}%）。关闭弹窗不会取消任务`
        : '正在汇总数据并启动浏览器渲染…。关闭弹窗不会取消任务', 'running');
      updateMp4Button(true);
      arMp4Timer = setTimeout(() => pollMp4Job(jobId, key), 1500);
      return;
    }
    if (job.status === 'done') {
      const result = job.result || {};
      const name = String(result.path || '').split(/[\\/]/).pop() || 'MP4 已生成';
      setMp4Progress(`MP4 已生成：${name}`, 'done', true);
      toast('动态战报 MP4 已生成', 'ok');
    } else {
      setMp4Progress(`MP4 生成失败：${job.error || '未知错误'}`, 'error');
      toast('MP4 生成失败，可查看弹窗中的原因', 'err', 5000);
    }
  } catch (err) {
    if (key !== arMp4Key) return;
    arMp4Failures += 1;
    if (arMp4Failures <= 4) {
      setMp4Progress(`查询出片进度暂时失败，正在自动重试（${arMp4Failures}/4）：${err.message}`,
        'running');
      updateMp4Button(true);
      arMp4Timer = setTimeout(() => pollMp4Job(jobId, key), 3000);
      return;
    }
    // 后端任务可能仍在跑，但不能让按钮永久禁用；重新提交会复用原任务。
    arMp4Job = null;
    setMp4Progress('暂时无法查询出片进度。可重新打开本弹窗恢复；再次点击生成会继续原任务', 'error');
  } finally {
    if (key === arMp4Key && (!arMp4Job || !['queued', 'running'].includes(arMp4Job.status))) {
      updateMp4Button(false);
    }
  }
}

async function startAnimatedMp4() {
  if (!arCur || arMp4Timer ||
      (arMp4Job && ['queued', 'running'].includes(arMp4Job.status))) return;
  const key = arMp4Key;
  updateMp4Button(true);
  setMp4Progress('正在创建后台出片任务…', 'running');
  try {
    const job = await api('/api/report/animated/mp4', {
      method: 'POST', body: arCur
    });
    if (key !== arMp4Key) return;
    arMp4Job = job;
    arMp4Failures = 0;
    pollMp4Job(job.job_id, key);
  } catch (err) {
    if (key !== arMp4Key) return;
    setMp4Progress(`MP4 生成失败：${err.message}`, 'error');
    updateMp4Button(false);
  }
}

$('#animatedReportMp4').addEventListener('click', startAnimatedMp4);
$('#animatedMp4OpenDir').addEventListener('click', async () => {
  try {
    const res = await api('/api/report/animated/open-folder', { method: 'POST' });
    toast(`已打开：${res.path}`, 'ok', 3600);
  } catch (err) {
    toast(err.message, 'err');
  }
});
$('#animatedReportClose').addEventListener('click', closeAnimatedReport);
$('#animatedReportMask').addEventListener('click', (e) => {
  if (e.target.id === 'animatedReportMask') closeAnimatedReport();
});
$('#animatedReportOpenTab').addEventListener('click', () => {
  if (!arTabUrl) return;
  const a = document.createElement('a');
  a.href = arTabUrl;
  a.target = '_blank';
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();
});
$('#animatedReportSettings').addEventListener('click', () => {
  closeAnimatedReport();
  navTo('settings');
  switchSettingsTab('animated');
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('#animatedReportMask').hidden) closeAnimatedReport();
});
$('#filesTable').addEventListener('click', (e) => {
  const button = e.target.closest('[data-animated-report]');
  if (!button) return;
  openAnimatedReport(state.filesKind, button.dataset.animatedReport);
});
window.addEventListener('beforeunload', () => {
  arPost('cancelRecording');
  stopAthPreview();
});

// app.js 恢复上次设置标签时本脚本尚未执行；若恢复到动态页，在这里补加载。
const athActivePanel = document.querySelector(
  '.settings-tabpanel[data-panel="animated"].active');
if (athActivePanel && !athData) loadAth();
