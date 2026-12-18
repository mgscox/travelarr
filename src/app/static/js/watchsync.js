// Watched-state sync with a second Plex server (opt-in: only while Settings names one).
import {
  $, S, api, dev, errorPanel, fmtBytes, h, nav, post, toast,
} from './core.js';
import { closeSheet, openSheet } from './sheet.js';

const syncOn = () => !!(S.state && S.state.syncEnabled && S.state.syncServer);
const stillOpen = srid => srid === S.sheetRid && !$('#sheet').hidden;
const fmtDay = sec => (sec ? ` ${new Date(sec * 1000).toLocaleDateString([], { month: 'short', day: 'numeric' })}` : '');

export function syncButton() {
  if (!syncOn()) return null;
  const why = S.state.syncServer.connError;
  return h('button', {
    class: 'btn small', onclick: () => openWatchSync(), title: why || null,
  }, 'Sync watched state');
}

export async function openWatchSync(back = closeSheet) {
  const srid = ++S.sheetRid;
  const src = S.state.serverName || 'Plex', dst = S.state.syncServer.name;
  const head = h('div', { class: 'detail-head' }, h('div', {},
    h('h1', {}, 'Sync watched state'),
    h('div', { class: 'muted small' }, `Compares what you watched on ${src} and ${dst}, for the titles copied to ${dev()}.`)));
  const backBtn = h('button', { class: 'btn small', onclick: () => back() }, 'Back');
  openSheet(head, h('div', { class: 'spinner' }), h('p', { class: 'muted small' }, 'Checking...'));
  let d;
  try { d = await post('/api/watchsync/check'); }
  catch (e) {
    if (srid === S.sheetRid) openSheet(head, errorPanel(e, () => openWatchSync(back)), backBtn);
    return;
  }
  if (srid !== S.sheetRid) return;
  const g = d.groups;
  const sel = new Set();     // row ids to apply (state changes and conflicts)
  const flips = new Set();   // conflicts the user turned around
  const del = new Set();     // copies to delete from the NAS (only with "delete watched" on)
  [...g.toSource, ...g.toTarget, ...g.unwatch, ...g.conflicts].forEach(r => sel.add(r.id));
  g.delete.forEach(r => del.add(r.id));
  const conflictIds = new Set(g.conflicts.map(r => r.id));
  const delRows = new Map();
  // A conflict turned around ends unwatched (the listed side is the watched one), so its copy stays.
  const kept = id => conflictIds.has(id) && flips.has(id);
  const delIds = () => [...del].filter(id => !kept(id));
  const btn = h('button', { class: 'btn primary' });
  const paint = () => {
    const n = delIds(), bytes = g.delete.filter(r => n.includes(r.id)).reduce((a, r) => a + r.size, 0);
    const parts = [sel.size && `${sel.size} change${sel.size === 1 ? '' : 's'}`,
      n.length && `delete ${n.length} · ${fmtBytes(bytes)}`].filter(Boolean);
    btn.textContent = parts.length ? `Apply · ${parts.join(' · ')}` : 'Apply';
    btn.disabled = !parts.length;
    delRows.forEach((el, id) => { el.hidden = kept(id); });
  };
  const tick = (set, r, checked = true) => {
    const cb = h('input', { type: 'checkbox', checked });
    cb.onchange = () => { cb.checked ? set.add(r.id) : set.delete(r.id); paint(); };
    return cb;
  };
  const row = (set, r, line, extra) => h('label', { class: 'ep rs' }, tick(set, r),
    h('span', { class: 'et' }, h('b', {}, r.label), ` · ${line}`), extra);
  const quiet = (r, line) => h('div', { class: 'ep rs muted' }, h('span', { class: 'n' }),
    h('span', { class: 'et' }, h('b', {}, r.label), ` · ${line}`));
  const side = s => (s === 'source' ? src : dst);
  const state = st => (st.watched ? `watched${fmtDay(st.at)}` : st.offset ? `${Math.round(st.offset / 60000)} min in`
    : 'marked unwatched');
  const conflict = r => {
    const line = h('span', {});
    const seg = h('span', { class: 'seg ws-pick' });
    const paintC = () => {
      const pick = flips.has(r.id) ? (r.pick === 'source' ? 'target' : 'source') : r.pick;
      line.textContent = ` · ${src}: ${state(r.source)} · ${dst}: ${state(r.target)}`;
      seg.replaceChildren(...['source', 'target'].map(s => h('button', {
        type: 'button', class: pick === s ? 'on' : null,
        onclick: ev => {
          ev.preventDefault();
          if (pick !== s) { flips.has(r.id) ? flips.delete(r.id) : flips.add(r.id); paintC(); paint(); }
        },
      }, `Keep ${side(s)}`)));
    };
    paintC();
    return h('label', { class: 'ep rs ws-conflict' }, tick(sel, r),
      h('span', { class: 'et' }, h('b', {}, r.label), line), seg);
  };
  const group = (title, rows, note) => (rows.length ? [h('h3', {}, `${title} (${rows.length})`),
    note ? h('p', { class: 'muted small' }, note) : null, rows] : null);
  const writes = g.toSource.length + g.toTarget.length + g.unwatch.length + g.conflicts.length;
  btn.onclick = async () => {
    const deletes = delIds();
    if (deletes.length && !confirm(`Delete ${deletes.length} watched title(s) from ${dev()}? `
      + `Each is deleted only once ${src} confirms it is watched.`)) return;
    btn.disabled = true;
    btn.textContent = 'Applying...';
    try {
      const r = await post('/api/watchsync/apply', { token: d.token, ids: [...sel], flips: [...flips], deletes });
      const parts = [r.toSource && `${r.toSource} on ${src}`, r.toTarget && `${r.toTarget} on ${dst}`]
        .filter(Boolean);
      const extra = [r.deleted && `deleted ${r.deleted} from ${dev()} (${fmtBytes(r.bytes)})`,
        r.kept && `kept ${r.kept}: not watched on ${src}`, r.busy && `${r.busy} busy, try again`,
        r.failed && `${r.failed} failed (see the log)`, r.skipped && `${r.skipped} already in step`]
        .filter(Boolean);
      toast([parts.length ? `Updated ${parts.join(', ')}` : (deletes.length ? '' : 'Nothing updated'), ...extra]
        .filter(Boolean).join(' · ') || 'Nothing changed');
      S.dirty = true;
      nav.refreshState();
      if (stillOpen(srid)) back();
    } catch (e) { toast(e.message); if (stillOpen(srid)) paint(); }
  };
  paint();
  const summary = [`${d.checked} copied title(s) checked`, writes && `${writes} to update`,
    d.agree && `${d.agree} already agree`,
    (g.mismatched.length + g.unmatched.length) && `${g.mismatched.length + g.unmatched.length} not synced`]
    .filter(Boolean).join(' · ');
  openSheet(head,
    h('p', { class: 'muted small' }, summary),
    writes ? null
      : h('div', { class: 'empty' }, `${src} and ${dst} agree on every copied title.`),
    group(`Mark watched on ${src}`, g.toSource.map(r => row(sel, r, `watched on ${dst}${fmtDay(r.at)}`))),
    group(`Mark watched on ${dst}`, g.toTarget.map(r => row(sel, r, `watched on ${src}${fmtDay(r.at)}`))),
    group('Mark unwatched', g.unwatch.map(r => row(sel, r, `marked unwatched on ${side(r.on)}`))),
    group('Conflicts', g.conflicts.map(conflict), 'Both servers changed since the last sync. The newer change is picked; you can turn it around.'),
    group(`Delete from ${dev()}`, g.delete.map(r => {
      const el = row(del, r, `watched · ${fmtBytes(r.size)}`);
      delRows.set(r.id, el);
      return el;
    }), `Deleted after the sync, once ${src} confirms each is watched.`),
    group('Not synced', [
      ...g.mismatched.map(r => quiet(r, `${src} and ${dst} matched different titles`)),
      ...g.unmatched.map(r => quiet(r, `not in ${dst}'s Plex yet; scan the library there`))]),
    h('div', { class: 'sticky-actions' }, btn, backBtn));
}

