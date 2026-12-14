"""Public DOM probes. No private endpoints, response interception or map APIs."""

# A script URL, robots meta tag or a company advertising diagnostics isn't a
# challenge. Only a challenge page, visible challenge UI or denial text is.
ACCESS_BLOCKED = r"""() => {
 if(/\/(?:showcaptcha|captcha|checkcaptcha|challenge)(?:\/|$)/i.test(location.pathname))return true;
 const visible=n=>!!(n.getClientRects().length&&getComputedStyle(n).visibility!=='hidden');
 const gates='iframe[src*="captcha" i],form[action*="captcha" i],[id="captcha"],[class~="CheckboxCaptcha"],[data-testid*="captcha" i]';
 if(Array.from(document.querySelectorAll(gates)).some(visible))return true;
 const text=[document.title, document.body?.innerText?.slice(0,1800),
  ...Array.from(document.querySelectorAll('h1,[role="alert"],[role="dialog"]')).filter(visible).map(n=>n.innerText)
 ].join('\n');
 return /(?:^|\n)\s*(?:captcha|капча|(?:вы|я) не робот|проверка безопасности|are you (?:a robot|human))(?=[\s.!:?]|$)/i.test(text)
  || /access denied|verify (?:that )?you(?: are|'re) human|доступ (?:к (?:данному )?сайту )?(?:временно )?(?:ограничен|запрещ[её]н)|подтвердите,?\s*что вы (?:не робот|человек)|введите (?:код|символы) с картинки|необычно много запросов|запросы,? поступившие с вашего ip/i.test(text);
}"""

PROBE = r"""({source, scroll=false, target_top=null, summary=false}) => {
 const profiles = {
  '2gis': {links:'a[href*="/firm/"]', roots:'[data-testid="search-results"],[role="feed"],[class*="search-list"],[class*="searchResults"]'},
  yandex: {links:'a[href*="/org/"]', roots:'.search-list-view,.search-list-view__list,.scroll__container,[role="feed"],[data-testid="search-results"]'}
 };
 const profile=profiles[source];
 const visible=n=>!!(n && n.getClientRects().length && getComputedStyle(n).visibility!=='hidden');
 const identity=href=>{try{const url=new URL(href,location.href),p=url.pathname;
  const host=source==='2gis'?/(^|\.)2gis\.(ru|com|by|kz|kg|uz|ae)$/:/(^|\.)yandex\.(ru|com|by|kz|uz)$/;
  if(!host.test(url.hostname)||url.protocol!=='https:'||url.username||url.password||url.port)return null;
  const m=source==='2gis'?p.match(/\/(firm)\/(\d+)(?:\/|$)/):p.match(/\/org\/(?:[^/]+\/)?(\d+)(?:\/|$)/);
  return m?(source==='2gis'?m[1]+':'+m[2]:'org:'+m[1]):null}catch{return null}};
 const anchors=n=>Array.from(n.querySelectorAll(profile.links)).filter(a=>identity(a.href)&&visible(a));
 const candidates=new Set(document.querySelectorAll(profile.roots));
 for(const a of anchors(document)){
  // Static, short lists have no overflow. Don't fall back to links in the whole document.
  const list=a.closest('[role="list"],ul,ol');
  if(list&&!list.closest('nav,footer,[role="navigation"]'))candidates.add(list);
  for(let p=a.parentElement,d=0;p&&p!==document.body&&d<14;p=p.parentElement,d++){
   if(/auto|scroll|overlay/.test(getComputedStyle(p).overflowY)&&p.clientHeight>40)candidates.add(p);
  }
 }
 let root=null,best=-1;
 for(const p of candidates){
  if(!visible(p)||p===document.body||p===document.documentElement)continue;
  const count=new Set(anchors(p).map(a=>identity(a.href))).size;
  const semantic=p.matches(profile.roots);
  if(!count&&!semantic)continue;
  const scrollable=/auto|scroll|overlay/.test(getComputedStyle(p).overflowY)&&p.clientHeight>40;
  // A map may also have an empty scrolling sidebar. Never rank it above real results.
  const score=(count?100000:0)+(scrollable?10000:0)+(semantic?500:0)+Math.min(count,300)*10;
  if(score>best){best=score;root=p}
 }
 if(!root)return {root_found:false,cards:[],ids:[],loading:false,end:false,error:null,at_bottom:false};
 const cards=[],seen=new Set();
 for(const a of anchors(root)){
  const id=identity(a.href);if(seen.has(id))continue;seen.add(id);
  if(summary||scroll)continue;
  // A list-level "search-results" test id must not share one ad badge across rows.
  let row=a.closest(source==='yandex'?'.search-business-snippet-view,[role="article"]':'[role="article"],.result-card');
  if(row===root||!root.contains(row))row=null;
  if(!row){let p=a.parentElement;for(let d=0;p&&p!==root&&d<6;d++,p=p.parentElement){
    const ids=new Set(anchors(p).map(n=>identity(n.href)));if(ids.size>1)break;row=p;
  }}
  row=row||a;
  const badges=[row,...row.querySelectorAll('[aria-label],[title],[data-testid],[class*="crown"],[class*="promo"],[class*="advert"]')]
   .map(n=>[n.getAttribute('aria-label'),n.title,n.getAttribute('data-testid'),n.className].join(' ')).join(' ');
  const promoted=/лидер|премиум|реклама|продвиж|advert|promotion|sponsored|crown/i.test(badges)
   || /(?:^|\n)\s*(?:реклама|спонсор|продвижение|платное размещение)(?:\s*[\n·•]|$)/i.test(row.innerText||'');
  cards.push({href:a.href,id,promoted});
 }
 const visibleText=selector=>Array.from(root.querySelectorAll(selector)).filter(visible).map(n=>n.innerText||n.textContent||'').join(' ');
 const errorText=visibleText('[role="alert"],[data-testid*="error"],.search-list-view__error');
 const endText=visibleText('[role="status"],[data-testid*="end"],.search-list-view__empty,.search-list-view__nothing-found')
  +' '+(!seen.size?(root.innerText||'').slice(0,300):'');
 const loading=Array.from(root.querySelectorAll('[aria-busy="true"],[role="progressbar"],[data-testid*="loader"],[class*="loading"],[class*="loader"]')).some(visible)||root.getAttribute('aria-busy')==='true';
 const top=root.scrollTop,height=root.scrollHeight,viewport=root.clientHeight;
 if(scroll)root.scrollTop=target_top===null?top+Math.max(viewport*.9,240):Math.min(target_top,height-viewport);
 return {root_found:true,cards,ids:Array.from(seen),loading,
  end:!loading&&/больше (ничего|нет)|конец (списка|выдачи)|ничего не (?:найдено|нашлось|нашли)|организации не найдены|вы посмотрели все/i.test(endText),
  error:/ошиб|не удалось|соединени|повторить|попробуйте/i.test(errorText)?errorText.slice(0,240):null,
  at_bottom:top+viewport>=height-5,scroll_top:root.scrollTop,scroll_height:height,viewport,
  moved:Math.abs(root.scrollTop-top)>1};
}"""

