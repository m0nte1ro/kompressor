import {$, $$, api, escapeHTML as esc, label, size, notify} from './common.js';

const preferred = language => {
  const code = String(language || '').trim().toLowerCase().replaceAll('_', '-');
  return ['eng', 'en', 'por', 'pt'].includes(code.split('-')[0]);
};
const languageName = language => {
  if (!language || language === 'und') return 'Unknown';
  try {
    const code = String(language).replaceAll('_', '-');
    return new Intl.DisplayNames(['en'], {type: 'language'}).of(code) || code;
  } catch { return language; }
};
const codecName = codec => ({subrip: 'SRT', hdmv_pgs_subtitle: 'PGS', dvd_subtitle: 'VobSub',
  ass: 'ASS', ssa: 'SSA', webvtt: 'WebVTT'})[codec] || codec;
const trackLabel = track => `#${track.index} · ${languageName(track.language)} (${track.language || 'und'}) · ${codecName(track.codec)}${track.title ? ' · ' + track.title : ''}`;
const trackFlags = track => {
  const flags = [];
  if (track.dispositions?.default) flags.push('Default');
  if (track.dispositions?.forced) flags.push('Forced');
  if (track.dispositions?.hearing_impaired || /\bSDH\b|\bHI\b/i.test(track.title || '')) flags.push('SDH');
  if (track.dispositions?.comment) flags.push('Commentary');
  return flags;
};

