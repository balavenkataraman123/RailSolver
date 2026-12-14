// Shared by every railsim page: navigation, server calls, general.xml settings, train parameters,
// thumbnails and the route/corridor hand-over between the corridor page and the trains page.
'use strict';

const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmtTime = s => { s = Math.round(s); return `${Math.floor(s / 3600)}:${String(Math.floor(s % 3600 / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`; };
const fmtNum = (x, d = 0) => x === null || x === undefined || !isFinite(x) ? '–' : (+x).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d });
// categorical series colours, assigned to a train when it is selected and kept while it stays selected
const SERIES = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647'];

// ---------------------------------------------------------------- navigation
const PAGES = [['index.html', 'Corridor'], ['trains.html', 'Trains & simulation'], ['consist.html', 'Consist maker'], ['custom.html', 'Custom train']];
function navBar(active) {
  const n = document.createElement('nav');
  n.className = 'topnav';
  n.innerHTML = `<b class="brand">railsim</b>` + PAGES.map(([href, label]) =>
    `<a href="${href}" class="${href === active ? 'on' : ''}">${label}</a>`).join('') +
    `<span class="navnote" id="navNote"></span>`;
  document.body.prepend(n);
}

// ---------------------------------------------------------------- server calls
// Every server call goes through here so errors always say what went wrong.
async function api(path, what, opts = {}) {
  let r;
  try {
    r = await fetch(path, opts);
  } catch (e) {
    throw new Error(`${what}: can't reach the railsim server at ${location.host}. Check that ` +
      `"python3 -m railsim.server" is still running in a terminal; if it was restarted, reload this page.`);
  }
  const text = await r.text();
  let body;
  try { body = JSON.parse(text); }
  catch { throw new Error(`${what}: server replied HTTP ${r.status} with an unexpected response: ${text.slice(0, 200)}`); }
  if (!r.ok) throw new Error(`${what}: ${body.error || 'HTTP ' + r.status}`);
  return body;
}
const post = (path, what, body) => api(path, what, { method: 'POST', body: JSON.stringify(body) });

// Poll a server job until it ends. onLog gets new log lines; returns the result (or null if cancelled).
async function pollJob(job, onLog, every = 700) {
  let since = 0, misses = 0;
  for (;;) {
    await new Promise(res => setTimeout(res, every));
    let j;
    try { j = await api(`/api/job/${job}?since=${since}`, 'Checking progress'); misses = 0; }
    catch (e) { if (e.message.includes("can't reach") && ++misses < 8) continue; throw e; }
    since += j.log.length;
    if (j.log.length) onLog(j.log);
    if (j.status === 'done') return j.result;
    if (j.status === 'error') throw new Error(j.error || 'the job failed without a message; see the server terminal');
    if (j.status === 'cancelled') return null;
  }
}

// ---------------------------------------------------------------- general.xml
let GENERAL = null;
async function loadGeneral() { GENERAL = await api('/api/general', 'Loading general.xml'); return GENERAL; }
let _settingsPatch = {}, _settingsTimer = null;
function saveSetting(name, value) {   // debounced; several changes go in one write
  if (GENERAL) GENERAL.settings[name] = value;
  _settingsPatch[name] = value;
  clearTimeout(_settingsTimer);
  _settingsTimer = setTimeout(async () => {
    const patch = _settingsPatch; _settingsPatch = {};
    try { await post('/api/general', 'Saving settings to general.xml', { settings: patch }); flashNote('settings saved to general.xml'); }
    catch (e) { flashNote(e.message, true); }
  }, 400);
}
async function saveGeneral(patch, note = 'saved to general.xml') {
  GENERAL = await post('/api/general', 'Saving general.xml', patch);
  flashNote(note);
  return GENERAL;
}
function flashNote(msg, bad) {
  const n = $('navNote'); if (!n) return;
  n.textContent = msg; n.style.color = bad ? '#c92a2a' : '';
  clearTimeout(flashNote.t); flashNote.t = setTimeout(() => { n.textContent = ''; }, bad ? 9000 : 2500);
}