GROWTH = r"""args => {
 if((""" + ACCESS_BLOCKED + r""")())return true;
 const state=(""" + PROBE + r""")({source:args.source,summary:true});
 return state.end || state.error || state.ids.some(id=>!args.known.includes(id));
}"""

LIST_READY = r"""args => {
 if((""" + ACCESS_BLOCKED + r""")())return true;
 const state=(""" + PROBE + r""")({source:args.source,summary:true});
 return state.root_found && !!(state.ids.length || state.end || state.error);
}"""

# Optional public viewport-only filter. Unlike the scroll wait, a legitimate
# filter update can remove some rows without adding any.
LIST_CHANGED = r"""args => {
 if((""" + ACCESS_BLOCKED + r""")())return true;
 const state=(""" + PROBE + r""")({source:args.source,summary:true});
 return state.end || state.error || (!state.loading && state.ids.join(',') !== args.ids.join(','));
}"""

CARD_READY = r"""() => {
 const title=document.querySelector('h1');
 if(!title||!title.textContent.trim())return false;
 for(let p=title.parentElement;p&&p!==document.body;p=p.parentElement){
  if(p.querySelector('a[href*="/geo/"],[itemprop="address"],.business-contacts-view__address,[data-testid*="address"],[itemprop="geo"][itemtype$="/GeoCoordinates"],[itemprop="geo"][itemtype$=":GeoCoordinates"]'))return true;
  if(p.querySelectorAll('h1').length===1&&p.innerText.length<10000&&p.querySelector('a[href^="tel:"],a[href^="mailto:"]'))return true;
 }
 if(document.head?.querySelector('link[rel~="canonical"],meta[property="og:url"]')
    &&document.head.querySelector('meta[property="place:location:latitude"],meta[property="business:contact_data:latitude"]')
    &&document.head.querySelector('meta[property="place:location:longitude"],meta[property="business:contact_data:longitude"]'))return true;
 const expected=title.textContent.trim().toLowerCase();
 return Array.from(document.querySelectorAll('script[type="application/ld+json"]')).some(n=>{
  try{const scan=v=>Array.isArray(v)?v.some(scan):v&&typeof v==='object'&&((String(v.name||'').trim().toLowerCase().startsWith(expected)&&(v.address||v.telephone||v.geo))||scan(v['@graph'])||scan(v.mainEntity));return !!scan(JSON.parse(n.textContent))}catch{return false}
 });
}"""