export function setupSubtitles(library, refreshQueue) {
  const dialog = $('#subtitles-dialog');
  if (!library || !dialog) return;
  const form = $('#subtitles-form');
  const body = $('#subtitles-rows');
  const header = $('#subtitles-select-all');
  const submit = $('#subtitles-submit');
  const search = $('#subtitles-search');
  const defaultSelect = $('#subtitles-default');
  const status = $('#subtitles-status');
  const error = $('#subtitles-error');
  let preview = null, mediaId = null, kept = new Set(), requestId = 0, submitting = false;
  let defaultIndex = null, defaultCleared = false;
  const tracks = () => preview?.tracks || [];
  const defaultChanged = () => defaultIndex !== null && tracks().some(t =>
    kept.has(t.index) && Boolean(t.dispositions?.default) !== (t.index === defaultIndex));
  const removed = () => tracks().filter(track => !kept.has(track.index));
  const controls = () => $$('[data-subtitles-select]', dialog);

  function render() {
    const allTracks = tracks();
    const removedTracks = removed();
    if (defaultIndex !== null && !kept.has(defaultIndex)) {
      defaultIndex = null; defaultCleared = true;
    }
    defaultSelect.replaceChildren(new Option('Preserve existing defaults', ''));
    for (const track of allTracks.filter(t => kept.has(t.index))) {
      defaultSelect.add(new Option(trackLabel(track), String(track.index)));
    }
    defaultSelect.value = defaultIndex === null ? '' : String(defaultIndex);
    defaultSelect.disabled = submitting || !preview?.eligible || !kept.size;
    const query = search.value.toLowerCase().trim();
    const visible = allTracks.filter(track =>
      [track.index, track.language, languageName(track.language), codecName(track.codec), track.title, ...trackFlags(track)]
        .join(' ').toLowerCase().includes(query));
    body.innerHTML = visible.map(track => {
      const checked = kept.has(track.index);
      const flags = trackFlags(track).filter(flag => !(checked && defaultIndex !== null && flag === 'Default'));
      if (checked && track.index === defaultIndex) flags.unshift('New default');
      return `<tr class="${checked ? '' : 'subtitle-remove'}">
        <td><input type="checkbox" data-subtitle-index="${track.index}" ${checked ? 'checked' : ''} ${submitting ? 'disabled' : ''} aria-label="Keep stream ${track.index}"></td>
        <td>#${track.index}</td><td>${esc(languageName(track.language))}<small>${esc(track.language || 'und')}</small></td>
        <td>${esc(codecName(track.codec))}</td><td>${esc(track.title || '—')}</td>
        <td>${flags.map(flag => `<span class="badge">${esc(flag)}</span>`).join(' ') || '—'}</td>
      </tr>`;
    }).join('');
    $('#subtitles-empty').hidden = visible.length > 0 || !preview;
    header.checked = allTracks.length > 0 && kept.size === allTracks.length;
    header.indeterminate = kept.size > 0 && kept.size < allTracks.length;
    header.disabled = !allTracks.length || submitting;
    controls().forEach(button => button.disabled = !allTracks.length || submitting);
    $('#subtitles-total').textContent = allTracks.length;
    $('#subtitles-kept').textContent = kept.size;
    $('#subtitles-removed').textContent = removedTracks.length;
    const warnings = [];
    if (removedTracks.some(t => t.dispositions?.forced)) warnings.push('A Forced subtitle will be removed; translated foreign dialogue may disappear.');
    if (defaultCleared) warnings.push('The selected new default was unchecked. Choose another retained track or preserve existing defaults.');
    if (defaultIndex !== null) warnings.push('The selected track will be the only default subtitle. Forced flags and audio/video defaults stay unchanged.');
    else if (removedTracks.some(t => t.dispositions?.default)) warnings.push('A Default subtitle will be removed. Retained track flags are not reassigned.');
    if (allTracks.length && !kept.size) warnings.push('All embedded subtitles will be removed.');
    const warning = $('#subtitles-warnings');
    warning.textContent = warnings.join(' ');
    warning.hidden = warnings.length === 0;
    const removeLabel = `Remove ${removedTracks.length} track${removedTracks.length === 1 ? '' : 's'}`;
    submit.disabled = submitting || !preview?.eligible || (!removedTracks.length && !defaultChanged());
    submit.textContent = submitting ? 'Queueing…' : defaultIndex !== null
      ? (removedTracks.length ? removeLabel + ' & set default' : 'Set default subtitle') : removeLabel;
  }

  library.addEventListener('click', async event => {
    const button = event.target.closest('[data-subtitles]');
    if (!button || button.disabled) return;
    const row = button.closest('.media-row');
    const id = ++requestId;
    mediaId = row.dataset.id;
    preview = null; kept = new Set(); submitting = false;
    defaultIndex = null; defaultCleared = false;
    search.value = ''; error.hidden = true;
    $('#subtitles-name').textContent = row.dataset.name;
    $('#subtitles-source').textContent = '';
    status.textContent = 'Loading embedded tracks…';
    render();
    if (!dialog.open) dialog.showModal();
    try {
      const data = await api(`/api/media/${encodeURIComponent(library.dataset.scope)}/${encodeURIComponent(mediaId)}/subtitles`);
      if (id !== requestId || !dialog.open) return;
      preview = data;
      kept = new Set(tracks().map(track => track.index));
      $('#subtitles-name').textContent = data.name;
      $('#subtitles-source').textContent = [data.resolution, label(data.codec), label(data.hdr), 'MKV', size(data.size)].filter(Boolean).join(' · ');
      status.textContent = data.eligible
        ? 'Lossless remux · all video/audio tracks, HDR and Dolby Vision data are validated before replacing the source. No GPU or encoder required. Temporary space for full-size copies is needed.'
        : (data.reasons || []).join(' ');
      status.classList.toggle('error', !data.eligible);
      render();
    } catch (e) {
      if (id !== requestId || !dialog.open) return;
      status.textContent = ''; error.textContent = e.message; error.hidden = false;
    }
  });
  function close() { if (!submitting) dialog.close(); }
  $$('[data-subtitles-close]', dialog).forEach(button => button.addEventListener('click', close));
  dialog.addEventListener('cancel', event => { if (submitting) event.preventDefault(); });
  dialog.addEventListener('close', () => { requestId++; });
  header.addEventListener('change', () => {
    kept = new Set(header.checked ? tracks().map(t => t.index) : []);
    render();
  });
  body.addEventListener('change', event => {
    const box = event.target.closest('[data-subtitle-index]');
    if (!box) return;
    const index = Number(box.dataset.subtitleIndex);
    if (box.checked) kept.add(index); else kept.delete(index);
    render();
    body.querySelector(`[data-subtitle-index="${index}"]`)?.focus();
  });
  controls().forEach(button => button.addEventListener('click', () => {
    const mode = button.dataset.subtitlesSelect;
    kept = new Set(tracks().filter(t => mode === 'all' || (mode === 'preferred' && preferred(t.language))).map(t => t.index));
    render();
  }));
  defaultSelect.addEventListener('change', () => {
    defaultIndex = defaultSelect.value === '' ? null : Number(defaultSelect.value);
    defaultCleared = false;
    render();
  });
  search.addEventListener('input', render);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (submit.disabled || !preview?.eligible) return;
    const count = removed().length;
    const defaultText = defaultIndex === null ? '' : `\n\nSet ${trackLabel(tracks().find(t => t.index === defaultIndex))} as the only default subtitle? Other subtitle default flags will be cleared; forced flags remain unchanged.`;
    const confirmText = `Remove ${count} embedded subtitle track(s) from "${preview.name}" and keep ${kept.size}? The source will be replaced after lossless validation.${kept.size ? '' : '\n\nALL embedded subtitles will be removed.'}`;
    if (!window.confirm(confirmText + defaultText)) return;
    submitting = true; error.hidden = true; render();
    try {
      await api('/api/subtitle-cleanup', {method: 'POST', body: JSON.stringify({
        scope: library.dataset.scope, media_id: mediaId, revision_id: preview.revision_id,
        keep_indices: [...kept], confirm_remove_all: kept.size === 0, default_index: defaultIndex,
      })});
      notify(`Subtitle cleanup queued · ${count} to remove · ${kept.size} to keep${defaultIndex === null ? '' : ' · set default #' + defaultIndex}.`);
      submitting = false;
      dialog.close();
      await refreshQueue();
    } catch (e) {
      if (dialog.open) { error.textContent = e.message; error.hidden = false; }
      else notify(e.message, true);
    } finally { submitting = false; render(); }
  });
}