// Bind form inputs to general.xml settings: <input data-setting="cant_mm">. Empty = automatic (null).
function bindSettings(root = document) {
  root.querySelectorAll('[data-setting]').forEach(el => {
    const k = el.dataset.setting, v = GENERAL.settings[k];
    if (el.type === 'checkbox') el.checked = !!v; else el.value = v ?? '';
    el.addEventListener('change', () => {
      let val = el.type === 'checkbox' ? el.checked : el.value;
      if (el.type === 'number') val = el.value === '' ? null : +el.value;
      saveSetting(k, val);
      el.dispatchEvent(new CustomEvent('setting', { bubbles: true, detail: { k, val } }));
    });
  });
}

// ---------------------------------------------------------------- route hand-over
// The corridor page keeps the route being edited in localStorage; after a build it also stores the
// exact request it built, so the trains page simulates on the same (server-cached) corridor.
const ROUTE_KEY = 'railsim.route', CORRIDOR_KEY = 'railsim.corridor';
const getJSON = k => { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } };
const setJSON = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); return true; } catch { return false; } };

const ALIGN_SETTINGS = ['cant_mm', 'vertical', 'design_radius_m', 'design_speed_kmh', 'design_cant_deficiency_mm', 'max_grade',
  'smooth_m', 'rail_buffer_km', 'rail_types', 'max_turn_deg', 'remove_loops', 'loop_tolerance_m', 'time_limit_s'];
function routeRequest(route, settings) {
  const st = {};
  ALIGN_SETTINGS.forEach(k => { st[k] = settings[k] ?? null; });
  return {
    name: route.name || 'route',
    points: route.points.map(p => ({ lat: p.lat, lon: p.lon, name: p.name || '', stop: !!p.stop, dwell_s: p.dwell_s ?? 120 })),
    legs: route.legs.map(l => ({ mode: l.mode, line_speed_kmh: l.line_speed_kmh ?? null, cant_mm: l.cant_mm ?? null,
      existing_speeds: l.existing_speeds !== false, unknown_speed_kmh: l.unknown_speed_kmh ?? null,
      design_radius_m: l.design_radius_m ?? null })),
    settings: st,
  };
}

// ---------------------------------------------------------------- train parameters
const PARAMS = [
  { g: 'Consist', k: 'length_m', label: 'Length', unit: 'm', step: 1 },
  { g: 'Consist', k: 'cars', label: 'Cars', unit: '', step: 1 },
  { g: 'Consist', k: 'seats', label: 'Seats', unit: '', step: 1 },
  { g: 'Mass', k: 'tare_t', label: 'Empty mass', unit: 't', step: 1 },
  { g: 'Mass', k: 'payload_t', label: 'Payload', unit: 't', step: 1 },
  { g: 'Mass', k: 'rotational_factor', label: 'Rotating-mass factor', unit: '×', step: 0.01 },
  { g: 'Speed', k: 'max_operating_kmh', label: 'Operating top speed', unit: 'km/h', step: 1 },
  { g: 'Speed', k: 'max_design_kmh', label: 'Design top speed', unit: 'km/h', step: 1 },
  { g: 'Traction', k: 'power_source', label: 'Power source', unit: '', choice: [['electric', 'Electric'], ['diesel', 'Diesel']] },
  { g: 'Traction', k: 'power_kw', label: 'Power at the wheel', unit: 'kW', step: 50 },
  { g: 'Traction', k: 'max_tractive_effort_kn', label: 'Starting tractive effort', unit: 'kN', step: 5 },
  { g: 'Diesel fuel', k: 'transmission_efficiency', label: 'Engine-to-wheel efficiency', unit: '×', step: 0.01, diesel: true },
  { g: 'Diesel fuel', k: 'sfc_g_per_kwh', label: 'Fuel consumption', unit: 'g/kWh', step: 5, diesel: true },
  { g: 'Diesel fuel', k: 'hep_kw', label: 'Head-end power load', unit: 'kW', step: 10, diesel: true },
  { g: 'Braking', k: 'service_decel_ms2', label: 'Service braking', unit: 'm/s²', step: 0.05 },
  { g: 'Running resistance R = A + B·v + C·v²', k: 'davis_a_kn', label: 'A', unit: 'kN', step: 0.1 },
  { g: 'Running resistance R = A + B·v + C·v²', k: 'davis_b_kn_per_kmh', label: 'B', unit: 'kN per km/h', step: 0.001 },
  { g: 'Running resistance R = A + B·v + C·v²', k: 'davis_c_kn_per_kmh2', label: 'C', unit: 'kN per (km/h)²', step: 0.00001 },
  { g: 'Curving and grades', k: 'max_cant_deficiency_mm', label: 'Cant deficiency', unit: 'mm', step: 1 },
  { g: 'Curving and grades', k: 'tilting', label: 'Tilting', unit: '', bool: true },
  { g: 'Curving and grades', k: 'max_grade_percent', label: 'Grade rating', unit: '%', step: 0.1 },
];

