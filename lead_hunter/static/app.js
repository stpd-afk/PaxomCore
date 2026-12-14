'use strict';
const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const icon = name => `<i data-lucide="${name}"></i>`;
const icons = () => window.lucide?.createIcons();
function stored(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } }
function remember(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch {} }
function toast(message, error = false) { const n = $('#toast'); n.textContent = message; n.classList.toggle('error', error); n.hidden = false; clearTimeout(toast.timer); toast.timer = setTimeout(() => n.hidden = true, 5000); }
async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
  const body = await response.json();
  if (!response.ok) { const error = Error(body.error || `Ошибка ${response.status}`); error.data = body; throw error; }
  return body;
}
async function copy(value) { try { await navigator.clipboard.writeText(value); toast('Скопировано'); } catch { toast('Не удалось скопировать. Выделите текст вручную.', true); } }
function webURL(value) {
  try { if (/[\u0000-\u0020<>"\\]/.test(value)) return ''; const u = new URL(value); return ['http:','https:'].includes(u.protocol) && !u.username && !u.password ? u.href : ''; } catch { return ''; }
}
function contactURL(value, label) {
  try {
    if (/[\u0000-\u0020<>"\\]/.test(value)) return '';
    const u = new URL(value); if (u.username || u.password) return '';
    const domains = {Telegram:['t.me','www.t.me','telegram.me','www.telegram.me'],WhatsApp:['wa.me','www.wa.me','api.whatsapp.com','web.whatsapp.com','www.whatsapp.com','whatsapp.com','chat.whatsapp.com'],Viber:['viber.com','www.viber.com','invite.viber.com','chats.viber.com'],Max:['max.ru','www.max.ru','web.max.ru'],VK:['vk.me','www.vk.me','vk.com','www.vk.com','m.vk.com','vk.ru','www.vk.ru','m.vk.ru']};
    if (['http:','https:'].includes(u.protocol)) return domains[label]?.includes(u.hostname) && (!u.port || ['80','443'].includes(u.port)) ? value : '';
    const apps = {Telegram:['tg:',['resolve','join']],WhatsApp:['whatsapp:',['send']],Viber:['viber:',['chat','pa']],Max:['max:',['max.ru']]};
    const app = apps[label]; return app && u.protocol === app[0] && app[1].includes(u.hostname) && !u.port ? value : '';
  } catch { return ''; }
}
function phone(value) { return String(value || '').split(/[,;\n]/).map(x => x.trim()).find(x => /^\+?[\d ().-]{7,40}$/.test(x) && x.replace(/\D/g,'').length >= 7 && x.replace(/\D/g,'').length <= 15) || ''; }
function email(value) { return String(value || '').split(/[,;\n]/).map(x => x.trim()).find(x => /^[^\s<>]+@[^\s<>]+\.[^\s<>]+$/.test(x) && !/[\u0000-\u001f]/.test(x)) || ''; }
function link(url, text, cls = '') { const safe = webURL(url); return safe ? `<a class="${cls}" href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>` : ''; }
function contactButtons(item, compact = false) {
  let out = ''; const p = phone(item.phone), e = email(item.email);
  if (p) out += `<a class="contact channel-phone" href="tel:${esc(p.replace(/[^+\d]/g,''))}" title="Позвонить ${esc(p)}">${icon('phone')}<span>Позвонить</span></a><button class="icon-button" data-copy="${esc(p)}" title="Скопировать телефон" aria-label="Скопировать телефон">${icon('copy')}</button>`;
  if (e) out += `<a class="contact channel-email" href="mailto:${esc(encodeURIComponent(e))}" title="${esc(e)}">${icon('mail')}<span>Email</span></a><button class="icon-button" data-copy="${esc(e)}" title="Скопировать email" aria-label="Скопировать email">${icon('copy')}</button>`;
for (const contact of item.social_links || []) { const url = contactURL(contact.url, contact.label); if (url) out += `<a class="contact channel-${esc(contact.label.toLowerCase())}" href="${esc(url)}" title="${esc(contact.label)}" target="_blank" rel="noopener noreferrer">${icon(({Telegram:'send',WhatsApp:'phone-call',Viber:'messages-square',Max:'message-circle-more',VK:'users-round'})[contact.label] || 'message-circle')}<span>${esc(contact.label)}</span></a>`; }
  if (compact) {
    const group = document.createElement('div');
    group.innerHTML = out;
    return [...group.querySelectorAll('a')].map(a => {
      a.setAttribute('aria-label',a.title);
      a.querySelector('span')?.remove();
      return a.outerHTML;
    }).join('') || '<span class="muted">Нет данных</span>';
  }
  return out || '<span class="muted">Прямые контакты не найдены</span>';
}
let view = 'home', page = 1, pageSize = 40, total = 0, rows = [], loadId = 0;
const selections = {potential:new Set(stored('lh-picks-potential', [])),candidates:new Set(stored('lh-picks-candidates', [])), relevant:new Set(stored('lh-picks-relevant', []))};
const settings = stored('lh-search', {});
let cities = Array.isArray(settings.cities) && settings.cities.length ? settings.cities.slice(0,20) : [];
let categories = Array.isArray(settings.categories) && settings.categories.length ? settings.categories.slice(0,20) : ['строительные компании'];
function persistSearch() {
  const controls = Object.fromEntries(['source','limit','workers','normal-cards','visible','discovery'].map(id => { const node = document.getElementById(id); return [id,node.type === 'checkbox'?node.checked:node.value]; }));
  remember('lh-search', {...controls,cities,categories,geo:$('input[name=geo]:checked')?.value || 'city',mode:$('input[name=search-mode]:checked').value});
}
function renderChips() {
  for (const [kind, values] of [['city',cities],['category',categories]]) {
    $(`#${kind}-chips`).innerHTML = values.map((value,index) => `<span class="chip">${esc(value)}<button type="button" data-remove-${kind}="${index}" aria-label="Удалить ${esc(value)}" title="Удалить">${icon('x')}</button></span>`).join('');
  } icons(); persistSearch();
}
function addChip(kind) { const input = $(`#${kind}-input`), values = kind === 'city' ? cities : categories; const value = input.value.trim(); if (!value) return; if (values.length >= 20) return toast('Не более 20 значений', true); if (!values.includes(value)) values.push(value); input.value = ''; renderChips(); }
for (const kind of ['city','category']) {
  $(`#add-${kind}`).onclick = () => addChip(kind);
  $(`#${kind}-input`).onkeydown = event => { if (event.key === 'Enter') { event.preventDefault(); addChip(kind); } };
}

const systemMotion = matchMedia('(prefers-reduced-motion: reduce)');
const motionOff = () => systemMotion.matches;
const count = n => Number(n || 0).toLocaleString('ru-RU');
const filterForm = $('.filters'), filterModal = $('#filter-dialog');
const filterFields = $$('.filters input,.filters select');
const queryFields = $$('#saved-query,#saved-city,#saved-channel,#sort');
const fieldNames = {
  'verified':'verified_only', 'priority':'priority', 'site-status':'site_status',
  'website-min':'website_min','website-max':'website_max','lead-min':'lead_min','lead-max':'lead_max',
  'one-page':'one_page','stale':'stale','no-mobile':'no_mobile','no-https':'no_https',
  'has-contact':'has_contact','exclude-chains':'exclude_chains','issues-only':'issues_only'
};
const presets = {
  local:{verified:true,'site-status':'absent'},
  repair:{'issues-only':true,'has-contact':true},
  priority:{priority:'HIGH','exclude-chains':true},
  check:{'site-status':'unknown'}
};
const savedFilters = stored('paxom-filters-v2', {});
function setField(node, value) {
  if (node.type === 'checkbox') node.checked = value === true;
  else if (node.tagName === 'SELECT' && ![...node.options].some(option => option.value === value)) node.selectedIndex = 0;
  else node.value = value ?? '';
}
function fieldValues(nodes) {
  return Object.fromEntries(nodes.map(node => [node.id,node.type === 'checkbox' ? node.checked : node.value]));
}
function updateFilterForm() {
  const unknown = $('#site-status').value === 'unknown';
  const noSite = unknown || $('#site-status').value === 'absent';
  $('#unknown-hint').hidden = !unknown;
  $('#site-checks-note').hidden = !noSite;
  $('#priority option[value="HIGH"]').disabled = unknown;
  if (unknown && $('#priority').value === 'HIGH') $('#priority').value = '';
  $('#lead-min').max = unknown ? '59' : '100';
  if (unknown && $('#lead-min').valueAsNumber > 59 && document.activeElement !== $('#lead-min')) $('#lead-min').value = '';
  $('#site-checks').disabled = noSite;
  $('#site-checks').hidden = noSite;
  if (noSite) $$('#site-checks input').forEach(node => setField(node, null));
  for (const key of ['website','lead']) {
    const low = $(`#${key}-min`), high = $(`#${key}-max`);
    high.setCustomValidity(low.valueAsNumber > high.valueAsNumber ? 'Верхняя граница меньше нижней' : '');
  }
  const values = fieldValues(filterFields);
  for (const b of $$('[data-preset]')) {
    const model = presets[b.dataset.preset];
    b.setAttribute('aria-pressed',String(Object.keys(values).every(k => (model[k] || '') === (values[k] || ''))));
  }
}
function showValues(values){
  filterFields.forEach(node => setField(node,values[node.id]));
  updateFilterForm();
}
showValues(savedFilters);
queryFields.forEach(node => setField(node,savedFilters[node.id]));
let applied = fieldValues(filterFields);
function filters(forSearch = false) {
  return Object.fromEntries(Object.entries(fieldNames).map(([id,name]) => {
    const value = applied[id];
    return [name, !forSearch && typeof value === 'boolean' ? (value ? '1' : '0') : value];
  }));
}
function hasQuery() { return $('#saved-query').value.trim() || $('#saved-city').value || $('#saved-channel').value; }
function saveFilters() {
  const active = filterFields.filter(node => applied[node.id]);
  const summary = active.map(node => {
    const value = applied[node.id];
    if (node.type === 'checkbox') return node.parentElement.textContent.trim();
    if (node.tagName === 'SELECT') return [...node.options].find(option=>option.value === value)?.textContent;
    return (node.id.startsWith('lead') ? 'Лид' : 'Сайт') + (node.id.endsWith('min') ? ' от ' : ' до ') + value;
  }).join(' · ');

  $('#filter-summary').textContent = summary || 'Без ограничений по сайту, контактам и приоритету';
  $('#filter-applied').textContent = summary ? 'Применено: ' + summary : '';
  $('#filter-applied').hidden = !summary;
  $$('.filter-count').forEach(node => { node.textContent = active.length || ''; node.parentElement.title = summary; });
  $('#reset-all').hidden = !(active.length || hasQuery());
  remember('paxom-filters-v2',{...applied,...fieldValues(queryFields)});
}
$('#open-filters').onclick = $('#search-filters').onclick = () => {
  showValues(applied); filterModal.showModal(); $('.filter-body').scrollTop = 0;
};
$('#close-filters').onclick = () => filterModal.close();
filterForm.oninput = updateFilterForm;
filterForm.onreset = e => { e.preventDefault(); showValues({}); };
for (const b of $$('[data-preset]')) b.onclick = () => showValues(presets[b.dataset.preset]);
filterForm.onsubmit = e => {
  e.preventDefault();
  updateFilterForm();
  if (!filterForm.reportValidity()) return;
  applied = fieldValues(filterFields);
  filterModal.close(); saveFilters(); page = 1; loadLeads();
};
$('#reset-all').onclick = () => {
  showValues({});
  queryFields.forEach(node=> setField(node,null));
  applied = fieldValues(filterFields);
  saveFilters(); page = 1; loadLeads();
};

const manualSiteLabels = {
  present:['Есть сайт','verified'], absent:['Без сайта','no-site'], unverified:['Не проверен','uncertain']
};
function websiteState(item, useManual = true) {
  const choice = item.is_relevant && useManual && manualSiteLabels[item.manual_website_status];
  if (Array.isArray(choice)) return choice;
  if (item.site_status === 'absent' || (!item.site_status && item.website_status === 'NO_WEBSITE')) return ['Не указан','no-site'];
  if (item.site_status === 'verified' || (!item.site_status && item.website_status === 'WEBSITE_VERIFIED')) return ['Есть сайт','verified'];
  return ['На проверку','uncertain'];
}
function fitScore(item){
  const value = item.fit_score ?? item.lead_score ?? item.score;
  return Number.isFinite(value) ? Math.min(100, Math.max(0,value)) : null;
}
function fitLabel(item) {
  return {HIGH:'Высокий',MEDIUM:'Средний',LOW:'Низкий'}[item.fit_priority || item.lead_priority] || 'Не указан';
}
function favoriteButton(item) {
  const label = item.is_relevant ? 'Вернуть в подбор' : 'Добавить в «К связи»';
  return `<button class="icon-button heart ${item.is_relevant?'active':''}" data-heart="${esc(item.id)}" title="${label}" aria-label="${label}" aria-pressed="${!!item.is_relevant}">${icon('heart')}</button>`;
}
function card(item) {
  const [label,state] = websiteState(item), selected = selections[view]?.has(item.id);
  const score = fitScore(item), priority = fitLabel(item);
  const city = item.city || 'Город не указан';
  const step = item.next_action || item.lead_reasons || 'Проверить карточку';
  const summary = item.manual_website_status ? 'Метка задана вручную' : state === 'no-site' ? 'В источнике не указан сайт. Проверьте перед обращением.' : label;
  return `<article class="company-card" data-lead="${esc(item.id)}">
    <header class="card-head">
      <input type="checkbox" data-pick="${esc(item.id)}" ${selected?'checked':''} aria-label="Выбрать ${esc(item.name)}">
      <button class="card-title" data-open="${esc(item.id)}" aria-haspopup="dialog" aria-expanded="${drawerId === item.id}" aria-controls="company-drawer" title="${esc(item.name)}">${esc(item.name)}</button>
      ${favoriteButton(item)}
    </header>
    <div class="card-meta">
      <span class="card-city" title="${esc(item.address || city)}">${esc(city)}</span>
      <div class="card-status">
        <span class="badge ${state}" title="${summary}">${label}</span>
        ${score == null ? '' : `<span class="priority" title="${priority} приоритет · ${esc(step)}" aria-label="${priority} приоритет: ${score} из 100">${score}<small>/100</small></span>`}
      </div>
    </div>
    <footer class="card-foot">
      <div class="contacts channels-col">${contactButtons(item,true)}</div>
      <button class="icon-button" data-demo-lead="${esc(item.id)}" title="Создать или открыть демо" aria-label="Создать или открыть демо">${icon('panels-top-left')}</button>
    </footer>
  </article>`;
}
let displayedView = null;
function selectionState() {
  const selected = selections[view] || new Set();
  const ready = displayedView === view;
  $('#selection-count').textContent = `Выбрано: ${ready ? selected.size : 0}`;
  $('#delete-selected').disabled = !ready || !selected.size;
  $('#unselect').hidden = $('#delete-selected').hidden = !ready || !selected.size;
  $('#clear-view').disabled = !ready || !total || !!hasQuery() || Object.values(applied).some(Boolean);
  $('#clear-view').title = $('#clear-view').disabled ? 'Сбросьте фильтры перед очисткой вкладки' : 'Удалить все компании этой вкладки';
  $('#select-page').disabled = !ready || !rows.length;
  $('#select-page').checked = rows.length > 0 && rows.every(x => selected.has(x.id));
  $('#select-page').indeterminate = rows.some(x => selected.has(x.id)) && !$('#select-page').checked;
  remember(`lh-picks-${view}`, [...selected]);
}

// Pre-render the two disjoint cohorts; only project points while visible.

/* The grayscale plate is artwork only. The two data cohorts never overlap. */
function createGalaxy() {
  const canvas = $('#galaxy-canvas'), pause = $('#galaxy-pause'), caption = $('#galaxy-caption');
  const artLabel = $('#galaxy-art-label');
  const ctx = canvas.getContext('2d');
  const art = new Image();
  art.decoding = 'async';
  let plate = null;
  art.onload = () => {
    const texture = document.createElement('canvas');
    const side = Math.min(1080,art.naturalWidth,art.naturalHeight);
    texture.width = texture.height = side;
    const src = texture.getContext('2d');
    const imageScale = .73*side/art.naturalWidth;
    const width = art.naturalWidth*imageScale, height = art.naturalHeight*imageScale;
    const x = side*.5-width*.32, y = side*.5-height*.43;
    src.filter = 'grayscale(1) contrast(1.52) brightness(.94)';
    // M74's luminous nucleus is displaced from the photo midpoint; rotate about it.
    src.drawImage(art,x,y,width,height);
    src.filter = 'none';
    src.globalCompositeOperation = 'destination-in';
    // The Hubble mosaic extends beyond the printed crop. Feather all four edges
    // before projecting the image so the crop never becomes a spinning rectangle.
    for (const edge of [src.createLinearGradient(x,0,x+width,0),src.createLinearGradient(0,y,0,y+height)]) {
      edge.addColorStop(0,'#fff0'); edge.addColorStop(.10,'#fff4');
      edge.addColorStop(.23,'#fff'); edge.addColorStop(.77,'#fff');
      edge.addColorStop(.90,'#fff4'); edge.addColorStop(1,'#fff0');
      src.fillStyle = edge; src.fillRect(0,0,side,side);
    }
    const mask = src.createRadialGradient(side/2,side/2,side*.34,side/2,side/2,side*.499);
    mask.addColorStop(0,'#fff'); mask.addColorStop(1,'#ffffff00');
    src.fillStyle = mask; src.fillRect(0,0,side,side);
    plate = texture; artLabel.hidden = !total; draw();
  };
  art.src = '/static/paxom-galaxy.jpg';
  let outer = [], core = [], total = 0, selected = 0;
  let previous = 0, angle = -.24, frame = 0, time = 0, spread = .78, extent = .78;
  let inView = true, paused = stored('paxom-galaxy-paused', false);
  const maxDots = 3200;
  const tau = 2*Math.PI;
  const still = () => paused || systemMotion.matches;
  const eased = f => 1 - Math.pow(1 - Math.min(1,Math.max(0,f)),3);

  function cohort(size, central, prior) {
    const points = [];
    let seed = central ? 1942 : 713;
    const rand = () => (seed = seed * 16807 % 2147483647) / 2147483647;
    for (let i = 0; i < size; i++) {
      const t = Math.pow(rand(), .81), jitter = rand()+rand()-1;
      // Analytical spiral for marks; the actual texture is not included in this count.
      const a = (i%2)*Math.PI + .48 + 5.2*t + jitter*(central ? 1.95 : .64);
      const radius = central ? .11 + t*.30 : .43 + t*.55 + jitter*.085;
      points.push({a, radius,
        r:(central ? 2.45 : 1.72)*(.8+rand()*.46),
        depth:rand(), born:prior[i]?.born ?? (time + Math.min(250,i-prior.length)*2)
      });
    }
    return points;
  }
  function paintArtwork(rx,ry) {
    const ready = !!plate;
    ctx.save();
    ctx.scale(rx,ry); ctx.rotate(angle);
    if (ready) {
      ctx.globalAlpha = Math.min(.83,.50 + Math.log1p(total)*.056);
      ctx.drawImage(plate,-1.43,-1.43,2.86,2.86);
    } else {
      // Honest offline fallback until the bundled artwork has decoded.
      const glow = ctx.createRadialGradient(0,0,0,0,0,.75);
      glow.addColorStop(0,'#878787'); glow.addColorStop(.26,'#373737'); glow.addColorStop(1,'#10101000');
      ctx.fillStyle = glow; ctx.fillRect(-1,-1,2,2);
    }
    ctx.restore();
  }
  function drawCohort(points,rx,ry,marked) {
    const dpr = Math.min(devicePixelRatio,1.7);
    ctx.strokeStyle = 'rgba(8,8,8,.83)';
    for (const point of points) {
      const a = point.a + angle*(marked ? 1.27 : 1) + .018*point.depth;
      const x = Math.cos(a)*point.radius*rx, y = Math.sin(a)*point.radius*ry;
      const r = dpr*point.r;
      const alpha = still() ? 1 : .12 + .88*eased((time-point.born)/700);
      ctx.globalAlpha = alpha*(marked ? 1 : .83);
      ctx.fillStyle = marked ? '#fff' : '#bcbcbc';
      ctx.beginPath();
      if (marked) { ctx.moveTo(x,y-r); ctx.lineTo(x+r,y); ctx.lineTo(x,y+r); ctx.lineTo(x-r,y); ctx.closePath(); }
      else ctx.arc(x,y,r,0,tau);
      if (marked) { ctx.lineWidth = dpr*1.2; ctx.stroke(); ctx.fill(); }
      else {
        ctx.lineWidth = dpr*2.15; ctx.stroke();
        ctx.strokeStyle = '#d3d3d3'; ctx.lineWidth = dpr*.77; ctx.stroke();
        ctx.strokeStyle = 'rgba(8,8,8,.83)';
      }
    }
    ctx.globalAlpha = 1;
  }
  function draw() {
    if (!ctx) return;
    const w = canvas.width, h = canvas.height;
    ctx.clearRect(0,0,w,h);
    if (!total) return;
    const compact = canvas.clientHeight < 660;
    const zoom = still() ? extent : spread;
    const rx = Math.min(w*.49,h*(compact ? .97 : 1.2))*zoom;
    const ry = Math.min(h*(compact ? .31 : .355),w*.34)*zoom;
    ctx.save();
    ctx.translate(w*.5,h*(compact ? .293 : .357));
    ctx.rotate(-.18);
    paintArtwork(rx,ry);
    drawCohort(outer,rx,ry,false);
    drawCohort(core,rx,ry,true);
    ctx.restore();
  }
  function tick(now) {
    if (!previous || now - previous >= 1000/24) {
      if (previous) {
        const dt = Math.min(now-previous,100);
        time += dt;
        angle = (angle+dt*.000076)%tau;
        spread += (extent-spread)*Math.min(1,dt*.004);
      }
      previous = now; draw();
    }
    frame = requestAnimationFrame(tick);
  }
  function motion() {
    cancelAnimationFrame(frame); previous = 0;
    pause.hidden = !ctx || !total || systemMotion.matches;
    if (!pause.hidden && !paused && !document.hidden && inView) frame = requestAnimationFrame(tick);
    const label = paused ? 'Продолжить вращение' : 'Приостановить вращение';
    pause.title = label; pause.setAttribute('aria-label',label);
    pause.innerHTML = icon(paused?'play':'pause'); icons();
  }
  new ResizeObserver(() => {
    const ratio = Math.min(devicePixelRatio,1.7);
    canvas.width = Math.max(1,Math.round(canvas.clientWidth*ratio));
    canvas.height = Math.max(1,Math.round(canvas.clientHeight*ratio));
    draw();
  }).observe(canvas);
  new IntersectionObserver(([entry]) => { inView = entry.isIntersecting; motion(); }).observe(canvas);
  document.addEventListener('visibilitychange',motion);
  systemMotion.addEventListener('change',() => { motion(); draw(); });
  pause.onclick = () => {
    paused = !paused; remember('paxom-galaxy-paused',paused);
    if (paused) spread = extent;
    motion();
    if (paused) draw();
  };
  return (reviewed, chosen) => {
    const nextTotal = Math.max(0, Math.round(Number(reviewed)||0));
    const nextSelected = Math.min(nextTotal,Math.max(0,Math.round(Number(chosen)||0)));
    const changed = total !== nextTotal || selected !== nextSelected;
    total = nextTotal; selected = nextSelected;
    $('#galaxy-empty').hidden = !!total;
    caption.hidden = !total; artLabel.hidden = !total || !plate;
    if (!total) {
      outer = []; core = []; spread = extent = .78; angle = -.24; time = 0;
      draw(); motion(); return;
    }
    if (!changed) return;
    const dots = Math.min(total,maxDots);
    const marked = selected ? Math.max(1,Math.min(dots - (total > selected ? 1 : 0),Math.round(dots*selected/total))) : 0;
    extent = Math.min(1.05,.78+Math.log1p(total)*.041);
    caption.innerHTML = `<span>Подходят ${count(selected)}</span><span>Остальные ${count(total-selected)}</span>${total > maxDots ? '<small>в масштабе</small>':''}`;
    if (!ctx) return;
    outer = cohort(dots-marked,false,outer);
    core = cohort(marked,true,core);
    draw(); motion();
  };
}
const galaxy = createGalaxy();
let statsRequest = 0;
async function loadStats() {
  const request = ++statsRequest, data = await api('/api/stats');
  if (request !== statsRequest) return;
  const potential = Math.max(0,Number(data.potential_count || 0));
  $('#nav-potential').textContent = count(potential);
  $('#nav-potential').hidden = false;
}
async function loadLeads() {
  if (view === 'demos') return loadDemos();
  if (view === 'home') return loadStats();
  const sequence = ++loadId; $('#page-error').hidden = true; $('#lead-grid').setAttribute('aria-busy','true');
  if (!$('#lead-grid').children.length) $('#lead-grid').innerHTML = '<p class="empty" role="status">Загрузка компаний…</p>';
  try {
    const query = new URLSearchParams({...filters(),view,page,page_size:pageSize,q:$('#saved-query').value,city:$('#saved-city').value,channel:$('#saved-channel').value,sort:$('#sort').value});
    const data = await api('/api/leads?' + query); if (sequence !== loadId) return;
    total = data.total; if (page > 1 && (page-1)*pageSize >= total) { page = Math.max(1,Math.ceil(total/pageSize)); return loadLeads(); }
    const grid = $('#lead-grid'), edition = `${view}:${page}`;
    const focusedLead = grid.contains(document.activeElement) && document.activeElement.dataset.open;
    grid.classList.toggle('entering',grid.dataset.edition !== edition);
    grid.dataset.edition = edition;
    displayedView = view;
    rows = data.leads; grid.innerHTML = rows.map(card).join('') || `<div class="empty"><b>Компаний по этим условиям нет</b><span>${view === 'potential' ? 'Здесь появятся результаты смарт-подбора.' : 'Сбросьте фильтры или начните новый подбор.'}</span></div>`;
    if (drawerId != null && !drawerTrigger()) closeDrawer();
    if (focusedLead) grid.querySelector(`[data-open="${CSS.escape(focusedLead)}"]`)?.focus({preventScroll:true});
    $('#view-count').textContent = count(total); $('#page-label').textContent = `${page} / ${Math.max(1,Math.ceil(total/pageSize))} · ${total} компаний`;
    $('#previous-page').disabled = page <= 1; $('#next-page').disabled = page*pageSize >= total; selectionState(); icons(); await loadStats(); document.body.dataset.ready = 'true';
  } catch (error) { if (sequence === loadId) { if (!rows.length) $('#lead-grid').replaceChildren(); $('#page-error').textContent = error.message; $('#page-error').hidden = false; } }
  finally { if (sequence === loadId) $('#lead-grid').setAttribute('aria-busy','false'); }
}
function setView(next) {
  const changed = next !== view;
  view = next; page = 1; loadId++;
  $('#home').hidden = view !== 'home';
  if (changed && drawerId != null) closeDrawer(false);
  if (changed) window.scrollTo(0,0);
  if (changed) {
    displayedView = null; rows = []; total = 0;
    $('#lead-grid').replaceChildren();
    $('#page-label').textContent = ''; $('#view-count').textContent = '–';
    $('#previous-page').disabled = $('#next-page').disabled = true;
    selectionState();
  }
  $$('.nav-button[data-view]').forEach(n => {
    const active = n.dataset.view === view;
    n.classList.toggle('active',active);
    if (active) n.setAttribute('aria-current','page'); else n.removeAttribute('aria-current');
  });
  $('#leads-section').hidden = ['home','demos'].includes(view); $('#demos-section').hidden = view !== 'demos';
  $('#view-title').firstChild.textContent = ({potential:'Потенциальные ',relevant:'К связи ',candidates:'Компании '})[view] || '';
  loadLeads();
}
async function favorite(id, button) {
  const origin = view, item = rows.find(x => x.id === id);
  if (displayedView !== origin || !item) return;
  button.disabled = true;
  try {
    const result = await api(`/api/leads/${id}/relevant`,{is_relevant:!item.is_relevant});
    if (result.csv_updated === false) toast('Изменения сохранены в базе. Не удалось обновить файл CSV.',true);
    else toast(item.is_relevant ? 'Компания возвращена в подбор' : 'Компания добавлена в «К связи»');
    selections[origin].delete(id); remember(`lh-picks-${origin}`,[...selections[origin]]);
    await (['demos','home'].includes(view) ? loadStats() : loadLeads());
  } catch (e) { toast(e.message,true); } finally { button.disabled = false; }
}
$('#unselect').onclick = () => {
  selections[view].clear(); $$('[data-pick]').forEach(n=>n.checked=false); selectionState();
};
$('#select-page').onchange = event => { rows.forEach(x => event.target.checked ? selections[view].add(x.id) : selections[view].delete(x.id)); $$('[data-pick]').forEach(n => n.checked = event.target.checked); selectionState(); };
$('#delete-selected').onclick = async () => {
  const origin = view;
  if (displayedView !== origin) return;
  const ids = [...selections[origin]];
  if (!ids.length || !confirm(`Удалить ${ids.length} выбранных компаний, в том числе на других страницах или скрытых фильтрами?`)) return;
  await removeLeads('/api/leads/delete', {ids}, origin);
};
$('#clear-view').onclick = async () => {
  const origin = view;
  if (displayedView !== origin || !confirm(`Удалить ВСЕ компании, в том числе на других страницах, из вкладки «${({relevant:'К связи',potential:'Потенциальные',candidates:'Компании'})[origin]}»? Другую вкладку это не очищает.`)) return;
  await removeLeads('/api/leads/clear', {}, origin);
};
async function removeLeads(path, payload, origin) {
  try {
    const result = await api(path,{...payload,view:origin,relevant:origin === 'relevant'});
    if (result.csv_updated === false) toast('Изменения сохранены в базе. Не удалось обновить файл CSV.',true);
    if (payload.ids) payload.ids.forEach(id => selections[origin].delete(id)); else selections[origin].clear();
    remember(`lh-picks-${origin}`,[...selections[origin]]);
    if (view === origin) closeDrawer();
    await (['demos','home'].includes(view) ? loadStats() : loadLeads());
  } catch (e) { toast(e.message,true); }
}
$('#previous-page').onclick = () => { if (page > 1) { page--; loadLeads(); } }; $('#next-page').onclick = () => { if (page*pageSize < total) { page++; loadLeads(); } };
$('#page-size').onchange = () => { pageSize = Number($('#page-size').value); page = 1; loadLeads(); };
$('#refresh').onclick = loadLeads;
let filterTimer; queryFields.forEach(node => node.addEventListener(node.type === 'search' ? 'input':'change', () => { clearTimeout(filterTimer); saveFilters(); filterTimer = setTimeout(() => { page = 1; loadLeads(); },node.type === 'search' ? 250:0); }));
let companyMap = null, drawerId = null, drawerVersion = 0, drawerDrag = null, drawerMotion = null;
const drawer = $('#company-drawer'), moveDrawer = $('#move-drawer'), workspaceApp = $('.app');
const pendingSiteLabels = new Map();
const drawerMobile = matchMedia('(max-width: 760px)');
function finishDrawerMotion() {
  drawerMotion?.cancel(); drawerMotion = null;
  $('#company-details').getAnimations().forEach(animation => animation.cancel());
  drawer.classList.remove('closing');
}
systemMotion.addEventListener('change',() => { if (motionOff()) finishDrawerMotion(); });
function drawerTrigger() { return drawerId == null ? null : $(`[data-open="${drawerId}"]`); }
function drawerModality(open) {
  const modal = open && drawerMobile.matches;
  workspaceApp.inert = modal;
  if (modal) drawer.setAttribute('aria-modal','true');
  else drawer.removeAttribute('aria-modal');
}
function placeDrawer(x, y) {
  const w = drawer.offsetWidth, h = drawer.offsetHeight, gap = 12;
  drawer.style.left = Math.max(gap, Math.min(x, innerWidth - w - gap)) + 'px';
  drawer.style.top = Math.max(gap, Math.min(y, innerHeight - h - gap)) + 'px';
}
function anchorDrawer(anchor) {
  const rect = anchor.getBoundingClientRect();
  placeDrawer(innerWidth - drawer.offsetWidth - 32, Math.max(12, Math.min(rect.top,80)));
}
function animateDrawer(anchor, opening) {
  finishDrawerMotion();
  if (motionOff() || !opening) return;
  drawerMotion = drawer.animate(
    [{opacity:0,transform:'translateY(8px)'},{opacity:1,transform:'none'}],
    {duration:150,easing:'ease-out'}
  );
}
function closeDrawer(restore = true) {
  if (drawerId == null) return;
  const trigger = drawerTrigger(), heldFocus = drawer.contains(document.activeElement);
  drawerModality(false);
  trigger?.setAttribute('aria-expanded','false');
  if (heldFocus) {
    if (restore) (trigger || $('#refresh')).focus({preventScroll:true});
    else document.activeElement.blur();
  }
  drawerId = null; drawerVersion++; drawerDrag = null;
  animateDrawer(trigger?.closest('.company-card'),false);
  drawer.classList.remove('open'); drawer.inert = true; drawer.setAttribute('aria-hidden','true');
  if (companyMap) { companyMap.remove(); companyMap = null; }
}
async function openCompany(id, trigger = $(`[data-open="${id}"]`)) {
  const item = rows.find(x => x.id === id); if (!item || !trigger) return;
  closeDrawer(false); drawerId = id; const version = ++drawerVersion, [label,state] = websiteState(item);
  const priority = fitLabel(item);
  const provenance = item.smart_category ? `<p class="muted">Смарт-подбор · ${esc(item.smart_category)}${item.smart_reason ? ' · '+esc(item.smart_reason) : ''}</p>` : '';
  const breakdown = (item.score_breakdown || []).map(({label,points}) =>
    `<li><span>${esc(label)}</span><strong>${points > 0 ? '+' : ''}${esc(points)}</strong></li>`
  ).join('');
  const catalogRating = item.rating == null ? '' : `<span class="badge">${icon('star')} ${esc(item.rating)} · отзывов: ${esc(item.reviews_count ?? '—')}</span>`;
  $('#company-details').innerHTML = `<h2>${esc(item.name)}</h2><p class="muted">${esc([item.city,item.category].filter(Boolean).join(' · '))}</p>
    <div class="detail-stats"><span id="detail-site-label" class="badge ${state}">${state === 'no-site' && !item.manual_website_status ? 'Сайт не указан' : label}${item.manual_website_status ? ' · вручную' : ''}</span><span class="badge" title="Приоритет: ${priority}">${priority} приоритет · ${fitScore(item) ?? '—'}/100</span>${catalogRating}</div>
    ${provenance}
    <section class="advice"><h3>Следующий шаг</h3><p>${esc(item.smart_next_action || item.next_action || 'Проверьте сведения в карточке компании.')}</p>
      ${breakdown ? `<details><summary>Из чего сложилась оценка</summary><ul>${breakdown}</ul></details>` : ''}
    </section>
    <div class="contacts">${contactButtons(item)}</div>
    <div class="drawer-actions">${favoriteButton(item)}
    <button class="button primary company-demo-action" data-demo-lead="${item.id}">${icon('panels-top-left')}Создать / открыть демо</button></div>
    ${view === 'relevant' && item.is_relevant ? `<label class="field site-label-field">Метка сайта<select id="manual-website-status"><option value="">Автоматически</option>${Object.entries(manualSiteLabels).map(([value,[text]]) => `<option value="${value}">${text}</option>`).join('')}</select><small>Метка только для отображения. Автопроверка: ${websiteState(item,false)[0]}</small></label>` : ''}
    <dl class="company-facts"><dt>Адрес</dt><dd>${esc(item.address || '—')}</dd><dt>Телефоны</dt><dd>${esc(item.phone || '—')}</dd><dt>Email</dt><dd>${esc(item.email || '—')}</dd><dt>Сайт</dt><dd>${link(item.website,item.website) || '—'}</dd><dt>Источник</dt><dd>${link(item.source_url,item.source) || '—'}</dd><dt>Описание</dt><dd>${esc(item.description || '—')}</dd><dt>Оценка</dt><dd>${esc(item.lead_reasons || '—')}</dd><dt>Анализ сайта</dt><dd>${esc(item.website_problems || '—')}<br>Сайт: ${esc(item.website_score ?? '—')}/100 · Страниц: ${esc(item.page_count ?? '—')} · Мобильная версия: ${item.mobile_friendly == null?'—':item.mobile_friendly?'да':'нет'} · HTTPS: ${item.https_enabled == null?'—':item.https_enabled?'да':'нет'}</dd><dt>Черновик обращения</dt><dd class="outreach-copy">${esc(item.outreach_message || 'Не подготовлен')}</dd></dl>
    ${item.outreach_message?`<button class="button secondary" data-copy="${esc(item.outreach_message)}">${icon('copy')}Скопировать обращение</button>`:''}<div id="company-map" hidden></div><div class="section-heading"><h3>Демо компании</h3></div><div id="company-demos"></div>`;
  $('#company-details h2').id = 'company-title';
  const siteEditor = $('#manual-website-status');
  if (siteEditor) {
    const setEditor = (editor, value, pending) => {
      editor.value = value || '';
      editor.setAttribute('aria-disabled', String(pending));
      editor.setAttribute('aria-busy', String(pending));
    };
    setEditor(siteEditor, pendingSiteLabels.has(id) ? pendingSiteLabels.get(id) : item.manual_website_status, pendingSiteLabels.has(id));
    siteEditor.onchange = async () => {
      if (pendingSiteLabels.has(id)) {
        siteEditor.value = pendingSiteLabels.get(id) || '';
        return;
      }
      const status = siteEditor.value || null;
      pendingSiteLabels.set(id, status);
      setEditor(siteEditor,status,true);
      try {
        await api(`/api/leads/${id}/website-label`, {status});
        item.manual_website_status = status;
        const displayed = rows.find(row => row.id === id);
        if (displayed) displayed.manual_website_status = status;
        if (drawerId === id) {
          const [label,state] = websiteState(item);
          const badge = $('#detail-site-label');
          badge.className = `badge ${state}`;
          badge.textContent = (state === 'no-site' && !status ? 'Сайт не указан' : label) + (status ? ' · вручную' : '');
        }
        await loadLeads();
      } catch (error) { toast(error.message,true); }
      finally {
        pendingSiteLabels.delete(id);
        const activeEditor = drawerId === id && $('#manual-website-status');
        if (activeEditor) setEditor(activeEditor,item.manual_website_status,false);
      }
    };
  }
  $('#company-details').scrollTop = 0;
  drawer.inert = false; drawer.setAttribute('aria-hidden','false');
  drawer.classList.add('open'); anchorDrawer(trigger.closest('.company-card'));
  animateDrawer(trigger.closest('.company-card'),true);
  trigger.setAttribute('aria-expanded','true'); $('#close-drawer').focus({preventScroll:true}); drawerModality(true); icons();
  try { const data = await api(`/api/demos?lead_id=${id}`); if (drawerVersion !== version) return; $('#company-demos').innerHTML = data.demos.map(d => `<button class="button secondary" data-demo-id="${d.id}">${esc(d.name)} · ${esc(styleName(d.style))}</button>`).join('') || '<p class="muted">Пока нет черновиков</p>'; } catch (e) { if (drawerVersion === version) toast(e.message,true); }
  let point; try { point = typeof item.coordinates === 'string' ? JSON.parse(item.coordinates) : item.coordinates; } catch { return; }
  const lat = Array.isArray(point) ? Number(point[1]) : Number(point?.lat), lon = Array.isArray(point) ? Number(point[0]) : Number(point?.lon);
  if (!Number.isFinite(lat) || !Number.isFinite(lon) || Math.abs(lat)>90 || Math.abs(lon)>180) return;
  const showMap = document.createElement('button');
  showMap.type = 'button'; showMap.className = 'button secondary'; showMap.textContent = 'Показать на карте';
  $('#company-map').before(showMap);
  showMap.onclick = async () => {
    showMap.disabled = true;
    try { await ensureLeaflet(); if (drawerVersion !== version) return; $('#company-map').hidden = false; companyMap = L.map('company-map').setView([lat,lon],15); tileLayer().addTo(companyMap); L.circleMarker([lat,lon],{radius:7,color:'#555555'}).addTo(companyMap); showMap.hidden = true; } catch {
      if (drawerVersion === version) { $('#company-map').hidden = true; showMap.disabled = false; toast('Карта недоступна. Попробуйте ещё раз.',true); }
    }
  };
}
$('#close-drawer').onclick = () => closeDrawer();
moveDrawer.onpointerdown = event => {
  if (drawerMobile.matches || event.button !== 0) return;
  drawerDrag = {id:event.pointerId, x:event.clientX-drawer.offsetLeft, y:event.clientY-drawer.offsetTop};
  moveDrawer.setPointerCapture(event.pointerId);
};
moveDrawer.onpointermove = event => {
  if (drawerDrag?.id === event.pointerId) placeDrawer(event.clientX-drawerDrag.x,event.clientY-drawerDrag.y);
};
moveDrawer.onlostpointercapture = () => { drawerDrag = null; };
moveDrawer.onkeydown = event => {
  const direction = {ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]}[event.key];
  if (!direction || drawerMobile.matches) return;
  event.preventDefault();
  placeDrawer(drawer.offsetLeft+direction[0]*24,drawer.offsetTop+direction[1]*24);
};
drawer.addEventListener('keydown', event => {
  if (event.key !== 'Tab' || !drawerMobile.matches) return;
  const focusable = [...drawer.querySelectorAll('a[href], button:not(:disabled), select:not(:disabled), [tabindex="0"]')].filter(node => node.getClientRects().length);
  const first = focusable[0], last = focusable.at(-1);
  if (event.shiftKey ? document.activeElement === first : document.activeElement === last) {
    event.preventDefault(); (event.shiftKey ? last : first)?.focus();
  }
});
drawerMobile.addEventListener('change', () => {
  if (drawerId == null) return;
  if (drawerMobile.matches && !drawer.contains(document.activeElement)) $('#close-drawer').focus({preventScroll:true});
  drawerModality(true);
});
window.addEventListener('resize', () => {
  if (drawerId == null || drawerMobile.matches) return;
  placeDrawer(parseFloat(drawer.style.left),parseFloat(drawer.style.top));
  companyMap?.invalidateSize();
});
document.addEventListener('click', event => {
  const card = event.target.closest('.company-card');
  const opener = event.target.closest('[data-open]') || (card && !event.target.closest('a,button,input,label') && card.querySelector('[data-open]'));
  if (opener) {
    const id = Number(opener.dataset.open);
    if (drawerId === id) closeDrawer(); else openCompany(id,opener);
    return;
  }
  if (drawerId != null && !drawer.contains(event.target)) closeDrawer();
  const button = event.target.closest('button'); if (!button) return;
  if (button.dataset.view) setView(button.dataset.view);
  if (button.dataset.copy !== undefined) copy(button.dataset.copy);
  if (button.dataset.heart) favorite(Number(button.dataset.heart),button);
  if (button.dataset.demoLead) openLeadDemo(Number(button.dataset.demoLead));
  if (button.dataset.demoId) openDemo(button.dataset.demoId);
  for (const kind of ['city','category']) if (button.hasAttribute(`data-remove-${kind}`)) { (kind === 'city'?cities:categories).splice(Number(button.getAttribute(`data-remove-${kind}`)),1); renderChips(); }
});
document.addEventListener('change', event => { if (event.target.dataset.pick) { const id = Number(event.target.dataset.pick); event.target.checked ? selections[view].add(id) : selections[view].delete(id); selectionState(); } });

let searchMap, areaLayer, searchArea = stored('lh-area',null);

const assetHashes = {
  'leaflet.js':'cxOPjt7s7Iz04uaHJceBmS+qpjv2JkIHNVcuOrM+YHwZOmJGBXI00mdUXEq65HTH',
  'leaflet.css':'sHL9NAb7lN7rfvG5lfHpm643Xkcjzp4jFvuavGOndn6pjVqS6ny56CAt3nsEVT4H',
  'leaflet.draw.css':'NZLkVuBRMEeB4VeZz27WwTRvlhec30biQ8Xx7zG7JJnkvEKRg5qi6BNbEXo9ydwv',
  'leaflet.draw.js':'JP5UPxIO2Tm2o79Fb0tGYMa44jkWar53aBoCbd8ah0+LcCDoohTIYr+zIXyfGIJN'
};
const mapAssets = new Map();
function loadAsset(tag,url) {
  if (mapAssets.has(url)) return mapAssets.get(url);
  const promise = new Promise((resolve,reject) => {
    const node = document.createElement(tag);
    const fail = () => {
      node.remove(); clearTimeout(timer); mapAssets.delete(url);
      reject(Error('Карта недоступна'));
    };
    const timer = setTimeout(fail,6000);
    node.crossOrigin = 'anonymous';
    node.referrerPolicy = 'no-referrer';
    node.integrity = 'sha384-' + assetHashes[url.split('/').at(-1)];
    node.onload = () => { clearTimeout(timer); resolve(); };
    node.onerror = fail;
    if (tag === 'link') { node.rel = 'stylesheet'; node.href = url; } else node.src = url;
    document.head.append(node);
  });
  mapAssets.set(url,promise); return promise;
}
function ensureLeaflet() {
  return Promise.all([loadAsset('link','/static/vendor/leaflet/leaflet.css'),loadAsset('script','/static/vendor/leaflet/leaflet.js')]);
}
function tileLayer() { return L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,referrerPolicy:'strict-origin-when-cross-origin',attribution:'&copy; <a href="https://www.openstreetmap.org/copyright" rel="noopener noreferrer">OpenStreetMap</a>'}); }
async function initSearchMap() {
  if (searchMap) { requestAnimationFrame(() => searchMap.invalidateSize()); return; }
  $('#area-status').textContent = 'Загрузка карты…';
  try {
    await ensureLeaflet(); await Promise.all([loadAsset('link','/static/vendor/leaflet/leaflet.draw.css'),loadAsset('script','/static/vendor/leaflet/leaflet.draw.js')]);
    L.drawLocal.draw.toolbar.buttons.polygon = 'Нарисовать область'; L.drawLocal.draw.toolbar.buttons.rectangle = 'Нарисовать прямоугольник';
    const centers = {'москва':[55.75,37.62], 'краснодар':[45.0355,38.9753], 'санкт-петербург':[59.94,30.32]};
    const center = centers[cities[0]?.toLowerCase()];
    searchMap = L.map('search-map').setView(center || [58,62],center ? 10 : 3);
    const tiles = tileLayer(), warning = $('#tile-warning');
    let tileFailures = 0, loaded = 0;
    tiles.on('tileerror', () => { tileFailures++; warning.hidden = loaded > 0 || tileFailures < 2; });
    tiles.on('tileload', () => { loaded++; warning.hidden = true; });
    tiles.addTo(searchMap);
    areaLayer = L.featureGroup().addTo(searchMap);
    searchMap.addControl(new L.Control.Draw({draw:{polygon:{allowIntersection:false,shapeOptions:{color:'#757575'}},rectangle:{shapeOptions:{color:'#006c68'}},polyline:false,circle:false,circlemarker:false,marker:false},edit:{featureGroup:areaLayer}}));
    const sync = () => { const first = areaLayer.getLayers()[0]; searchArea = first ? first.toGeoJSON().geometry : null; remember('lh-area',searchArea); $('#area-status').textContent = searchArea ? 'Область выбрана' : 'Область не выбрана'; };
    searchMap.on(L.Draw.Event.CREATED,event => { areaLayer.clearLayers(); areaLayer.addLayer(event.layer); sync(); }); searchMap.on('draw:edited draw:deleted',sync);
    if (searchArea?.type === 'Polygon') { const layer = L.geoJSON(searchArea); layer.eachLayer(x => areaLayer.addLayer(x)); searchMap.fitBounds(areaLayer.getBounds()); } sync();
  } catch (error) { $('#area-status').textContent = error.message + '. Поиск по городам доступен.'; }
}
$$('input[name=geo]').forEach(node => node.onchange = () => { const area = node.value === 'area' && node.checked; $('#city-controls').hidden = area; $('#area-controls').hidden = !area; if (area && searchMap) requestAnimationFrame(() => searchMap.invalidateSize()); });
$('#discovery').onchange = () => { const enabled = $('#discovery').checked; $('#category-controls').hidden = enabled; $('#category-input').disabled = enabled; };
const searchSide = $('#search-side');
$('#open-map').onclick = async () => {
  $('#map-wrap').hidden = false;
  $('#open-map').disabled = true;
  try { await initSearchMap(); }
  finally {
    $('#open-map').hidden = !!searchMap;
    $('#open-map').disabled = false;
    if (!searchMap) $('#map-wrap').hidden = true;
  }
};
$$('input[name=search-mode]').forEach(n=>n.onchange = () => { syncMode(); persistSearch(); });
function metricHTML(metrics) {
  return Object.entries(metrics || {}).map(([source,x]) => `<div class="metric-source"><strong>${source === '2gis'?'2ГИС':'Яндекс'}</strong><dl>${[['Карточек',x.cards_found],['Уникальных',x.unique_organizations],['Обработано',x.cards_processed],['Дублей',x.duplicates_skipped],['Блокировки выдачи',x.blocked_listing],['Блокировки карточек',x.blocked_card],['Из очереди',x.resume_attempted],['HTTP 429',x.http_429],['HTTP 403',x.http_403],['Ошибок',x.errors],['Тайм-аутов',x.timeouts],['Средняя карточка, с',x.avg_card_seconds],['Лидов/мин',x.leads_per_minute],['Выдача, с',x.listing_seconds],['Карточки, с',x.card_seconds]].map(([label,value]) => `<dt>${label}</dt><dd>${esc(Number(value || 0).toLocaleString('ru-RU',{maximumFractionDigits:2}))}</dd>`).join('')}</dl></div>`).join('');
}

let activeJob = '', submittingSearch = false, stopping = false, jobTimer, lastJobMode = 'smart';
const startLabel = () => isSmart() ? 'Подобрать категории' : 'Начать подбор';
function isSmart() { return $('input[name=search-mode]:checked').value === 'smart'; }
function syncMode() {
  const smart = isSmart();
  $('#manual-controls').hidden = smart;
  $('#mode-note').textContent = smart ? 'Предложим категории для поиска. Вы решаете, какие проверить.' : 'Выберите категории самостоятельно или ищите по разным услугам.';
  jobControls();
}
function jobControls() {
  $('#start-search').disabled = !!activeJob || submittingSearch;
  $('#start-search').innerHTML = esc(startLabel()) + icon('arrow-right');
  $('#smart-start').disabled = !!activeJob || submittingSearch || !$$('#smart-rows input:checked').length;
  $('#stop-search').hidden = !activeJob;
  $('#stop-search').disabled = stopping;
  $('#toggle-search').hidden = !!activeJob;
  $('#home').classList.toggle('running',!!activeJob);
  icons();
}
function showJob() {
  searchSide.hidden = true;
  $('#job-panel').hidden = false;
  $('.galaxy-legend').hidden = false;
  $('#job-results').onclick = () => setView(lastJobMode === 'smart' ? 'potential' : 'candidates');
}
$('#toggle-search').onclick = () => {
  const opener = $('#toggle-search');
  searchSide.hidden = false; $('#job-panel').hidden = true; $('.galaxy-legend').hidden = true;
  galaxy(0,0);
  if (document.activeElement === opener) $('#search-title').focus();
};
function flightMode(job) {
  lastJobMode = job.mode === 'smart' ? 'smart' : 'manual';
  showJob();
  $('#job-title').textContent = [job.current_city,job.current_category].filter(Boolean).join(' · ') || (lastJobMode === 'smart' ? 'Смарт-подбор' : 'Подбор компаний');
  const status = job.status === 'blocked' ? 'Карты ограничили доступ. Проверьте источник. ' + (job.message || '') : (job.message || 'Выполняется поиск');
  if ($('#job-status').textContent !== status) $('#job-status').textContent = status;
  const elapsed = job.started_at ? Math.max(0,Math.floor((Date.now()-new Date(job.started_at).getTime())/1000)) : 0;
  $('#job-time').textContent = `${Math.floor(elapsed/60)}:${String(elapsed%60).padStart(2,'0')}`;
  const reviewed = Number(job.run_reviewed || 0), eligible = Number(job.run_eligible || 0);
  $('#job-progress').innerHTML = [['Проверено',count(reviewed)],['Подходят',count(eligible)],['Сохранено',`${count(job.inserted)}/${job.target || '—'}`]].map(([k,v]) => `<span class="stat">${k}<b>${esc(v)}</b></span>`).join('');
  $('#metrics').innerHTML = metricHTML(job.metrics);
  $('#job-panel').dataset.state = job.status;
  galaxy(reviewed,eligible);
}
async function monitorJob(id) {
  clearTimeout(jobTimer); if (id !== activeJob) return;
  try {
    const job = await api('/api/jobs/' + encodeURIComponent(id)); if (id !== activeJob) return;
    flightMode(job);
    const terminal = ['done','blocked','cancelled','error'].includes(job.status);
    if (terminal) { activeJob = ''; stopping = false; jobControls(); }
    if (monitorJob.lastInserted !== job.inserted || terminal) {
      monitorJob.lastInserted = job.inserted;
      if (view === 'home' || view === 'demos') await loadStats();
      else if (page === 1 && !$('#lead-grid').contains(document.activeElement) && drawerId == null) await loadLeads();
      else await loadStats();
    }
    if (terminal) return;
  } catch (error) {
    $('#job-status').textContent = error.message + ' · повторяю проверку';
  }
  if (id === activeJob) jobTimer = setTimeout(() => monitorJob(id),1500);
}
function captureSearch() {
  const smart = isSmart();
  if ($('#city-input').value.trim()) addChip('city');
  if (!smart && $('#category-input').value.trim() && !$('#discovery').checked) addChip('category');
  const area = $('input[name=geo]:checked').value === 'area', discovery = !smart && $('#discovery').checked;
  if (area && !searchArea) throw Error('Нарисуйте область на карте');
  if (!area && !cities.length) throw Error('Добавьте населённый пункт');
  if (!smart && !discovery && !categories.length) throw Error('Добавьте категорию или включите разные категории услуг');
  return {smart,source:$('#source').value,cities:area?[]:[...cities],categories:smart||discovery?[]:[...categories],
    city:area?'':cities[0],niche:smart||discovery?'':categories[0],discovery,geo_mode:area?'area':'city',
    search_area:area?structuredClone(searchArea):null,limit:Number($('#limit').value),
    workers:Number($('#workers').value),normal_cards_only:$('#normal-cards').checked,visible:$('#visible').checked,search_filters:filters(true)};
}
async function launchSearch(payload) {
  const result = await api('/api/search',payload);
  activeJob = result.job_id;
  if (!activeJob) throw Error('Не получен номер запуска.');
  $('#smart-dialog').close();
  lastJobMode = payload.smart ? 'smart' : 'manual';
  // Keep the browser in the search tab even when results arrive.
  monitorJob.lastInserted = -1; jobControls(); showJob();
  $('#job-panel').removeAttribute('data-state');
  $('#job-title').textContent = lastJobMode === 'smart' ? 'Смарт-подбор' : 'Подбор компаний';
  $('#job-status').textContent = 'Запускаю поиск…'; $('#job-progress').replaceChildren(); $('#job-time').textContent = '';
  $('#metrics').replaceChildren(); galaxy(0,0);
  $('#job-title').focus({preventScroll:true}); window.scrollTo(0,0);
  monitorJob(activeJob);
}
const smartModal = $('#smart-dialog');
let approvedPayload = null;
async function smartPlan(payload) {
  const data = await api('/api/smart-plan',payload);
  if (!Array.isArray(data.plan) || !data.plan.length) throw Error('Нет предложений для этой зоны. Попробуйте вручную.');
  approvedPayload = payload;
  $('#smart-scope').textContent = (payload.geo_mode === 'area' ? 'Область на карте' : payload.cities.join(' · ')) + ' · ' + (payload.source === '2gis'?'2ГИС':'Яндекс Карты');
  $('#smart-evidence').textContent = data.evidence_label || 'Категории предложены по правилам, без оценки спроса.';
  $('#smart-rows').innerHTML = data.plan.map((row,index) => `
    <label class="plan-card">
      <input type="checkbox" checked value="${esc(row.query)}" aria-label="${esc(row.query)}">
      <span><b>${index+1}. ${esc(row.query)}</b>
      <span class="plan-reasons">${(row.reasons || []).map(reason=>`<small>${esc(reason)}</small>`).join('')}</span></span>
      <span class="plan-score" title="Оценка применимости категории по правилам">${esc(row.score)}<small>/100</small></span>
    </label>`).join('');
  $('#smart-error').hidden = true;
  smartModal.showModal();
}
$('#smart-rows').onchange = jobControls;
$('#smart-close').onclick = () => smartModal.close();
$('#smart-start').onclick = async () => {
  if (!approvedPayload || activeJob || submittingSearch) return;
  const entries = $$('#smart-rows input:checked').map(node=>node.value);
  if (!entries.length) return;
  submittingSearch = true; jobControls(); $('#smart-error').hidden = true;
  try { await launchSearch({...approvedPayload,smart_categories:entries}); }
  catch (error) { $('#smart-error').textContent = error.message; $('#smart-error').hidden = false; }
  finally { submittingSearch = false; jobControls(); }
};
$('#search-form').onsubmit = async event => {
  event.preventDefault(); if (activeJob || submittingSearch) return;
  submittingSearch = true; jobControls();
  try {
    const payload = captureSearch();
    await (payload.smart ? smartPlan(payload) : launchSearch(payload));
  } catch (error) { toast(error.message,true); }
  finally { submittingSearch = false; jobControls(); }
};
$('#stop-search').onclick = async () => {
  if (!activeJob || stopping) return;
  stopping = true; jobControls();
  try { await api(`/api/jobs/${encodeURIComponent(activeJob)}/cancel`,{});
    if (activeJob) $('#job-status').textContent = 'Остановка запрошена';
  } catch(error) { stopping = false; jobControls(); toast(error.message,true); }
};
async function restoreJob() {
  try {
    const result = await api('/api/jobs/active');
    if (result.job_id) { activeJob = result.job_id; jobControls(); showJob(); monitorJob(activeJob); }
  } catch(error) { toast(error.message,true); }
}
function styleName(style) { return {beauty:'Бьюти и локальные услуги',construction:'Ремонт и строительство',business:'Малый бизнес'}[style] || style; }
let demo = null, demoBusy = false, publicationTimer;
const contactNames = {phone:'Телефон',email:'Email',website:'Сайт',telegram:'Telegram',whatsapp:'WhatsApp',viber:'Viber',max:'Max',vk:'VK'};
function demoError(error) { const fields = error?.data?.errors || error?.errors || []; $('#demo-errors').textContent = [error?.message || '',...fields.map(x => `${x.field}: ${x.message}`)].filter(Boolean).join('\n'); }
async function demoAction(callback) { if (demoBusy) return; demoBusy = true; $('#demo-errors').textContent = ''; const controls = $$('.demo-editor button,.demo-editor input,.demo-editor textarea,.demo-editor select,.demo-steps button'); controls.forEach(n => n.disabled = true); try { await callback(); } catch (error) { demoError(error); } finally { demoBusy = false; $$('.demo-editor button,.demo-editor input,.demo-editor textarea,.demo-editor select,.demo-steps button').forEach(n => n.disabled = false); if (demo) refreshPublication(); } }
function setDemoStep(step) { $$('[data-step-panel]').forEach(n => n.hidden = n.dataset.stepPanel !== step); $$('[data-step]').forEach(n => n.classList.toggle('active',n.dataset.step === step)); if (step === 'import') loadPrompt(); if (step === 'publish') refreshPublication(); }
$$('[data-step]').forEach(n => n.onclick = () => setDemoStep(n.dataset.step));
function renderDemo() {
  const d = demo.document;
  $('#demo-title').textContent = demo.name; $('#draft-state').textContent = `Локальный черновик · версия ${demo.revision}`;
  $('#demo-style').value = d.style; $('#demo-notes').value = demo.notes || ''; $('#hero-title').value = d.hero.title; $('#hero-subtitle').value = d.hero.subtitle; $('#company-description').value = d.company.description; $('#demo-services').value = JSON.stringify(d.services,null,2); $('#demo-accent').value = d.appearance.accent; $('#demo-document').value = JSON.stringify(d,null,2); $('#demo-import').value = demo.raw_import || '';
  $('#manual-contacts').innerHTML = Object.entries(contactNames).map(([key,label]) => `<label class="field">${label}<input data-manual-contact="${key}" value="${esc(d.contacts[key] || '')}"></label>`).join('');
  const options = demo.assets.map(a => `<option value="${esc(a.path)}">${esc(a.filename)}</option>`).join('');
  $('#hero-image').innerHTML = '<option value="">Без фото</option>' + options; $('#hero-image').value = d.hero.image || '';
  $('#logo-image').innerHTML = '<option value="">Без логотипа</option>' + options; $('#logo-image').value = d.appearance.logo || '';
  $('#demo-assets').innerHTML = demo.assets.map(a => `<figure><img src="${esc(a.url)}" alt="${esc(a.filename)}"><figcaption>${esc(a.filename)}</figcaption></figure>`).join('');
  $('#download-demo').href = demo.export_url; $('#open-preview').href = demo.preview_url; $('#demo-iframe').src = demo.preview_url + '?v=' + demo.revision;
  if (demo.errors?.length) demoError({errors:demo.errors}); icons();
}
async function openDemo(id) {
  if (demoBusy) return; demoBusy = true; demo = null; publishingStatus = null; clearTimeout(publicationTimer);
  $('#public-link').hidden = true; $('#public-url').textContent = ''; $('#public-url').removeAttribute('href');
  $('#publication-status').textContent = 'Проверка публикации…'; $('#publication-error').textContent = '';
  $('#publish-demo').disabled = true; $('#unpublish-demo').disabled = true;
  try { demo = (await api('/api/demos/' + id)).demo; renderDemo(); closeDrawer(); if (!$('#demo-dialog').open) $('#demo-dialog').showModal(); setDemoStep('prepare'); refreshPublication(); }
  catch (error) { toast(error.message,true); } finally { demoBusy = false; }
}
async function openLeadDemo(id) {
  if (demoBusy) return; demoBusy = true; let chosen;
  try { const data = await api('/api/demos?lead_id=' + id); chosen = data.demos[0] || (await api('/api/demos',{lead_id:id,style:'business'})).demo; }
  catch (error) { toast(error.message,true); } finally { demoBusy = false; } if (chosen) openDemo(chosen.id);
}
$('#close-demo').onclick = () => { if (demoBusy && !confirm('Операция ещё выполняется. Закрыть окно?')) return; $('#demo-dialog').close(); clearTimeout(publicationTimer); };
$('#demo-dialog').addEventListener('close',() => { clearTimeout(publicationTimer); if (view === 'demos') loadDemos(); });
async function loadPrompt() { if (!demo || demoBusy) return; await demoAction(async () => { await persistMaterials(); const raw = $('#demo-import').value; renderDemo(); $('#demo-import').value = raw; $('#demo-prompt').value = (await api(`/api/demos/${demo.id}/prompt`)).prompt; }); }
$('#copy-prompt').onclick = () => copy($('#demo-prompt').value);
async function persistMaterials() {
  const document = structuredClone(demo.document), style = $('#demo-style').value;
  if (document.style !== style) { document.style = style; document.appearance.accent = {business:'#087f73',beauty:'#b52d64',construction:'#c2ef38'}[style]; document.appearance.typography = style === 'beauty'?'serif':'sans'; }
  document.hero.image = $('#hero-image').value || null; document.appearance.logo = $('#logo-image').value || null;
  const notes = $('#demo-notes').value;
  if (JSON.stringify(document) !== JSON.stringify(demo.document) || notes !== (demo.notes || '')) demo = (await api(`/api/demos/${demo.id}`,{document,notes,revision:demo.revision})).demo;
}
$('#save-materials').onclick = () => demoAction(async () => { await persistMaterials(); renderDemo(); toast('Материалы сохранены'); });
$('#demo-upload').onchange = () => demoAction(async () => {
  const file = $('#demo-upload').files[0]; if (!file) return;
  if (file.size > 5*1024*1024) throw Error('Максимальный размер изображения — 5 МиБ');
  await persistMaterials();
  const content = await new Promise((resolve,reject) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result).split(',')[1]); reader.onerror = () => reject(Error('Не удалось прочитать изображение')); reader.readAsDataURL(file); });
  demo = (await api(`/api/demos/${demo.id}/assets`,{filename:file.name,content_base64:content})).demo; renderDemo(); $('#demo-upload').value = ''; toast('Изображение загружено');
});
$('#import-json').onclick = () => demoAction(async () => {
  const text = $('#demo-import').value;
  try { const data = await api(`/api/demos/${demo.id}/import`,{text,revision:demo.revision}); demo = data.demo; renderDemo(); setDemoStep('edit'); toast('JSON применён'); }
  catch (error) { if (error.data?.demo) { demo = error.data.demo; renderDemo(); $('#demo-import').value = text; } throw error; }
});
$('#save-demo').onclick = () => demoAction(async () => {
  const document = structuredClone(demo.document); document.hero.title = $('#hero-title').value; document.hero.subtitle = $('#hero-subtitle').value; document.company.description = $('#company-description').value; document.appearance.accent = $('#demo-accent').value;
  try { document.services = JSON.parse($('#demo-services').value); } catch { throw Error('Услуги: некорректный JSON'); }
  const manual_contacts = Object.fromEntries($$('[data-manual-contact]').map(n => [n.dataset.manualContact,n.value.trim() || null]));
  demo = (await api(`/api/demos/${demo.id}`,{document,manual_contacts,revision:demo.revision})).demo; renderDemo(); toast('Черновик сохранён');
});
$('#apply-document').onclick = () => demoAction(async () => { let document; try { document = JSON.parse($('#demo-document').value); } catch { throw Error('Документ: некорректный JSON'); } demo = (await api(`/api/demos/${demo.id}`,{document,revision:demo.revision})).demo; renderDemo(); toast('Документ сохранён; контакты сохранены отдельно'); });
function syncPreview() {
  const box = $('#preview-frame'), frame = $('#demo-iframe'); if (!box.clientWidth) return;
  const width = box.classList.contains('mobile') ? 390 : 1280, scale = Math.min(1,box.clientWidth / width);
  frame.style.width = width + 'px'; frame.style.maxWidth = 'none'; frame.style.height = (box.clientHeight / scale) + 'px'; frame.style.transformOrigin = 'top left'; frame.style.transform = `scale(${scale})`;
}
new ResizeObserver(syncPreview).observe($('#preview-frame'));
$('#preview-desktop').onclick = () => { $('#preview-frame').classList.remove('mobile'); $('#preview-desktop').classList.add('active'); $('#preview-mobile').classList.remove('active'); syncPreview(); };
$('#preview-mobile').onclick = () => { $('#preview-frame').classList.add('mobile'); $('#preview-mobile').classList.add('active'); $('#preview-desktop').classList.remove('active'); syncPreview(); };
async function loadDemos() {
  try {
    const data = await api('/api/demos'), grid = $('#demo-grid');
    const focused = grid.contains(document.activeElement) && document.activeElement.dataset.demoId;
    grid.innerHTML = data.demos.map(d => `<article class="lead-card"><span class="badge">${esc(styleName(d.style))}</span><h3>${esc(d.name)}</h3><p class="muted">Черновик · версия ${d.revision}</p><p class="muted">${esc(new Date(d.updated_at).toLocaleString('ru-RU'))}</p><button class="button secondary" data-demo-id="${d.id}">${icon('pencil')}Открыть демо</button></article>`).join('') || '<div class="empty">Пока нет демо-сайтов. Выберите компанию в подборе.</div>';
    icons();
    if (focused) (grid.querySelector(`[data-demo-id="${CSS.escape(focused)}"]`) || $('#refresh-demos')).focus({preventScroll:true});
  } catch (error) { toast(error.message,true); }
}
$('#refresh-demos').onclick = loadDemos;
let publishingStatus;
async function refreshPublication() {
  clearTimeout(publicationTimer); if (!demo || !$('#demo-dialog').open) return; const id = demo.id;
  try {
    const result = await api(`/api/demos/${id}/publication`); if (demo?.id !== id || !$('#demo-dialog').open) return;
    const p = result.publication; publishingStatus = p;
    const labels = {draft:'Не опубликовано',queued:'Публикация в очереди',publishing:'Публикация и проверка Pages…',published:'Публичная версия подтверждена',unpublishing:'Снятие и проверка недоступности…',unpublished:'Снято с публикации',error:'Операция не завершена'};
    const changed = p.published_draft_version && p.published_draft_version !== String(demo.revision);
    $('#publication-status').textContent = (labels[p.status] || p.status) + (changed?' · есть локальные изменения':''); $('#publication-error').textContent = p.error || '';
    const busy = ['queued','publishing','unpublishing'].includes(p.status), publicURL = p.published_version ? webURL(p.url) : '';
    $('#public-link').hidden = !publicURL; $('#public-url').textContent = publicURL; if (publicURL) $('#public-url').href = publicURL; else $('#public-url').removeAttribute('href');
    $('#publish-demo').disabled = busy || demoBusy; $('#publish-demo').innerHTML = icon('upload') + (p.published_version?'Обновить':'Опубликовать'); $('#unpublish-demo').disabled = busy || !p.published_version || demoBusy; icons();
    if (busy) publicationTimer = setTimeout(refreshPublication,2000);
  } catch (error) { $('#publication-error').textContent = error.message; }
}
$('#publish-demo').onclick = () => demoAction(async () => { if (!confirm('Опубликовать сохранённую версию демо в публичном репозитории GitHub?')) return; await api(`/api/demos/${demo.id}/publish`,{}); await refreshPublication(); });
$('#unpublish-demo').onclick = () => demoAction(async () => { if (!confirm('Снять это демо с публикации? Локальный черновик сохранится.')) return; await api(`/api/demos/${demo.id}/unpublish`,{}); await refreshPublication(); });
$('#copy-public').onclick = () => { if (publishingStatus?.published_version && webURL(publishingStatus.url)) copy(publishingStatus.url); };
async function openSettings() { $('#settings-dialog').showModal(); $('#settings-status').textContent = 'Проверка локального подключения…'; try { const data = await api('/api/publishing/settings'); $('#github-owner').value = data.owner || ''; $('#github-repo').value = data.repo || ''; $('#github-branch').value = data.branch || 'main'; $('#github-dedicated').checked = !!data.dedicated_repository; $('#github-enable').checked = !!data.enable_pages; $('#settings-status').textContent = data.connected ? 'Подключение настроено. Публикация запускается отдельно.' : data.auth_available ? 'Выберите отдельный репозиторий только для демо.' : data.auth_instructions; } catch (error) { $('#settings-status').textContent = error.message; } }
$('#open-settings').onclick = openSettings; $('#demo-settings').onclick = openSettings; $('#close-settings').onclick = () => $('#settings-dialog').close();
$('#publishing-form').onsubmit = async event => { event.preventDefault(); const button = event.target.querySelector('button'); if (button.disabled) return; button.disabled = true; $('#settings-status').textContent = 'Проверяю доступ и содержимое репозитория…'; try { await api('/api/publishing/settings',{owner:$('#github-owner').value.trim(),repo:$('#github-repo').value.trim(),branch:$('#github-branch').value.trim(),dedicated_repository:$('#github-dedicated').checked,enable_pages:$('#github-enable').checked}); $('#settings-status').textContent = 'Настройки проверены и сохранены. Ничего не опубликовано.'; } catch (error) { $('#settings-status').textContent = error.message; } finally { button.disabled = false; } };
document.addEventListener('keydown',event => { if (event.key === 'Escape' && !document.querySelector('dialog[open]')) closeDrawer(); });
async function init() {
  for (const id of ['source','limit','workers','normal-cards','visible','discovery']) { const node = document.getElementById(id); if (settings[id] != null) { if (node.type === 'checkbox') node.checked = !!settings[id]; else node.value = settings[id]; } node.addEventListener('change',persistSearch); }
  if (settings.mode === 'manual') $('input[name=search-mode][value=manual]').checked = true;
  syncMode();
  if (settings.geo === 'area') $('input[name=geo][value=area]').checked = true;
  $$('input[name=geo]').forEach(n => n.addEventListener('change',persistSearch));
  $('#discovery').dispatchEvent(new Event('change')); $('input[name=geo]:checked').dispatchEvent(new Event('change'));
  icons();
  try { const data = await api('/api/options');
    if (!cities.length && !Array.isArray(settings.cities)) {
      cities = [data.default_city || data.cities?.[0]].filter(Boolean);
    }
    $('#city-presets').innerHTML = (data.cities || []).map(x => `<option value="${esc(x)}"></option>`).join(''); $('#category-presets').innerHTML = (data.categories || []).map(x => `<option value="${esc(x)}"></option>`).join(''); $('#saved-city').innerHTML = '<option value="">Все города</option>' + (data.lead_cities || []).map(x => `<option>${esc(x)}</option>`).join(''); if ((data.lead_cities || []).includes(savedFilters['saved-city'])) $('#saved-city').value = savedFilters['saved-city']; } catch (error) { toast(error.message,true); }
  renderChips(); saveFilters(); $('#home').hidden = false;
  try { await loadStats(); document.body.dataset.ready = 'true'; }
  catch(error) { toast(error.message,true); }
  restoreJob();
}

init();