export function syncPanel() {
  const st = S.state;
  const src = st.serverName || 'your Plex server';
  const cur = st.syncServer;
  // Only the current choice until the list is opened: Settings asks plex.tv for the
  // servers only then, so with the sync off nothing new happens on this page.
  const pick = h('select', {}, h('option', { value: cur ? cur.id : '', selected: true }, cur ? cur.name : 'Off'));
  const save = async body => {
    try { await post('/api/settings', body); toast('Saved'); } catch (e) { toast(e.message); }
    await nav.refreshState(); nav.render();
  };
  // Says why the list holds no server to choose, and stays until the list is asked for again.
  const listNote = h('div', {});
  let others = null;
  const again = () => h('div', { class: 'bar' }, h('button', {
    class: 'btn small', onclick: () => { others = null; load(); },
  }, 'Search for Plex servers again'));
  const load = () => {
    if (others) return;
    others = [];
    listNote.replaceChildren(h('p', { class: 'muted small' }, 'Searching for your Plex servers...'));
    api('/api/servers').then(r => {
      others = r.servers.filter(s => s.id !== st.serverId);
      pick.replaceChildren(h('option', { value: '', selected: !cur }, 'Off'),
        ...others.map(s => h('option', { value: s.id, selected: !!cur && cur.id === s.id },
          `${s.name}${s.online ? '' : ' (offline)'}`)));
      listNote.replaceChildren(...(others.length ? [] : [
        h('p', { class: 'small warn' }, `Your Plex account has no server other than ${src}. `,
          `Sign in to the Plex server on ${dev()} with the same Plex account, then search again.`),
        again()]));
    }).catch(e => {
      others = null;
      listNote.replaceChildren(h('p', { class: 'small warn' }, `Could not get your Plex servers: ${e.message}`), again());
    });
  };
  pick.onfocus = load;
  pick.onpointerdown = load;
  pick.onchange = () => {
    const s = (others || []).find(o => o.id === pick.value);
    if (pick.value && !s) return;
    save({ syncServerId: s ? s.id : null, syncServerName: s ? s.name : null });
  };
  const url = h('input', { type: 'url', value: (cur && cur.preferredUrl) || '', placeholder: 'Found through Plex when empty' });
  const relay = h('input', { type: 'checkbox', checked: !!(cur && cur.allowRelay) });
  const delWatched = h('input', { type: 'checkbox', checked: !!st.syncDeleteWatched });
  delWatched.onchange = () => save({ syncDeleteWatched: delWatched.checked });
  const delMovies = h('input', { type: 'checkbox', checked: !!st.syncDeleteMovies });
  delMovies.onchange = () => save({ syncDeleteMovies: delMovies.checked });
  const connLine = !cur ? null : cur.conn ? `Connected via ${cur.conn.kind}: ${cur.conn.url}`
    : cur.connError ? `Not connected: ${cur.connError}` : 'Connects when you sync';
  return h('div', { class: 'panel' }, h('h2', {}, 'Watched state'),
    h('p', { class: 'muted small' },
      `Keep what you watched the same on ${src} and a Plex server that plays the files on ${dev()}. `,
      'Nothing syncs on its own: Local Files gets a Sync watched state button that shows every change first.'),
    h('div', { class: 'field' }, h('label', {}, `Sync with the Plex server on ${dev()}`), pick),
    listNote,
    cur ? [
      h('p', { class: `small ${cur.connError ? 'warn' : 'muted'}` }, connLine),
      h('p', { class: 'small warn' }, 'Turn off Plex\'s Sync My Watch State and Ratings (plex.tv account settings) ',
        'while this is on: the two would overwrite each other.'),
      h('label', { class: 'check small' }, delWatched, `Delete watched episodes from ${dev()} after syncing`),
      h('p', { class: 'muted small ws-sub' }, `Listed in the sync preview, ticked; each is deleted only once ${src} `,
        'confirms it is watched, so the record of watching it stays.'),
      st.syncDeleteWatched ? h('label', { class: 'check small ws-sub' }, delMovies, 'Also delete watched movies') : null,
      h('details', { class: 'ws-adv' }, h('summary', { class: 'small' }, `Connection to ${cur.name}`),
        h('div', { class: 'field' }, h('label', {}, 'Fixed address (optional)'), url),
        h('label', { class: 'check small' }, relay, 'Allow Plex Relay'),
        h('div', { class: 'bar' }, h('button', {
          class: 'btn small', onclick: () => save({ syncPreferredUrl: url.value, syncAllowRelay: relay.checked }),
        }, 'Save'))),
    ] : null);
}