// Parameter form. onChange(key, value) fires per edit; base (optional) marks fields that differ from it.
function paramForm(box, train, { base = null, onChange, onReset } = {}) {
  let html = '', g = null;
  const isDiesel = train.power_source === 'diesel';
  PARAMS.filter(p => !p.diesel || isDiesel).forEach(p => {
    if (p.g !== g) { if (g) html += '</div>'; g = p.g; html += `<div class="pgroup"><div class="pgh">${esc(g)}</div>`; }
    const v = train[p.k] ?? PARAM_DEFAULTS[p.k];
    const changed = base && !paramSame(p, base[p.k] ?? PARAM_DEFAULTS[p.k], v);
    html += `<label class="prow ${changed ? 'changed' : ''}" data-k="${p.k}" title="${changed ? 'Original: ' + esc(base[p.k] ?? PARAM_DEFAULTS[p.k]) + ' (click ↺ to restore)' : ''}">
      <span>${esc(p.label)}</span>` +
      (p.bool ? `<input type="checkbox" ${v ? 'checked' : ''}>` :
       p.choice ? `<select>${p.choice.map(([val, lab]) => `<option value="${val}" ${val === v ? 'selected' : ''}>${lab}</option>`).join('')}</select>` :
       `<input type="number" step="${p.step}" value="${v ?? ''}">`) +
      `<span class="unit">${esc(p.unit)}</span>${changed ? '<button class="rst" title="Restore original value">↺</button>' : '<span></span>'}</label>`;
  });
  box.innerHTML = html + '</div>';
  box.querySelectorAll('.prow').forEach(row => {
    const k = row.dataset.k, inp = row.querySelector('input, select'), p = PARAMS.find(q => q.k === k);
    inp.addEventListener('change', () => onChange?.(k, p.bool ? inp.checked : p.choice ? inp.value : (inp.value === '' ? null : +inp.value)));
    row.querySelector('.rst')?.addEventListener('click', ev => { ev.preventDefault(); onReset?.(k); });
  });
}

const PARAM_DEFAULTS = { power_source: 'electric', transmission_efficiency: 0.82, sfc_g_per_kwh: 215, hep_kw: 0 };
function paramSame(p, a, b) {
  if (p.bool) return !!a === !!b;
  if (p.choice) return (a ?? '') === (b ?? '');
  return +a === +b;
}
// Energy of a run in the unit that suits its train: litres of diesel, or kWh at the wheel for electric trains.
function energyOf(r) {
  return r.power_source === 'diesel'
    ? { total: r.fuel_l, perKm: r.fuel_l_per_km, perSeat: r.fuel_l_per_seat_100km, unit: 'L', cum: r.fuel_l_cum, what: 'diesel fuel' }
    : { total: r.energy_kwh, perKm: r.kwh_per_km, perSeat: r.kwh_per_seat_100km, unit: 'kWh', cum: r.energy_kwh_cum, what: 'traction energy' };
}

// Performance envelope from parameters (same formulas as railsim/train.py), for live previews.
function teAt(t, vk) {
  if (t.te_curve && t.te_curve.length) {
    const c = [...t.te_curve].sort((a, b) => a[0] - b[0]);
    if (vk <= c[0][0]) return c[0][1];
    for (let i = 1; i < c.length; i++) if (vk <= c[i][0]) return c[i - 1][1] + (c[i][1] - c[i - 1][1]) * (vk - c[i - 1][0]) / (c[i][0] - c[i - 1][0]);
    return c[c.length - 1][1];
  }
  return Math.min(t.max_tractive_effort_kn, t.power_kw / Math.max(vk / 3.6, 0.1));
}
const resAt = (t, vk) => t.davis_a_kn + t.davis_b_kn_per_kmh * vk + t.davis_c_kn_per_kmh2 * vk * vk;
// balancing speed on level track (where tractive effort = resistance), capped at the design top speed
function balancingSpeed(t) {
  for (let v = 1; v < 700; v += 1) if (teAt(t, v) <= resAt(t, v)) return v - 1;
  return 700;
}

async function downloadTrainXML(train) {
  const { xml } = await post('/api/train/xml', 'Writing train XML', train);
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([xml], { type: 'application/xml' }));
  a.download = (train.id || 'train').replace(/[^\w-]+/g, '_') + '.xml';
  a.click();
}

const slug = s => (String(s || 'train').normalize('NFKD').replace(/[^\w]+/g, '_').replace(/^_|_$/g, '') || 'train').slice(0, 40);
function uniqueId(base, taken) { let id = slug(base), i = 2; while (taken.includes(id)) id = `${slug(base)}_${i++}`; return id; }

// ---------------------------------------------------------------- thumbnails (side views, SVG)
// Each vehicle is drawn in a 100 x 40 box facing left (cab/nose at x = 0); rail at y = 39.
function vehicleShape(a, role) {
  const body = a.body || '#d5d9de', stripe = a.stripe || '#1d3f8f', acc = a.accent || '#2b2f36';
  const glass = '#3b4a5a';
  const win = (y0, h, x0, x1, w, gap) => { let s = ''; for (let x = x0; x + w <= x1; x += w + gap) s += `<rect x="${x}" y="${y0}" width="${w}" height="${h}" rx="1" fill="${glass}"/>`; return s; };
  const wheels = `<g fill="#30343a"><circle cx="13" cy="35.6" r="3.2"/><circle cx="22" cy="35.6" r="3.2"/><circle cx="78" cy="35.6" r="3.2"/><circle cx="87" cy="35.6" r="3.2"/></g>
    <rect x="9" y="33" width="17" height="2" fill="#495057"/><rect x="74" y="33" width="17" height="2" fill="#495057"/>`;
  const outline = `stroke="#00000055" stroke-width="0.6"`;
  let s = '';
  switch (a.style) {
    case 'genesis':
      s = `<path d="M3,33 L3,17 L11,7 L97,7 Q98,7 98,9 L98,33 Z" fill="${body}" ${outline}/>
        <path d="M6,17 L12,9.5 L20,9.5 L20,17 Z" fill="${glass}"/>
        <path d="M3,22 L98,22 L98,26 L3,26 Z" fill="${stripe}"/><path d="M3,26 L60,26 L52,29 L3,29 Z" fill="${acc}"/>
        <path d="M30,9 h60 v4 h-60z" fill="#00000018"/>`;
      break;
    case 'electric':
      s = `<path d="M3,33 L3,15 L9,8 L91,8 L97,15 L97,33 Z" fill="${body}" ${outline}/>
        <path d="M5,15 L10,10 L16,10 L16,15 Z" fill="${glass}"/><path d="M95,15 L90,10 L84,10 L84,15 Z" fill="${glass}"/>
        <path d="M3,23 L97,23 L97,27 L3,27 Z" fill="${stripe}"/><path d="M3,15 L16,15 L16,27 L3,27Z" fill="${acc}" opacity=".85"/>
        <path d="M28,8 l6,-5 l6,5 M31,3 h6" stroke="#30343a" stroke-width="1" fill="none"/>
        <rect x="35" y="11" width="40" height="6" rx="1" fill="#00000014"/>`;
      break;
    case 'charger':
      s = `<path d="M2,33 L2,23 Q3,11 17,7 L98,7 L98,33 Z" fill="${body}" ${outline}/>
        <path d="M5,19 Q7,12 15,9.5 L19,9.5 L19,19 Z" fill="${glass}"/>
        <path d="M2,25 Q40,20 98,14 L98,19 Q40,26 2,30 Z" fill="${stripe}"/>
        <path d="M2,30 Q40,26 98,22 L98,24 Q40,28 2,32Z" fill="${acc}"/>`;
      break;
    case 'mpi':
      s = `<path d="M3,33 L3,11 Q3,6 8,6 L97,6 L97,33 Z" fill="${body}" ${outline}/>
        <rect x="6" y="9" width="12" height="7" rx="1" fill="${glass}"/>
        <path d="M3,21 L97,21 L97,27 L3,27 Z" fill="${stripe}"/><path d="M3,27 L97,27 L97,30 L3,30Z" fill="${acc}"/>
        <g fill="#00000022">${win(9, 8, 30, 92, 6, 3)}</g>`;
      break;
    case 'amfleet':
      s = `<rect x="2" y="11" width="96" height="22" rx="4" fill="${body}" ${outline}/>
        ${win(16, 6, 11, 90, 5.5, 2.3)}<rect x="2" y="24" width="96" height="2.4" fill="${stripe}"/>
        <rect x="2" y="26.6" width="96" height="1.2" fill="${acc}"/><rect x="3.5" y="14" width="4.5" height="15" rx="1" fill="#00000022"/><rect x="92" y="14" width="4.5" height="15" rx="1" fill="#00000022"/>`;
      break;
    case 'venture':
      s = `<path d="M2,33 L2,15 Q2,10 8,10 L92,10 Q98,10 98,15 L98,33 Z" fill="${body}" ${outline}/>
        <rect x="2" y="15" width="96" height="9" fill="${acc}"/>${win(16, 7, 12, 88, 10, 3)}
        <rect x="2" y="27" width="96" height="1.6" fill="${stripe}"/><rect x="4" y="14" width="5" height="17" rx="1" fill="#00000030"/>`;
      break;
    case 'superliner':
      s = `<rect x="2" y="2" width="96" height="31" rx="4" fill="${body}" ${outline}/>
        ${win(6, 8, 8, 94, 9, 2.5)}${win(23, 5, 26, 76, 6, 3)}
        <rect x="2" y="17" width="96" height="2.4" fill="${stripe}"/><rect x="2" y="19.6" width="96" height="1.2" fill="${acc}"/>
        <rect x="11" y="22" width="6" height="11" fill="#00000022"/><rect x="83" y="22" width="6" height="11" fill="#00000022"/>`;
      break;
    case 'bilevel':
      s = `<path d="M2,33 L2,10 L9,3 L91,3 L98,10 L98,33 Z" fill="${body}" ${outline}/>
        ${win(8, 6, 12, 90, 7, 2.6)}${win(19, 6, 12, 90, 7, 2.6)}
        <rect x="2" y="27" width="96" height="6" fill="${stripe}"/><rect x="45" y="17" width="10" height="16" fill="#00000026"/>`;
      break;
    case 'dash8':
      s = `<path d="M3,33 L3,13 L8,7 L23,7 L23,9 L97,9 L97,33 Z" fill="${body}" ${outline}/>
        <path d="M5,14 L9,9.5 L20,9.5 L20,14 Z" fill="${glass}"/>
        <path d="M3,27 L97,15 L97,21 L3,33 Z" fill="${stripe}"/><path d="M3,24 L97,12 L97,14 L3,26 Z" fill="${acc}"/>
        <g fill="#00000020">${win(12, 6, 32, 92, 5, 3)}</g>`;
      break;
    case 'lrc':
      s = `<path d="M2,33 L2,27 Q5,14 24,11 L98,11 L98,33 Z" fill="${body}" ${outline}/>
        <path d="M2,33 L2,27 Q5,14 24,11 L30,11 L30,33 Z" fill="${stripe}"/>
        <path d="M8,19 Q12,14 22,12.6 L23,19 Z" fill="${glass}"/>
        <rect x="30" y="21" width="68" height="4" fill="${acc}"/><rect x="2" y="29" width="96" height="2.5" fill="${acc}"/>`;
      break;
    case 'f40':
      s = `<path d="M2,33 L2,19 L6,16 L6,8 L23,8 L23,11 L97,11 L97,33 Z" fill="${body}" ${outline}/>
        <rect x="8" y="10" width="13" height="5" rx="1" fill="${glass}"/>
        <rect x="2" y="22" width="95" height="4" fill="${acc}"/><rect x="2" y="26" width="95" height="2" fill="${stripe}"/>
        <g fill="#00000022">${win(13, 5, 30, 92, 4, 4)}</g>`;
      break;
    case 'f59':
      s = `<path d="M2,33 L2,20 L11,9 L97,9 L97,33 Z" fill="${body}" ${outline}/>
        <path d="M5,19 L12,11 L20,11 L20,19 Z" fill="${glass}"/>
        <rect x="2" y="22" width="95" height="6" fill="${stripe}"/><rect x="2" y="28" width="95" height="2" fill="${acc}"/>
        <g fill="#00000022">${win(12, 5, 30, 92, 4, 4)}</g>`;
      break;
    case 'lrccoach':
      s = `<path d="M2,33 L2,17 Q2,11 9,11 L91,11 Q98,11 98,17 L98,33 Z" fill="${body}" ${outline}/>
        <rect x="2" y="15" width="96" height="8" fill="${acc}"/>${win(16, 6, 10, 92, 8, 3)}
        <rect x="2" y="25" width="96" height="1.6" fill="${stripe}"/>`;
      break;
    case 'budd': {
      let fl = ''; for (let y = 25.5; y < 33; y += 1.5) fl += `<rect x="2" y="${y}" width="96" height="0.5" fill="#00000026"/>`;
      s = `<rect x="2" y="10" width="96" height="23" rx="3" fill="${body}" ${outline}/>${fl}
        ${win(14, 7, 11, 90, 7, 3)}<rect x="2" y="22" width="96" height="1.8" fill="${acc}"/><rect x="2" y="23.8" width="96" height="1.2" fill="${stripe}"/>
        <rect x="3.5" y="13" width="4.5" height="17" rx="1" fill="#00000022"/><rect x="92" y="13" width="4.5" height="17" rx="1" fill="#00000022"/>`;
      break;
    }
    case 'horizon':
      s = `<rect x="2" y="10" width="96" height="23" rx="2" fill="${body}" ${outline}/>
        ${win(15, 7, 12, 88, 7, 3)}<rect x="2" y="23.5" width="96" height="2.4" fill="${stripe}"/><rect x="2" y="26" width="96" height="1.2" fill="${acc}"/>
        <rect x="4" y="13" width="5" height="18" fill="#00000026"/><rect x="91" y="13" width="5" height="18" fill="#00000026"/>`;
      break;
    case 'viewliner':
      s = `<rect x="2" y="6" width="96" height="27" rx="3" fill="${body}" ${outline}/>
        ${win(8.5, 3.5, 10, 90, 7, 3)}${win(15, 7, 10, 90, 7, 3)}
        <rect x="2" y="24" width="96" height="2.4" fill="${stripe}"/><rect x="2" y="26.6" width="96" height="1.2" fill="${acc}"/>
        <rect x="2" y="6" width="5" height="27" fill="${acc}" opacity=".8"/><rect x="93" y="6" width="5" height="27" fill="${acc}" opacity=".8"/>`;
      break;
    case 'emu': {
      const bi = a.level === 'bi', top = bi ? 3 : 10;
      const front = role === 'lead' || role === 'tail';
      s = front ? `<path d="M3,33 L3,${top + 7} Q3,${top} 11,${top} L98,${top} L98,33 Z" fill="${body}" ${outline}/>
          <path d="M5,${top + 9} Q6,${top + 3} 12,${top + 2.5} L16,${top + 2.5} L16,${top + 9} Z" fill="${glass}"/>`
        : `<rect x="2" y="${top}" width="96" height="${33 - top}" rx="3" fill="${body}" ${outline}/>`;
      s += bi ? win(8, 6, 22, 92, 8, 2.5) + win(20, 5, 22, 92, 8, 2.5) : win(15, 7, 24, 92, 9, 3);
      s += `<rect x="2" y="27" width="96" height="2.5" fill="${stripe}"/><rect x="2" y="29.5" width="96" height="1" fill="${acc}"/>
        <rect x="${front ? 18 : 10}" y="${bi ? 18 : 14}" width="5" height="${bi ? 15 : 19}" fill="#00000033"/><rect x="80" y="${bi ? 18 : 14}" width="5" height="${bi ? 15 : 19}" fill="#00000033"/>`;
      break;
    }
    default: {  // 'hsr' trainsets: nose car for lead/tail, otherwise an intermediate car
      const long = a.nose !== 'medium';
      if (role === 'lead' || role === 'tail') {
        s = long ? `<path d="M1,33 C1,27 8,13 40,10.5 L98,10 L98,33 Z" fill="${body}" ${outline}/>
            <path d="M14,17.5 C18,14 24,12.6 32,12 L33,17.5 Z" fill="${glass}"/>
            <path d="M1,31 C10,26 40,24.5 98,24.5 L98,27 C40,27 12,28.5 3,33 Z" fill="${stripe}"/>`
          : `<path d="M2,33 C2,24 8,12 26,10.5 L98,10 L98,33 Z" fill="${body}" ${outline}/>
            <path d="M8,18 C10,14 15,12.3 22,12 L23,18 Z" fill="${glass}"/>
            <path d="M2,30 C10,26 30,24.5 98,24.5 L98,27 C30,27 10,28.5 2,32 Z" fill="${stripe}"/>`;
        s += `<rect x="${long ? 44 : 30}" y="15" width="${long ? 52 : 66}" height="6" fill="${acc}" opacity=".9"/>${win(15.5, 5, long ? 46 : 32, 95, 6, 2.6)}`;
      } else {
        s = `<rect x="1.5" y="10" width="97" height="23" rx="3" fill="${body}" ${outline}/>
          <rect x="1.5" y="15" width="97" height="6" fill="${acc}" opacity=".9"/>${win(15.5, 5, 6, 95, 6, 2.6)}
          <rect x="1.5" y="24.5" width="97" height="2.5" fill="${stripe}"/>`;
      }
    }
  }
  return s + wheels;
}

// Vehicles to draw for a train: explicit list (consists) or lead + middle cars + tail (trainsets).
function trainVehicles(t, maxCars) {
  const app = t.appearance || {};
  if (Array.isArray(app.vehicles) && app.vehicles.length) {
    let vs = app.vehicles.map((v, i) => ({ ...v, role: 'mid', flip: !!v.reversed }));
    if (maxCars && vs.length > maxCars) {   // keep both ends and show the gap
      const head = vs.slice(0, maxCars - 1), last = vs[vs.length - 1];
      vs = [...head, { gap: true, hidden: vs.length - maxCars }, last];
    }
    return vs;
  }
  const n = Math.max(2, t.cars || 8), shown = maxCars ? Math.min(n, maxCars) : n;
  const a = { style: app.style || 'hsr', nose: app.nose, level: app.level, body: app.body, stripe: app.stripe, accent: app.accent };
  const out = [{ ...a, role: 'lead' }];
  for (let i = 1; i < shown - 1; i++) out.push({ ...a, role: 'mid' });
  if (maxCars && n > shown) out.splice(out.length, 0, { gap: true, hidden: n - shown });
  out.push({ ...a, role: 'tail', flip: true });
  return out;
}

// SVG markup of a train. opts: maxCars (thumbnail: 3), height in px.
function trainSVG(t, { maxCars = 3, height = 34, cls = 'thumb' } = {}) {
  const vs = trainVehicles(t, maxCars);
  let x = 0, g = '';
  vs.forEach(v => {
    if (v.gap) { g += `<text x="${x + 13}" y="27" font-size="16" fill="#868e96" text-anchor="middle">⋯</text>`; x += 26; return; }
    const inner = vehicleShape(v, v.role);
    g += v.flip ? `<g transform="translate(${x + 100},0) scale(-1,1)">${inner}</g>` : `<g transform="translate(${x},0)">${inner}</g>`;
    x += 101;
  });
  const w = x - 1;
  return `<svg class="${cls}" viewBox="-1 0 ${w + 2} 40" height="${height}" width="${height * (w + 2) / 40}" role="img" aria-label="${esc(t.name || '')} side view">
    <rect x="-1" y="38.6" width="${w + 2}" height="1.4" fill="#adb5bd"/>${g}</svg>`;
}
function vehicleSVG(v, height = 30) { return trainSVG({ appearance: { vehicles: [v] } }, { maxCars: 0, height }); }
