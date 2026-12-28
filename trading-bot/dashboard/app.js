'use strict';
const $ = id => document.getElementById(id);
const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const money = (value, currency='USD') => value == null ? '—' : new Intl.NumberFormat('en-US',{style:'currency',currency,maximumFractionDigits:2}).format(value);
const percent = value => value == null ? '—' : `${value > 0 ? '+' : ''}${(value*100).toFixed(2)}%`;
const time = value => value ? new Date(value).toLocaleString([], {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}) : '—';
const signal = value => `<span class="pill ${{BUY:'buy',SELL:'sell',HOLD:'hold',WAIT:'hold',BULLISH:'buy',BEARISH:'sell',NEUTRAL:'hold'}[value] || ''}">${escape(value)}</span>`;
let state, timer, refreshSerial=0;
function toast(message) { $('toast').textContent=message; $('toast').hidden=false; clearTimeout(timer); timer=setTimeout(()=>$('toast').hidden=true,6500); }
function drawChart(items) {
  if(items.length<2) { $('chart').textContent='Collecting account snapshots. No simulated returns are displayed.'; return; }
  const points=[...items].reverse().map(x=>Number(x.equity));
  const lo=Math.min(...points), hi=Math.max(...points), range=hi-lo || Math.max(1,hi*.001);
  const path=points.map((v,i)=>`${i?'L':'M'}${(i/(points.length-1)*650+60).toFixed(1)},${(145-(v-lo)/range*110).toFixed(1)}`).join(' ');
  $('chart').innerHTML=`<svg viewBox="0 0 730 180" role="img" aria-label="Observed account equity over time"><line class="chart-grid" x1="60" x2="715" y1="35" y2="35"/><line class="chart-grid" x1="60" x2="715" y1="145" y2="145"/><text x="0" y="39">${escape(money(hi))}</text><text x="0" y="149">${escape(money(lo))}</text><path class="chart-line" d="${path}"/></svg>`;
}
const BOT_TEXT={trend:'Hält den S&P 500 und den Nasdaq 100, solange sie über ihrem 200-Tage-Schnitt liegen, sonst Bargeld. Dieselbe Regel läuft auf Trading 212.',daily:'Schätzt den Kurs jeder Aktie in fünf Handelstagen und kauft die, die besser laufen sollen als der Markt. Dasselbe Modell läuft auf Trading 212.',loop:'Tageskerzen: wählt pro Aktie die beste grüne aktive Version nach Rendite, dann Drawdown.',scalp:'Viele kurze Trades den ganzen Tag auf liquiden Aktien; kauft nur, was im Morgen-Test nach Kosten Gewinn gemacht hat.'};
const BOT_NAMES={trend:'Trend-Bot',daily:'Prediction-Bot',loop:'Trading-Loop',scalp:'Scalper'};
const BOT_SECTION={trend:'trend',daily:'prediction',loop:'loop',scalp:'scalper'};
const allocBots=()=>(state?.strategies||[]).map(st=>st.id).filter(id=>id in BOT_NAMES);
const pct = value => value == null ? '—' : `${value > 0 ? '+' : ''}${Number(value).toFixed(1)} %`;
let allocDirty=false;
function traderCards(s) {
  const bots=(s.strategies||[]).map(st=>`<article class="panel trader-card"><div class="top section-title"><span class="number">${escape(st.name.toUpperCase())}</span><span class="pill">${st.halt?'DRAWDOWN-STOPP':st.entries_enabled?'EINSTIEGE AN':'PAUSIERT'}</span></div><span class="amount">${money(st.capital_ceiling)}</span><span class="small muted">Gewichtung ${st.weight ?? '—'} · ${Math.round(st.capital_fraction*100)} % vom Bot-Budget · investiert höchstens ${money(st.gross_ceiling)}</span><p class="small muted">${escape(BOT_TEXT[st.id]||'')}</p>${st.cooldown?.active?`<p class="small sell">${escape(st.cooldown.reason)}</p>`:st.cooldown?.losses?`<p class="small muted">${st.cooldown.losses} Verlust-Trade(s) in Folge (Pause ab ${st.cooldown.limit})</p>`:''}<span class="small muted ${st.engine.status==='error'?'sell':''}">${escape(st.engine.status==='error'?'Fehler: '+(st.engine.message||''):st.engine.status)}</span><div class="strategy-actions"><a class="button" href="#${BOT_SECTION[st.id]}">Ansehen</a><button data-strategy="${escape(st.id)}" data-action="${st.entries_enabled?'pause':'resume'}" ${!s.configured?'disabled':''}>${st.entries_enabled?'Einstiege pausieren':'Einstiege einschalten'}</button></div></article>`);
  $('strategy-cards').innerHTML=bots.join('');
}
function allocationValues() {
  return {capital_fraction:Number($('alloc-fraction').value)/100, capital_cap:Number($('alloc-cap').value||0),
    weights:Object.fromEntries(allocBots().map(bot=>[bot,Number($('alloc-'+bot).value)])), trend_filter:$('trend-filter').checked,
    sizing:{position_fraction:Number($('size-position').value), gross_fraction:Number($('size-gross').value),
      risk_per_trade:Number($('size-risk').value), heat:Number($('size-heat').value), quality_scaling:$('size-quality').checked}};
}
const pct100=v=>Math.round(Number(v||0)*1000)/10;
function regimeText(r,label){
  if(!r) return `${label}: Marktlage noch nicht berechnet (keine Einschränkung)`;
  return `${label}: Marktlage ${r.name} → ${Math.round(r.ceiling*100)} % von „Höchstens investiert“ nutzbar · ${(r.reasons||[]).join(' · ')} · ${time(r.at)}`;
}
function fillAllocation(a) {
  $('alloc-fraction').value=Math.round(a.capital_fraction*100); $('alloc-cap').value=a.capital_cap||0;
  for(const label of document.querySelectorAll('#allocation-form [data-bot]')) label.hidden=!allocBots().includes(label.dataset.bot);
  for(const bot of allocBots()) $('alloc-'+bot).value=a.weights[bot]??0;
  $('trend-filter').checked=a.trend_filter!==false;
  const z=a.sizing||{};
  $('size-position').value=pct100(z.position_fraction); $('size-gross').value=pct100(z.gross_fraction);
  $('size-risk').value=pct100(z.risk_per_trade); $('size-heat').value=pct100(z.heat); $('size-quality').checked=z.quality_scaling!==false;
  allocDirty=false;
}
function allocationPreview() {
  const a=state?.allocation; if(!a) return;
  const v=allocationValues(), equity=Number(state.account?.equity||0), total=Object.values(v.weights).reduce((x,y)=>x+y,0);
  let budget=equity*v.capital_fraction; if(v.capital_cap) budget=Math.min(budget,v.capital_cap);
  for(const bot of allocBots()) $('out-'+bot).textContent=`${v.weights[bot]} → ${total?Math.round(v.weights[bot]/total*100):0} %`;
  const z=v.sizing, share=bot=>total?budget*v.weights[bot]/total:0;
  $('allocation-preview').innerHTML=[['Bot-Budget',money(budget)],...allocBots().map(bot=>[BOT_NAMES[bot],`${money(share(bot))} · ${bot==='trend'?'je Index':'pro Aktie'} bis ${money(share(bot)*(bot==='trend'?.49:z.position_fraction/100))}`])].map(([k,x])=>`<div><span>${k}</span><strong>${escape(x)}</strong></div>`).join('');
  $('allocation-note').textContent=`Der Trend-Bot investiert seinen ganzen Anteil, je zur Hälfte pro Index. Jeder andere Bot investiert höchstens ${z.gross_fraction} % seines Anteils gleichzeitig und höchstens ${z.position_fraction} % pro Aktie. Ein Kauf ist außerdem so klein, dass ein Stop-Loss höchstens ${z.risk_per_trade} % des Bot-Anteils kostet, und alle offenen Positionen zusammen riskieren höchstens ${z.heat} %. ${z.quality_scaling?'Trading-Loop: Aktien mit guter Testqualität bekommen bis 1,25× so viel, schwache bis 0,5×; ein negatives halbes Kelly verhindert den Kauf. ':''}Nach 3 Verlust-Trades in Folge pausiert so ein Bot 24 Stunden. Gewichtung 0 heißt: dieser Bot kauft nichts mehr; offene Positionen behalten ihre Schutz-Ausstiege. ${allocDirty?'Noch nicht gespeichert.':''}`;
  const r=state.market_regime, t=state.trading212?.regime;
  $('regime-note').innerHTML=[`<span class="regime-${escape(r?.state||'angriff')}">${escape(regimeText(r,'Alpaca (USA)'))}</span>`,
    state.trading212?.enabled?`<span class="regime-${escape(t?.state||'angriff')}">${escape(regimeText(t,'Trading 212 (Europa)'))}</span>`:''].filter(Boolean).join('<br>');
}
function renderAllocation(s) {
  if(!s.allocation) return;
  if(!allocDirty) fillAllocation(s.allocation);
  $('allocation-saved').textContent=s.allocation.renewed?'Neu: Trend-Bot 100, alle anderen 0. Deine alten Gewichtungen kannten ihn noch nicht; stell sie ein und speichere.':
    s.allocation.saved_at?`Gespeichert ${time(s.allocation.saved_at)}`:'Standardwerte aus .env';
  allocationPreview();
}
const BROKERS={alpaca:'Alpaca',trading212:'Trading 212'};
const brokerStates=views=>views.map(b=>`${BROKERS[b.id]}: ${b.view.halt?'DRAWDOWN-STOPP':b.view.entries_enabled?'AN':'PAUSIERT'}`).join(' · ');
const brokerButtons=(views,bot)=>views.map(b=>`<button type="button" data-broker="${b.id}" data-bot="${bot}" data-action="${b.view.halt?'reset_peak':b.view.entries_enabled?'pause':'resume'}">${BROKERS[b.id]}: ${b.view.halt?'Höchststand zurücksetzen':b.view.entries_enabled?'Einstiege pausieren':'Einstiege einschalten'}</button>`).join('');
const trendViews=s=>[{id:'alpaca',view:s.trend?.alpaca,price:'USD',account:'USD'},
  {id:'trading212',view:s.trading212?.enabled?s.trading212.trend:null,price:'EUR',account:s.trading212?.account?.currency||'EUR'}].filter(b=>b.view);
const shortDay=d=>d?d.split('-').reverse().slice(0,2).join('.')+'.':'—';
function renderTrend(s) {
  const views=trendViews(s), always=s.allocation?.trend_filter===false; $('trend').hidden=!views.length; if(!views.length) return;
  $('trend-state').textContent=brokerStates(views);
  const t=s.trend||{};
  $('trend-note').textContent=(always?'Die Trendregel ist aus: Der Bot hält immer beide Fonds, je zur Hälfte. ':
    'Steigt der Schlusskurs mehr als 2 % über den Durchschnitt der letzten 200 Handelstage, kauft der Bot am nächsten Handelstag einen Fonds auf diesen Index. Fällt er mehr als 2 % darunter, verkauft er und wartet in bar. Dazwischen ändert sich nichts, im Schnitt sind das rund vier Käufe und Verkäufe im Jahr. ')+
    `Notbremsen: Stop-Loss ${pct100(t.stop_loss)} % unter jedem Kaufkurs (liegt beim Broker), und bei ${pct100(t.max_drawdown)} % Verlust seit dem Höchststand des Kontos verkauft der Bot alles.`;
  const halted=views.filter(b=>b.view.halt);
  $('trend-halt').hidden=!halted.length;
  $('trend-halt').textContent=halted.map(b=>`${BROKERS[b.id]}: Kontowert ${Number(b.view.halt.drawdown).toFixed(1)} % unter dem Höchststand (Grenze ${b.view.halt.limit} %, ${time(b.view.halt.at)}). Der Trend-Bot verkauft seine Fonds und kauft nichts mehr. Zurücksetzen startet die Messung neu; Einstiege schaltest du danach selbst wieder ein.`).join(' ');
  $('trend-actions').innerHTML=brokerButtons(views,'trend');
  $('trend-rows').innerHTML=views.flatMap(b=>(b.view.rows||[]).map(r=>{
    const trend=r.up===true?'<b class="buy">▲ aufwärts</b>':r.up===false?'<b class="sell">▼ abwärts</b>':'<b class="hold">unklar</b>';
    return `<tr><td><small>${BROKERS[b.id]}</small><br>${escape(r.index)}<br><small class="muted">Signal: ${escape(r.fund||'—')}</small></td><td>${trend}<br><small class="muted">${r.since?`seit ${shortDay(r.since)}`:''}</small></td><td>${money(r.close,b.price)}<br><small class="muted">${shortDay(r.bar_day)} · ${percent(r.distance)} zum Schnitt</small></td><td>${money(r.buy_above,b.price)}<br>${money(r.sell_below,b.price)}</td><td>${r.held?.length?escape(r.held.join(', ')):'keine'}<br><small class="muted">${money(r.value,b.account)} von ${money(r.slot,b.account)}</small></td><td>${signal(r.action||'WAIT')}<br><small class="muted">${escape(r.reason||'')}</small></td></tr>`;})).join('')||
    '<tr><td colspan="6" class="empty">Wartet auf die ersten Tageskerzen (Broker-Schlüssel in .env nötig).</td></tr>';
  renderTrendChart(views);
}
let trendChart='', trendFetched=0, trendSerial=0;
async function renderTrendChart(views) {
  const charts=views.flatMap(b=>(b.view.rows||[]).filter(r=>r.close).map(r=>`${b.id}|${r.index}`));
  if(!charts.length) return;
  if(!charts.includes(trendChart)) {trendChart=charts[0];trendFetched=0;}
  $('trend-chart-tabs').innerHTML=charts.map(x=>{const [broker,index]=x.split('|');return `<button data-trend-chart="${escape(x)}" class="${x===trendChart?'active':''}" aria-pressed="${x===trendChart}">${escape(index)} · ${BROKERS[broker]}</button>`;}).join('');
  if(Date.now()-trendFetched<300000) return;
  trendFetched=Date.now();
  const serial=++trendSerial, [broker,index]=trendChart.split('|');
  try {
    const r=await fetch(`/api/trend/chart/${broker}/${encodeURIComponent(index)}`); const d=await r.json();
    if(serial!==trendSerial) return;
    if(!r.ok) throw Error(d.error||'Chartdaten nicht verfügbar');
    drawTrendChart(d);
  } catch(err) {if(serial===trendSerial){trendFetched=Date.now()-240000;$('trend-chart').textContent=err.message;$('trend-chart-legend').innerHTML='';}}
}
function drawTrendChart(d) {
  const bars=d.chart?.bars||[], average=d.chart?.average||[], color=PALETTE[0];
  if(!bars.length) {$('trend-chart').textContent=d.error||'Noch keine Tageskerzen.';$('trend-chart-legend').innerHTML='';return;}
  const line=factor=>average.map((v,i)=>({i,v:v==null?NaN:v*factor}));
  const lines=[{name:'200-Tage-Schnitt',color,width:2,points:line(1)},
    {name:'Kaufgrenze (+2 %)',color,dash:'5 4',width:1,points:line(d.buy_above/d.average)},{name:'Verkaufsgrenze (−2 %)',color,dash:'5 4',width:1,points:line(d.sell_below/d.average)}];
  $('trend-chart-legend').innerHTML=`<span>${escape(d.fund)} · Tageskerzen</span><span>${swatch(color)} 200-Tage-Schnitt</span><span>gestrichelt: Kaufgrenze (+2 %) und Verkaufsgrenze (−2 %)</span>`;
  $('trend-chart').innerHTML=candleSvg({bars,lines,currency:d.currency,label:`Tageskerzen ${d.fund} mit 200-Tage-Schnitt, Kauf- und Verkaufsgrenze`,time:x=>x,tick:shortDay});
}
$('trend-chart-tabs').addEventListener('click',e=>{const b=e.target.closest('[data-trend-chart]');if(b&&state){trendChart=b.dataset.trendChart;trendFetched=0;renderTrendChart(trendViews(state));}});
for(const id of ['trend-actions','prediction-actions']) $(id).addEventListener('click',e=>{const b=e.target.closest('[data-action]');if(!b) return;
  if(b.dataset.action==='reset_peak'&&!confirm('Höchststand zurücksetzen? Die Messung beginnt dann beim aktuellen Kontowert neu, und Einstiege bleiben aus, bis du sie einschaltest.')) return;
  (b.dataset.broker==='trading212'?trading212Control:control)(b.dataset.action,b.dataset.bot);});
const LOOP_STATUS={bereit:['BEREIT','buy'],gruen:['GRÜN','buy'],rot:['ROT','sell'],geaendert:['GEÄNDERT','hold'],veraltet:['NEU TESTEN','hold'],ungetestet:['UNGETESTET','hold'],nicht_handelbar:['NICHT HANDELBAR','hold']};
function renderLoop(s) {
  const l=s.loop; $('loop').hidden=!l; if(!l) return;
  const st=(s.strategies||[]).find(x=>x.id==='loop');
  $('loop-state').textContent=l.halt?'DRAWDOWN-STOPP':Object.values(l.bots||{}).map(b=>`${b.name}: ${b.entries_enabled?'AN':'PAUSIERT'}`).join(' · ')||(st?.entries_enabled?'EINSTIEGE AN':'PAUSIERT');
  $('loop-halt').hidden=!l.halt;
  if(l.halt) $('loop-halt-text').textContent=`Maximaler Drawdown erreicht (${l.halt.drawdown} % ≥ ${l.halt.limit} %, ${time(l.halt.at)}). Der Trading-Loop hat seine Positionen geschlossen und kauft nichts mehr. Zurücksetzen startet die Messung neu; Einstiege schaltest du danach selbst wieder ein.`;
  $('loop-summary').innerHTML=[['Risikoregeln',l.rules.ok?`Stop ${l.rules.stop_loss} % · Drawdown ${l.rules.max_drawdown} %`:l.rules.message],['Drawdown jetzt',l.drawdown==null?'—':`${l.drawdown.toFixed(1)} %`],['Eingeschaltet',`${l.running.length} Version${l.running.length===1?'':'en'}`],['Ordner',l.available?'verbunden':'nicht gefunden']].map(([k,v])=>`<div><span>${k}</span><strong class="${k==='Risikoregeln'&&!l.rules.ok?'sell':''}">${escape(v)}</strong></div>`).join('');
  const rt=l.retest, testing=l.retest_requested||l.retest_running, done=Object.entries(rt?.done||{});
  $('loop-retest').disabled=testing||!l.available;
  $('loop-retest').textContent=testing?'Test läuft…':'Alle neu testen';
  const failed=done.filter(([,r])=>r.startsWith('Fehler'));
  $('loop-retest-status').textContent=`Die Versionen werden jeden Tag ab ${l.retest_hour}:00 New Yorker Zeit neu getestet und angepasst. Die Strategie-Dateien ändern sich dabei nicht. `+
    (l.retest_requested?'Stresstest startet gleich…':rt?.status==='running'?`Stresstest läuft (${rt.trigger}): ${rt.current||''} · ${done.length} von ${rt.versions.length} fertig.`:
     rt?`Letzter Lauf (${rt.trigger}) ${time(rt.at||rt.started_at)}: ${rt.status==='fertig'?`${done.length} Version${done.length===1?'':'en'} getestet`:rt.status}${rt.message?' · '+rt.message:''}${failed.length?' · '+failed.map(([v,r])=>`${v}: ${r}`).join(' · '):''}`:'');
  const testCell=t=>t?`<span class="pill ${t.gruen?'buy':'sell'}">${t.gruen?'GRÜN':'ROT'}</span><br><small class="muted">${pct(t.rendite)} · DD ${pct(t.max_drawdown)} · ${escape(t.trades)} Trades${t.methode==='walk_forward'?' · selbst angepasst, Test '+escape(t.zeitraum||''):''}</small>`:'—';
  $('loop-running').innerHTML=`<div class="table-wrap"><table><thead><tr><th>Broker / Aktie</th><th>Beste grüne Version / Besitzer</th><th>Einzeltest</th><th>Strategie-Signal</th><th>Entscheidung</th></tr></thead><tbody>${(l.stocks||[]).map(r=>`<tr><td><small>${r.broker==='trading212'?'Trading 212':'Alpaca'}</small><br>${escape(r.symbol)}</td><td>${escape(r.version||'—')}${r.owner?`<br><small>Besitzer: ${escape(r.owner)}</small>`:''}</td><td>${testCell(r.test)}</td><td>${signal(r.signal||'HOLD')}</td><td>${signal(r.action||'WAIT')}<br><small class="muted">${escape(r.reason)}</small><details><summary>Alle Versionen</summary>${Object.entries(r.views||{}).map(([v,i])=>`<div>${escape(v)}: ${escape(i.signal||i.error||'—')} · ${pct(i.test?.rendite)} · DD ${pct(i.test?.max_drawdown)} · ${i.test?.gruen?'GRÜN':'ROT'}</div>`).join('')}</details></td></tr>`).join('')||'<tr><td colspan="5" class="empty">Aktiviere getestete Versionen und gib dem Trading-Loop eine Gewichtung über 0.</td></tr>'}</tbody></table></div>` + l.running.map(v=>`<div class="loop-version section-title"><span><b>${escape(v.version)}</b> · ${v.green}/${v.rows.length} Einzeltests grün · ${v.computed_at?time(v.computed_at):'wird berechnet…'}${v.error?` · ${escape(v.error.message)}`:''}</span><button data-loop="deactivate" data-version="${escape(v.version)}">Abschalten</button></div>`).join('');
  $('loop-versions').innerHTML=l.versions.map(v=>{const r=v.report||{},[label,tone]=LOOP_STATUS[v.status]||[v.status,'hold'];return `<tr><td>${escape(v.version)}</td><td>${v.symbol==='LISTE'?`Liste (${escape(r.gruen_anzahl??'—')}/${escape(r.anzahl??'—')} grün)`:escape(v.symbol||'—')}<br><small class="muted">${v.bot==='loop_day'?`Intraday-Loop · ${escape(v.timeframe)}`:'Trading-Loop · Tageskerzen'}</small></td><td>${pct(r.rendite)}</td><td>${pct(r.kaufen_halten)}</td><td>${pct(r.max_drawdown)}</td><td>${escape(r.trades??'—')}</td><td><span class="pill ${tone}">${escape(label)}</span><br><small class="muted">${escape(v.note)}</small></td><td><div class="row-actions">${v.active?`<button data-loop="deactivate" data-version="${escape(v.version)}">Abschalten</button>`:v.tradable?`<button data-loop="activate" data-version="${escape(v.version)}">Einschalten</button>`:''}<button data-loop="retest" data-version="${escape(v.version)}" ${testing?'disabled':''}>Neu testen</button></div></td></tr>`;}).join('')||'<tr><td colspan="8" class="empty">Keine Strategie-Versionen gefunden.</td></tr>';
  $('loop-errors').innerHTML=l.errors.map(e=>`<div class="log-row"><time>${escape(e.datum)}</time><span><b>${escape(e.strategie)} v${escape(e.version)}</b>${e.verlust_trades!=null?` · ${escape(e.verlust_trades)} Verlust-Trades`:''} · ${escape(e.problem)} → ${escape(e.aenderung)}${e.ergebnis?` (danach ${escape(e.ergebnis)})`:''}</span></div>`).join('')||'<p class="empty">Noch keine Fehler gespeichert.</p>';
}
async function api(path, body) {
  const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-Bot-Control':'dashboard'},body:JSON.stringify(body)});
  const result=await r.json().catch(()=>({error:`Anfrage fehlgeschlagen (${r.status})`}));
  if(!r.ok) throw Error(result.error||'Aktion fehlgeschlagen');
  return result;
}
function render(s) {
  state=s;
  const parallel=s.portfolio_mode==='both', strategies=s.strategies||[];
  $('bots').hidden=!parallel;
  if(parallel) { traderCards(s); renderAllocation(s); }
  renderTrend(s); renderPrediction(s); renderLoop(s); renderNewsReport(s);
  $('connection').textContent=(parallel?s.portfolio_engine?.status||s.engine.status:s.engine.status).toUpperCase();
  $('side-mode').textContent=`${s.mode.toUpperCase()} TRADING`; $('mode-label').textContent=s.mode.toUpperCase();
  $('equity').textContent=money(s.account?.equity); $('pnl').textContent=money(s.account?.daily_pnl);
  $('pnl').className=(s.account?.daily_pnl||0)<0?'sell':'buy';
  $('capital').textContent=money(s.settings.capital); $('allocation').textContent=`${Math.round(s.settings.capital_fraction*100)}% of equity${s.settings.capital_cap?` (cap ${money(s.settings.capital_cap)})`:''} · ${Math.round(s.settings.position_fraction*100)}% per position · ${Math.round(s.settings.gross_fraction*100)}% max gross`;
  $('entry-state').textContent=parallel?`${strategies.filter(x=>x.entries_enabled).length} / ${strategies.length} enabled`:s.entries_enabled?'Enabled':'Paused';
  $('toggle').textContent=parallel?(s.any_entries_enabled?'Alle Bots pausieren':'Alle Bots einschalten'):(s.entries_enabled?'Pause entries':`Enable ${s.mode} entries`); $('toggle').disabled=!s.configured&&!s.trading212?.configured;
  $('notice').textContent=!s.configured?(s.trading212?.configured?'Alpaca setup pending; Trading 212 runs independently. See its status below.':'Setup needed: add broker keys and a dashboard password, then restart.'):s.account?.loss_halt?'Daily loss limit reached. New entries are disabled; protective exits remain active.':`${(parallel?s.portfolio_engine?.message:null) || s.engine.message || s.engine.status} · Alpaca (US): ${s.settings.feed.toUpperCase()} data, ${s.account?.market_open?'market open':'market closed'}${s.trading212?.enabled?` · Trading 212: ${s.trading212.entries_enabled?'entries on':'paused'}${s.trading212.ready_problem?' – '+s.trading212.ready_problem:` – ${s.trading212.engine?.message||s.trading212.engine?.status||''}`}`:''}`;
  $('memory').textContent=s.resources.available===false?'Telemetry unavailable':`${s.resources.process_memory_mb.toFixed(0)} MB / 6 GB`; $('memory-bar').value=s.resources.process_memory_mb;
  $('orders').innerHTML=s.orders.map(o=>`<tr><td>${time(o.at)}</td><td><small>${o.broker==='trading212'?'Trading 212':'Alpaca'}</small><br>${escape(o.symbol)}</td><td>${escape(o.strategy||'daily')}</td><td>${signal(o.side.toUpperCase())}</td><td>${escape(o.qty)}</td><td>${escape(o.filled_qty??'—')}</td><td>${o.filled_avg_price?money(Number(o.filled_avg_price),o.currency||'USD'):'—'}</td><td>${escape(o.status)}${o.queued_for_open?`<br><small>Queued for ${escape(o.session)} / limit ${money(Number(o.limit_price),o.currency||'USD')}</small>`:o.limit_price?`<br><small>Limit ${money(Number(o.limit_price),o.currency||'USD')}</small>`:''}</td></tr>`).join('') || '<tr><td colspan="8" class="empty">No orders submitted.</td></tr>';
  $('positions').innerHTML=(s.account?.positions||[]).map(p=>`<div class="position"><b>${escape(p.symbol)}${p.strategy?` / ${escape(p.strategy)}`:''}</b><span>${escape(p.qty)} shares</span><span>${money(Number(p.market_value))}</span><span>${money(Number(p.unrealized_pl))} unrealized</span></div>`).join('') || 'No open positions.';
  $('updated').textContent=`LAST UPDATED ${time(s.at)}`;
  renderMoney(s); renderTrading212(s); renderScalper(s); renderReadonly(s.readonly);
  drawChart(s.equity); if(s.loop) renderLoopChart(s);
}
async function refresh() {const serial=++refreshSerial;try{const r=await fetch('/api/state');if(!r.ok)throw Error(`Dashboard request failed (${r.status})`);const snapshot=await r.json();if(serial===refreshSerial)render(snapshot);}catch(e){$('connection').textContent='OFFLINE';$('notice').textContent=e.message+' · displayed information may be stale.';}}
async function control(action,strategy='all') {try{const r=await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json','X-Bot-Control':'dashboard'},body:JSON.stringify({action,strategy})});const body=await r.json();if(!r.ok)throw Error(body.error||'Action failed');toast(body.warning||'Entry setting saved.');await refresh();}catch(e){toast(e.message);}}
$('toggle').addEventListener('click',()=>control((state.portfolio_mode==='both'?state.any_entries_enabled:state.entries_enabled)?'pause':'resume'));
$('strategy-cards').addEventListener('click',e=>{const b=e.target.closest('[data-strategy]');if(b) control(b.dataset.action,b.dataset.strategy);});
$('allocation-form').addEventListener('input',()=>{allocDirty=true;allocationPreview();});
$('alloc-reset').addEventListener('click',()=>{if(state?.allocation){fillAllocation(state.allocation);allocationPreview();}});
$('allocation-form').addEventListener('submit',async e=>{e.preventDefault();try{await api('/api/allocation',allocationValues());allocDirty=false;toast('Budget und Gewichtung gespeichert. Gilt ab der nächsten Order.');await refresh();}catch(err){toast(err.message);}});
async function loopAction(action,version){try{const r=await api('/api/loop',{action,version});toast(r.message||'Gespeichert.');await refresh();}catch(err){toast(err.message);}}
for(const id of ['loop-running','loop-versions']) $(id).addEventListener('click',e=>{const b=e.target.closest('[data-loop]');if(!b)return;if(b.dataset.loop==='activate'&&!confirm(`${b.dataset.version} im Paper-Modus handeln lassen? Der Trading-Loop braucht dafür eine Gewichtung über 0 und eingeschaltete Einstiege.`))return;loopAction(b.dataset.loop,b.dataset.version);});
$('loop-retest').addEventListener('click',()=>loopAction('retest'));
$('loop-reset').addEventListener('click',()=>{if(confirm('Höchststand zurücksetzen? Die Drawdown-Messung beginnt dann beim aktuellen Kontowert neu.'))loopAction('reset_peak');});
function renderNewsReport(s) {
  const r=s.news_report;
  $('news-report-date').textContent=r?`${r.day} · updated ${time(r.at)}`:'Waiting for daily research';
  $('market-overview').textContent=r?.overview?.summary || r?.overview?.message || 'The market overview will appear after daily news research.';
  const sources=r?.overview?.sources||[];
  $('market-sources').innerHTML=sources.filter(n=>r.overview.source_ids?.includes(n.id)).map(n=>{let u;try{u=new URL(n.url);}catch{return '';}return ['http:','https:'].includes(u.protocol)?`<a href="${escape(u.href)}" target="_blank" rel="noopener noreferrer">${escape(n.title)}</a>`:'';}).join(' · ');
  $('stock-news-report').innerHTML=Object.values(r?.stocks||{}).sort((a,b)=>a.symbol.localeCompare(b.symbol)).map(x=>`<tr><td>${escape(x.symbol)}</td><td>${signal(x.action||'HOLD')}</td><td>${escape(x.summary||x.message||'No summary available')}<br><small class="muted">${escape(x.opinions?.[0]?.model||'')} · ${time(x.at)}</small></td></tr>`).join('')||'<tr><td colspan="3" class="empty">No stock summaries yet.</td></tr>';
}
const PALETTE=['#6ca5da','#b69ad7','#d39462','#83b9a3','#c4a572','#df8d81','#9fc7c0','#e1a7c4'];
// The page's CSP forbids inline style attributes; SVG fill is a presentation attribute.
const swatch=color=>`<svg class="swatch" viewBox="0 0 14 4" aria-hidden="true"><rect width="14" height="4" rx="2" fill="${escape(color)}"/></svg>`;
// Shared candlestick renderer: bars by index (no weekend/overnight gaps), optional lines, markers and a lower pane.
function candleSvg(o) {
  const bars=o.bars, n=bars.length+(o.extra||0), lines=o.lines||[], markers=o.markers||[];
  const upper=lines.filter(l=>!l.lower), lower=lines.filter(l=>l.lower&&l.points.length);
  const bottom=lower.length?290:370, lowTop=315, lowBottom=375;
  const values=bars.flatMap(b=>[b.low,b.high]).concat(upper.flatMap(l=>l.points.map(p=>p.v)),markers.map(m=>m.v)).filter(Number.isFinite);
  if(!values.length) return '';
  const lo=Math.min(...values),hi=Math.max(...values),pad=(hi-lo||hi*.01||1)*.06;
  const x=i=>60+(i+.5)/Math.max(1,n)*860, y=v=>bottom-(v-lo+pad)/(hi-lo+2*pad)*(bottom-20);
  const width=Math.max(1,Math.min(12,860/Math.max(1,n)*.7));
  let svg=`<svg viewBox="0 0 1000 410" role="img" aria-label="${escape(o.label||'Candlestick chart')}">`;
  for(let k=0;k<5;k++){const p=lo+(hi-lo)*k/4,yy=y(p);svg+=`<line class="chart-grid" x1="60" x2="930" y1="${yy}" y2="${yy}"/><text x="936" y="${yy+4}">${escape(o.currency===null?p.toFixed(2):money(p,o.currency||'USD'))}</text>`;}
  bars.forEach((b,i)=>{if(![b.open,b.high,b.low,b.close].every(Number.isFinite))return;const xx=x(i),color=b.close>=b.open?'#70b79e':'#df8d81';svg+=`<g><title>${escape(o.time(b.at))} · O ${b.open.toFixed(2)} H ${b.high.toFixed(2)} L ${b.low.toFixed(2)} C ${b.close.toFixed(2)}</title><line x1="${xx}" x2="${xx}" y1="${y(b.high)}" y2="${y(b.low)}" stroke="${color}"/><rect x="${xx-width/2}" y="${Math.min(y(b.open),y(b.close))}" width="${width}" height="${Math.max(1,Math.abs(y(b.open)-y(b.close)))}" fill="${color}"/></g>`;});
  if(o.extra) svg+=`<line class="chart-grid" x1="${x(bars.length-.5)}" x2="${x(bars.length-.5)}" y1="20" y2="${bottom}" stroke-dasharray="3 4"/><text x="${x(bars.length+(o.extra-1)/2)}" y="${bottom+14}" text-anchor="middle">Zukunft</text>`;
  const path=(points,yf)=>{let d='',last=null;for(const p of points){if(!Number.isFinite(p.v)){last=null;continue;}d+=`${last!==null&&p.i-last<=(p.gap||1)?'L':'M'}${x(p.i).toFixed(1)},${yf(p.v).toFixed(1)} `;last=p.i;}return d;};
  for(const l of upper) {svg+=`<path d="${path(l.points,y)}" fill="none" stroke="${l.color}" stroke-width="${l.width||1.5}" ${l.dash?`stroke-dasharray="${l.dash}"`:''} opacity="${l.opacity||1}"><title>${escape(l.name)}</title></path>`;if(l.dots)for(const p of l.points)if(Number.isFinite(p.v))svg+=`<circle cx="${x(p.i)}" cy="${y(p.v)}" r="${l.dots}" fill="${l.hollow?'none':l.color}" stroke="${l.color}"><title>${escape(p.title||l.name)}</title></circle>`;}
  if(lower.length){const lv=lower.flatMap(l=>l.points.map(p=>p.v)).filter(Number.isFinite),a=Math.min(...lv),b=Math.max(...lv)||a+1,ly=v=>lowBottom-(v-a)/((b-a)||1)*(lowBottom-lowTop);svg+=`<line class="chart-grid" x1="60" x2="930" y1="${lowTop}" y2="${lowTop}"/><text x="936" y="${lowTop+4}">${b.toFixed(1)}</text><text x="936" y="${lowBottom+4}">${a.toFixed(1)}</text>`;for(const l of lower)svg+=`<path d="${path(l.points,ly)}" fill="none" stroke="${l.color}" stroke-width="1.2"><title>${escape(l.name)}</title></path>`;}
  for(const m of markers){if(!Number.isFinite(m.v))continue;const xx=x(m.i),yy=y(m.v);const shape=m.kind==='buy'?`M${xx},${yy+4} l-6,11 h12 Z`:m.kind==='sell'?`M${xx},${yy-4} l-6,-11 h12 Z`:`M${xx},${yy-4.5} l4.5,4.5 l-4.5,4.5 l-4.5,-4.5 Z`;svg+=`<path d="${shape}" fill="${m.color||(m.kind==='buy'?'#b6df9c':m.kind==='sell'?'#f2998a':'#f4f7f4')}" ${m.hollow?'fill-opacity=".15" stroke="#f4f7f4"':''}><title>${escape(m.title||'')}</title></path>`;}
  const ticks=Math.min(6,bars.length);for(let k=0;k<ticks;k++){const i=Math.round(k*(bars.length-1)/Math.max(1,ticks-1));svg+=`<text x="${x(i)}" y="402" text-anchor="middle">${escape(o.tick(bars[i].at))}</text>`;}
  return svg+'</svg>';
}
const nyTime=t=>new Date(t).toLocaleTimeString('de-DE',{timeZone:'America/New_York',hour:'2-digit',minute:'2-digit'});
// Largest bar index whose start is at or before t (fills and levels).
function barAt(times,t){let found=-1;for(let i=0;i<times.length;i++){if(times[i]<=t)found=i;else break;}return found;}

const price=(value,currency)=>value==null?'—':!currency||currency==='GBX'?`${value.toFixed(2)}${currency?' p':''}`:money(value,currency);
const share=(value,digits=1)=>value==null?'—':`${(value*100).toFixed(digits).replace('.',',')} %`;
const change=value=>value==null?'—':`${value>0?'+':''}${share(value,2)}`;
const dayIn=(at,zone)=>new Date(at).toLocaleDateString('de-DE',{timeZone:zone,day:'2-digit',month:'2-digit'});
const predictionViews=s=>[{id:'alpaca',view:s.trading_mode==='daily'?{entries_enabled:s.entries_enabled,stocks:s.symbols.map(x=>({...x,currency:'USD'}))}:null},
  {id:'trading212',view:s.trading212?.enabled?s.trading212.prediction:null}].filter(b=>b.view);
// Each broker's strongest forecasts first.
const predictionStocks=views=>views.flatMap(b=>(b.view.stocks||[]).map(r=>({...r,broker:b.id,id:`${b.id}|${r.symbol}`,forecast:r.forecast||{}})).sort((x,y)=>(y.forecast.edge??-9)-(x.forecast.edge??-9)));
let predictionStock='', predictionFetched=0, predictionSerial=0;
function renderPrediction(s) {
  const views=predictionViews(s), z=s.settings, m=s.model; $('prediction').hidden=!views.length; if(!views.length) return;
  const stocks=predictionStocks(views), margin=share(z.prediction_error_margin,0), scan=s.universe||{};
  $('prediction-state').textContent=brokerStates(views); $('prediction-actions').innerHTML=brokerButtons(views,'daily');
  $('prediction-note').textContent=`Ein Modell für alle Aktien, gelernt aus den Tageskerzen der S&P-500-Aktien von 2003 bis ${m.trained_through.slice(0,4)}, schätzt den Kurs in ${m.horizon} Handelstagen. Der Bot kauft Aktien, die mindestens ${share(z.prediction_min_edge)} besser laufen sollen als der Markt, und verkauft sie, sobald sie schlechter laufen sollen. Liegen die Prognosen einer Aktie im Schnitt mehr als ${margin} daneben, sinkt ihr „Einsatz pro Aktie“ im selben Verhältnis. Notbremse: Stop-Loss ${share(z.prediction_stop_loss,0)} unter dem Kaufkurs. Nachrichten können einen Kauf nur verhindern.`;
  const scores=stocks.map(r=>r.forecast.score).filter(Boolean), days=scores.reduce((sum,x)=>sum+x.days,0), mean=key=>days?scores.reduce((sum,x)=>sum+x.days*x[key],0)/days:null;
  $('prediction-score').innerHTML=[['Geprüfte Prognosen',days?days.toLocaleString('de-DE'):'—',`alle Aktien, ab ${Number(m.trained_through.slice(0,4))+1}; davon hat das Modell nichts gelernt`],[`Höchstens ${margin} daneben`,share(mean('within')),'der echte Kurs lag so nah an der Prognose'],
    ['Im Schnitt daneben',share(mean('miss'),2),`„Kurs bleibt gleich“ läge ${share(mean('unchanged_miss'),2)} daneben`],['Richtung richtig',share(mean('direction')),`immer „Kurs steigt“ zu sagen träfe in ${share(mean('rose'))}`]].map(([k,v,note])=>`<div><span>${k}</span><strong>${escape(v)}</strong><small class="muted">${escape(note)}</small></div>`).join('');
  $('prediction-chance').textContent=`Chance auf ±${margin}`;
  $('prediction-rows').innerHTML=stocks.map(r=>{const f=r.forecast,g=f.score,made=f.miss!=null; return `<tr><td><small>${BROKERS[r.broker]}</small><br><button type="button" data-prediction="${escape(r.id)}" aria-pressed="${r.id===predictionStock}">${escape(r.symbol)}</button></td><td>${made?`${price(f.last_close,r.currency)} → ${price(f.price,r.currency)}<br><small class="muted">${change(f.expected_return)} · Kurs vom ${dayIn(f.bar_at,f.market_timezone)}</small>`:'—'}</td><td class="${f.edge>0?'buy':f.edge<0?'sell':''}">${change(f.edge)}</td><td>${made?`${share(f.within,0)}<br><small class="muted">üblich: ${share(f.miss)} daneben</small>`:'—'}</td><td>${g?`${share(g.within,0)} von ${g.days}<br><small class="muted">Ø ${share(g.miss)} daneben</small>`:'—'}</td><td>${signal(f.action||'WAIT')}<br><small class="muted">${escape(f.reason||r.error||'Wartet auf die erste Prognose')}</small></td></tr>`;}).join('')||'<tr><td colspan="6" class="empty">Noch keine Aktien ausgewählt.</td></tr>';
  $('scan-summary').textContent=!s.symbols||s.trading_mode!=='daily'?'':z.universe_mode==='market'?`Alpaca: Der Scanner sucht unter ${(scan.total_assets||0).toLocaleString('de-DE')} US-Aktien die ${z.scan_candidates} lebhaftesten, die im S&P 500 sind, denn von solchen Aktien hat das Modell gelernt. Stand ${time(scan.at)}${s.scan_status.message?' · '+s.scan_status.message:''}. Trading 212: die Werte aus der JSON-Datei.`:'Alpaca: feste Liste aus SYMBOLS. Trading 212: die Werte aus der JSON-Datei.';
  renderPredictionChart(stocks);
}
async function renderPredictionChart(stocks) {
  const charts=stocks.filter(r=>r.forecast.miss!=null); if(!charts.length) return;
  if(!charts.some(r=>r.id===predictionStock)) {predictionStock=charts[0].id;predictionFetched=0;}
  if(Date.now()-predictionFetched<300000) return;
  predictionFetched=Date.now();
  const serial=++predictionSerial, stock=charts.find(r=>r.id===predictionStock);
  try {
    const r=await fetch(`/api/predictions/${stock.broker}/${encodeURIComponent(stock.symbol)}`); const d=await r.json();
    if(serial!==predictionSerial) return;
    if(!r.ok) throw Error(d.error||'Chartdaten nicht verfügbar');
    drawPrediction(stock,d);
  } catch(err) {if(serial===predictionSerial){predictionFetched=Date.now()-240000;$('prediction-chart').textContent=err.message;$('prediction-legend').innerHTML='';}}
}
function drawPrediction(stock,d) {
  const f=stock.forecast, zone=f.market_timezone, day=at=>dayIn(at,zone), cost=v=>price(v,stock.currency), margin=share(d.margin,0), color=PALETTE[0];
  $('prediction-title').textContent=`${stock.symbol} · Prognose gegen Wirklichkeit`;
  const line=factor=>d.line.map(p=>({i:p.x,v:p.price*factor,title:`Vorhergesagt am ${day(p.made)}: ${cost(p.price)}${p.real==null?', noch offen':` · echter Kurs ${cost(p.real)}, ${change(p.off)}`}`}));
  const lines=[{name:`Prognose von ${d.horizon} Tagen vorher`,color,width:2,dots:2.2,points:line(1)},{name:`Prognose +${margin}`,color,dash:'5 4',width:1,points:line(1+d.margin)},{name:`Prognose −${margin}`,color,dash:'5 4',width:1,points:line(1-d.margin)}];
  $('prediction-legend').innerHTML=`<span>${escape(stock.symbol)} · Tageskerzen</span><span>${swatch(color)} Kurs, den das Modell ${d.horizon} Handelstage vorher geschätzt hat</span><span>gestrichelt: ${margin} darüber und darunter</span>`;
  $('prediction-chart').innerHTML=candleSvg({bars:d.bars,lines,extra:d.horizon,currency:stock.currency==='GBX'?null:stock.currency,label:`Tageskerzen ${stock.symbol} mit den Prognosen und ${margin} Fehlergrenze`,time:day,tick:day});
  $('prediction-chart').scrollLeft=1000;  // On a phone the latest days come first.
  $('prediction-chart-note').textContent=(d.score?`${d.score.days} Prognosen geprüft: ${share(d.score.within)} lagen höchstens ${margin} daneben, im Schnitt waren es ${share(d.score.miss,2)} („Kurs bleibt gleich“: ${share(d.score.unchanged_miss,2)}). `:'')+'Alle Prognosen rechnet das fertige Modell aus den Kerzen, die es an dem Tag schon gab.';
  $('prediction-drivers').innerHTML=[['Üblicher Kursanstieg in dieser Zeit',f.usual_return],['Vorsprung zum Markt laut Modell',f.edge],...f.drivers.map(x=>[`… davon durch: ${x.name}`,x.impact])].map(([k,v])=>`<div class="driver"><span>${escape(k)}</span><span class="${v>0?'buy':v<0?'sell':''}">${change(v)}</span></div>`).join('');
  $('prediction-past').innerHTML=d.line.filter(p=>p.real!=null).slice(-8).reverse().map(p=>`<tr><td>${day(d.bars[p.x].at)}</td><td>${cost(p.price)}</td><td>${cost(p.real)}</td><td class="${Math.abs(p.off)<=d.margin?'buy':'sell'}">${change(p.off)}</td></tr>`).join('')||'<tr><td colspan="4" class="empty">Noch keine geprüften Prognosen.</td></tr>';
  const news=stock.research, opinion=news?.opinions?.[0];
  $('prediction-more').hidden=stock.broker!=='alpaca'; if(stock.broker!=='alpaca') return;
  $('news').innerHTML=(opinion?`<p class="small">${signal(opinion.action)} ${escape(opinion.rationale)}</p>`:'')+((news?.sources||[]).map(n=>{let url;try{url=new URL(n.url);}catch{return '';}return ['https:','http:'].includes(url.protocol)?`<div class="news-item"><a href="${escape(url.href)}" target="_blank" rel="noopener noreferrer">${n.id}. ${escape(n.title)} ↗</a><small>${escape(n.provider)} · ${time(n.published_at)}</small></div>`:'';}).join('')||`<p class="empty">${escape(news?.message||state.research_status.message||'Keine aktuellen Nachrichten')}</p>`);
  $('decisions').innerHTML=state.events.filter(e=>e.symbol===stock.symbol).slice(0,8).map(e=>`<div class="timeline-item">${signal(e.action)} <time>${time(e.at)}</time><p>${escape(e.reason)}</p></div>`).join('')||'<p class="empty">Noch keine Entscheidung zu dieser Aktie.</p>';
}
$('prediction-rows').addEventListener('click',e=>{const b=e.target.closest('[data-prediction]');if(!b||!state) return;predictionStock=b.dataset.prediction;predictionFetched=0;renderPrediction(state);$('prediction-title').scrollIntoView({behavior:'smooth',block:'start'});});

let loopChartSymbol=null, loopChartKey='', loopChartFetched=0, loopChartSerial=0;
async function renderLoopChart(s) {
  const stocks=(s.loop?.stocks||[]).map(r=>`${r.bot}:${r.symbol}`);
  if(!stocks.length){$('loop-chart-symbols').innerHTML='';$('loop-chart').textContent='Aktiviere getestete Versionen; danach erscheinen hier die Kerzen jeder Aktie.';return;}
  if(!stocks.includes(loopChartSymbol)) loopChartSymbol=stocks[0];
  $('loop-chart-symbols').innerHTML=stocks.map(x=>`<button data-loop-chart="${escape(x)}" class="${x===loopChartSymbol?'active':''}" aria-pressed="${x===loopChartSymbol}">${escape(x.split(':')[1])}${x.startsWith('trading212:')?' · T212':''}</button>`).join('');
  if(loopChartSymbol===loopChartKey&&Date.now()-loopChartFetched<300000) return;
  loopChartKey=loopChartSymbol; loopChartFetched=Date.now();
  const serial=++loopChartSerial, [bot,symbol]=loopChartSymbol.split(':');
  try {
    const r=await fetch(`/api/loop/chart/${encodeURIComponent(symbol)}?bot=${encodeURIComponent(bot)}`); const data=await r.json();
    if(serial!==loopChartSerial) return;
    if(!r.ok) throw Error(data.error||'Chartdaten nicht verfügbar');
    if(data.pending){loopChartFetched=Date.now()-240000;$('loop-chart').textContent=data.message;$('loop-chart-status').textContent='WIRD BERECHNET';$('loop-chart-legend').innerHTML='';$('loop-chart-note').textContent='';return;}
    drawLoopChart(data);
  } catch(err){if(serial===loopChartSerial){loopChartFetched=Date.now()-240000;  // Retry after a minute, not every refresh.
$('loop-chart').textContent=err.message;$('loop-chart-status').textContent='NICHT VERFÜGBAR';$('loop-chart-legend').innerHTML='';$('loop-chart-note').textContent='';}}
}
function drawLoopChart(d) {
  const c=d.chart, bars=c.bars||[], t=d.test||{}, days=bars.map(b=>b.at);
  $('loop-chart-title').textContent=`${d.symbol} · ${d.version}${d.deciding?'':' (nicht entscheidend)'}`;
  $('loop-chart-status').innerHTML=`${signal(d.signal||'HOLD')}`;
  const overlay=c.indicators.filter(i=>i.overlay), lower=c.indicators.filter(i=>!i.overlay).slice(0,3);
  const lines=[...overlay.map((ind,k)=>({name:ind.name,color:PALETTE[k%PALETTE.length],points:ind.values.map((v,i)=>({i,v}))})),
    ...lower.map((ind,k)=>({name:ind.name,lower:true,color:PALETTE[(overlay.length+k)%PALETTE.length],points:ind.values.map((v,i)=>({i,v}))}))];
  const markers=[];
  for(const tr of c.trades){const a=days.indexOf(tr.entry_at);if(a>=0)markers.push({i:a,v:tr.entry,kind:'buy',title:`Kauf ${tr.entry_at} zu ${money(tr.entry)}${tr.exit_at?'':' · noch offen'}`});
    const b=tr.exit_at?days.indexOf(tr.exit_at):-1;if(b>=0)markers.push({i:b,v:tr.exit,kind:'sell',title:`Verkauf ${tr.exit_at} zu ${money(tr.exit)} · ${percent(tr.return)}`});}
  $('loop-chart-legend').innerHTML=lines.map(l=>`<span>${swatch(l.color)} ${escape(l.name)}${l.lower?' (unten)':''}</span>`).join('')+'<span>▲ Kauf · ▼ Verkauf (Backtest mit den aktuellen Werten)</span>';
  const tick=x=>x.slice(5).split('-').reverse().join('.');
  $('loop-chart').innerHTML=bars.length?candleSvg({bars,lines,markers,currency:d.currency,label:'Tageskerzen mit den Indikatoren und Trades der Strategie',time:x=>x,tick}):'Keine Kerzen.';
  const params=Object.entries(t.parameter||{}).map(([k,v])=>`${k}=<b>${escape(v)}</b>${t.standard&&t.standard[k]!==v?` <span class="muted">(Standard ${escape(t.standard[k])})</span>`:''}`).join(' · ');
  const years=(t.jahre||[]).map(j=>`${j.von.slice(0,4)}/${j.bis.slice(0,4)}: ${pct(j.rendite)} mit ${Object.entries(j.parameter).map(([k,v])=>`${k}=${v}`).join(', ')||'Standardwerten'}`).join(' · ');
  $('loop-chart-note').innerHTML=`${escape(d.strategy_reason||'')}. Entscheidung: ${signal(d.action)} <span class="muted">${escape(d.reason||'')}</span><br>${t.methode==='walk_forward'?`Selbst-Anpassung (Walk-forward)${t.angepasst?'':', Standardwerte blieben die besten'}. Test ${escape(t.zeitraum||'')} mit vorher gewählten Werten: ${pct(t.rendite)}, max. Drawdown ${pct(t.max_drawdown)}, ${escape(t.trades)} Trades → ${t.gruen?'GRÜN':'ROT'}${years?` (${escape(years)})`:''}.`:`Ohne Selbst-Anpassung (keine PARAMETER): Test ${pct(t.rendite)}, max. Drawdown ${pct(t.max_drawdown)}, ${escape(t.trades)} Trades → ${t.gruen?'GRÜN':'ROT'}.`}${params?`<br><span class="param-list">Live-Werte: ${params}</span>`:''} <span class="muted">· ${t.quelle==='bericht'?'aus dem täglichen Stresstest':'vom Bot selbst getestet'} · berechnet ${time(d.computed_at)}</span>`;
}
$('loop-chart-symbols').addEventListener('click',e=>{const b=e.target.closest('[data-loop-chart]');if(b){loopChartSymbol=b.dataset.loopChart;loopChartKey='';renderLoopChart(state);}});
function renderReadonly(r) {
  if(!r) return;
  $('readonly-state').textContent=r.enabled?`AN · ${r.used_today}/${r.limit} HEUTE`:r.problem?'AUS · TOKEN UNGÜLTIG':'AUS';
  $('readonly-note').innerHTML=r.enabled?`Ein externer Assistent (z. B. ein GPT mit Action) kann mit dem Token aus <code>READONLY_API_TOKEN</code> nur lesen: Zusammenfassung, einzelne Aktien, Trades. Er kann nichts kaufen, verkaufen oder einstellen. Schema für den GPT-Builder: <code>${escape(r.schema_url)}</code>. Höchstens ${escape(r.limit)} Anfragen pro Tag.`:r.problem?`<b class="sell">Aus, weil der Token in .env nicht passt:</b> ${escape(r.problem)}. Der Rest des Bots läuft normal. Neuen Token erzeugen: <code>python -c "import secrets; print(secrets.token_urlsafe(32))"</code>, in <code>.env</code> eintragen, neu starten.`:'Aus. Für einen GPT, der einmal am Tag nachschaut: <code>READONLY_API_TOKEN</code> in <code>.env</code> setzen (mindestens 32 zufällige Zeichen) und neu starten.';
  $('readonly-log').innerHTML=(r.recent||[]).map(e=>`<div class="log-row"><time>${time(e.at)}</time><span>${e.status===200?'':'<b class="sell">abgelehnt</b> · '}${escape(e.path)}${e.agent?` · <span class="muted">${escape(e.agent)}</span>`:''}</span></div>`).join('')||(r.enabled?'<p class="empty">Noch keine Zugriffe.</p>':'');
}
function renderMoney(s) {
  const m=s.money; if(!m)return;
  $('combined-money').textContent=money(m.combined.equity,m.combined.currency);
  $('combined-percent').textContent=percent(m.combined.return_fraction);
  $('combined-percent').className=(m.combined.return_fraction||0)<0?'sell':'buy';
  $('combined-money-note').textContent=`${m.combined.message}${m.combined.fx_dates?.length?' · FX '+m.combined.fx_dates.join(', '):''}`;
  for(const broker of ['alpaca','trading212']) {
    const b=m[broker];
    $(broker+'-money').textContent=money(b.equity,b.currency||'USD');
    $(broker+'-percent').textContent=percent(b.return_fraction);
    $(broker+'-percent').className=(b.return_fraction||0)<0?'sell':'buy';
    $(broker+'-money-note').textContent=b.status==='disabled'?'Disabled':`${b.mode?.toUpperCase()||''} · ${b.stale?'CACHED / ':''}${b.status} · cash ${money(b.cash,b.currency||'USD')} · ${time(b.at)}`;
    $(broker+'-percent-note').textContent=b.return_error|| (b.since?'Since '+time(b.since):'Waiting for a complete funding-history snapshot');
  }
  $('money-basis').textContent='Money = total account equity (cash + holdings). '+m.return_basis+'. Percentages measure returns, not account allocation. Demo and live balances are never combined.';
}
function renderScalper(s) {
  const c=s.scalper; $('scalper').hidden=!c; if(!c) return;
  const z=c.settings, m=c.models||{}, tradable=Object.values(m.symbols||{}).filter(x=>x.tradable).length;
  $('scalp-state').textContent=c.entries_enabled?'EINSTIEGE AN':'PAUSIERT';
  $('scalp-note').textContent=`${c.training?.status||'wartet'}${c.training?.message?' · '+c.training.message:''} · ${tradable}/${(c.rows||[]).length} Aktien dürfen heute kaufen · Ziel mind. ${money(z.min_profit)} oder ${z.atr_mult}× Minuten-ATR, Stop ${z.stop_ratio}× Ziel, Haltezeit ${z.horizon} Min., Kauf ab ${Math.round(z.min_probability*100)} % Chance, Kosten ${money(z.cost)} je Aktie eingerechnet · höchstens ${z.max_positions} Positionen, ${z.max_entries} Käufe pro Aktie und Tag${z.trade_unvalidated?' · Papier-Modus: auch ungeprüfte Aktien handeln':''}`;
  $('scalp-rows').innerHTML=(c.rows||[]).map(r=>{const v=r.model?.validation; return `<tr><td>${escape(r.symbol)}</td><td>${r.model?(r.model.tradable?'<b class="buy">BESTANDEN</b>':'<b class="sell">NICHT BESTANDEN</b>'):'—'}<br><small class="muted">${escape(r.model?.reason||'Wartet auf das Morgen-Training')}${v?.win_rate!=null?` · Trefferquote ${Math.round(v.win_rate*100)} %`:''}</small></td><td>${r.probability==null?'—':Math.round(r.probability*100)+' %'}</td><td>${r.target==null?'—':`+${money(r.target)} / −${money(r.stop)}`}</td><td>${escape(r.entries_today)}</td><td>${signal(r.action||'WAIT')}<br><small class="muted">${escape(r.reason||'')}</small></td></tr>`;}).join('')||'<tr><td colspan="6" class="empty">Wartet auf die ersten Daten.</td></tr>';
  renderScalperChart(c);
}
let scalpChartSymbol=null, scalpChartFetched=0, scalpChartSerial=0;
async function renderScalperChart(c) {
  const symbols=(c.rows||[]).map(r=>r.symbol);
  if(!symbols.length) return;
  if(!symbols.includes(scalpChartSymbol)) {scalpChartSymbol=symbols[0];scalpChartFetched=0;}
  $('scalp-chart-symbols').innerHTML=symbols.map(x=>`<button data-scalp-chart="${escape(x)}" class="${x===scalpChartSymbol?'active':''}" aria-pressed="${x===scalpChartSymbol}">${escape(x)}</button>`).join('');
  if(Date.now()-scalpChartFetched<30000) return;
  scalpChartFetched=Date.now();
  const serial=++scalpChartSerial, symbol=scalpChartSymbol;
  try {
    const r=await fetch('/api/scalper/chart/'+encodeURIComponent(symbol)); const d=await r.json();
    if(serial!==scalpChartSerial) return;
    if(!r.ok) throw Error(d.error||'Chartdaten nicht verfügbar');
    drawScalperChart(d);
  } catch(err) {if(serial===scalpChartSerial){$('scalp-chart').textContent=err.message;$('scalp-chart-status').textContent='NICHT VERFÜGBAR';}}
}
function drawScalperChart(d) {
  const bars=d.bars||[], times=bars.map(b=>Date.parse(b.at)), lv=d.levels;
  $('scalp-chart-title').textContent=`${d.symbol} · Minutenkerzen heute`;
  $('scalp-chart-status').textContent=bars.length?`${bars.length} KERZEN`:'KEINE KERZEN';
  if(!bars.length){$('scalp-chart').textContent='Heute noch keine abgeschlossenen Minutenkerzen (Börse 15:30–22:00 Uhr deutscher Zeit).';$('scalp-chart-legend').innerHTML='';$('scalp-chart-note').textContent='';return;}
  const series=d.indicators||{}, colors={vwap:'#c4a572',ema9:'#6ca5da',ema21:'#b69ad7'}, names={vwap:'VWAP',ema9:'EMA 9',ema21:'EMA 21'};
  const lines=Object.keys(colors).map(k=>({name:names[k],color:colors[k],points:(series[k]||[]).map((v,i)=>({i,v}))}));
  if(lv){const from=Math.max(0,barAt(times,Date.parse(lv.bar_at))),span=[from,bars.length-1];
    // gap: one straight segment across the span (the renderer otherwise breaks lines between distant points).
    lines.push({name:`Gewinnziel ${money(lv.target_price)}`,color:'#70b79e',dash:'5 4',points:span.map(i=>({i,v:lv.target_price,gap:bars.length}))},
               {name:`Stop ${money(lv.stop_price)}`,color:'#df8d81',dash:'5 4',points:span.map(i=>({i,v:lv.stop_price,gap:bars.length}))});}
  const markers=(d.trades||[]).map(t=>({i:barAt(times,Date.parse(t.at)),v:t.price,kind:t.side==='buy'?'buy':'sell',title:`${t.side==='buy'?'Kauf':'Verkauf'} ${t.qty??''} zu ${money(t.price)} · ${nyTime(t.at)} New York`}));
  $('scalp-chart-legend').innerHTML=lines.map(l=>`<span>${swatch(l.color)} ${escape(l.name)}</span>`).join('')+'<span>▲ Kauf · ▼ Verkauf (Scalper-Fills)</span>';
  $('scalp-chart').innerHTML=candleSvg({bars,lines,markers,label:'Minutenkerzen mit VWAP, EMAs, Gewinnziel, Stop und Fills des Scalpers',time:t=>nyTime(t)+' New York',tick:nyTime});
  $('scalp-chart-note').textContent=`${d.day} · New Yorker Zeit · aktualisiert ${time(d.at)}. ${lv?`Gestrichelt: Gewinnziel und Stop ab der letzten Kerze, für die der Scalper eine Chance von ${Math.round((lv.probability||0)*100)} % berechnet hat.`:'Noch keine aktuelle Schätzung (Aktie im Morgen-Test nicht bestanden oder Börse geschlossen).'}`;
}
$('scalp-chart-symbols').addEventListener('click',e=>{const b=e.target.closest('[data-scalp-chart]');if(b){scalpChartSymbol=b.dataset.scalpChart;scalpChartFetched=0;if(state?.scalper)renderScalperChart(state.scalper);}});
let t212Seen=false;
function renderTrading212(s) {
  const t=s.trading212; $('trading212').hidden=!t?.enabled; if(!t?.enabled)return;
  $('t212-state').textContent=`${t.mode.toUpperCase()} · ${t.engine.status.toUpperCase()}`;
  $('t212-toggle').textContent=t.entries_enabled?'Pause Trading 212 entries':'Enable Trading 212 entries';
  $('t212-toggle').disabled=!t.configured;
  const account=t.account,code=account?.currency||'EUR';
  const budget=Math.min(Number(account?.equity||0)*t.capital_fraction,t.capital_cap||Infinity);
  const share=book=>`${Math.round((book?.share??0)*100)} % = ${money(budget*(book?.share??0),code)}`;
  if(!t212Seen) {t212Seen=true;$('t212-old').open=(t.prediction?.share||0)+(t.loop?.share||0)>0;}
  $('t212-note').textContent=`${t.engine.message||t.engine.status} · Entries ${t.entries_enabled?'enabled':'paused'} · budget ${money(budget,code)} from this account only · ${t.allow_fx?'Foreign-currency orders allowed (FX fees may apply)':'Same-currency entries only'} · Kursdaten: ${t.data_source==='yahoo'?'Yahoo Finance (kostenlos)':'Twelve Data'+(t.data_configured?'':' – TWELVEDATA_API_KEY fehlt')} · ${t.mappings?.error?`Liste ${escape(t.mappings.file)}: ${escape(t.mappings.error)}`:`${t.mappings?.count??0} Werte aus ${escape(t.mappings?.file||'')} geladen`}${t.halt?' · DRAWDOWN STOP ACTIVE':''}. Aufteilung nach den Gewichtungen oben: Trend-Bot ${share(t.trend)}, Prediction-Bot ${share(t.prediction)}, Trading-Loop ${share(t.loop)}.`;
  if(t.ready_problem&&!t.entries_enabled) $('t212-note').textContent+=` Noch nicht startklar: ${t.ready_problem}. Die Alpaca-Bots laufen davon unabhängig.`;
  const lp=t.loop||{};
  const data=t.data_status||{},evaluation=t.loop_evaluation||{};
  $('t212-aliases').textContent=Object.entries(t.mapping_resolution?.aliases||{}).map(([old,current])=>`${old} → ${current} (ISIN, Börse und Währung geprüft)`).join(' · ');
  $('t212-loop-tests').innerHTML=(lp.tests||[]).map(v=>`<div class="log-row"><b>${escape(v.version)}</b><span>${escape(v.status)} · ${v.tested} getestet · ${v.green} grün · ${v.errors} Fehler<br><small>${escape(v.error||(v.rows||[]).find(r=>r.error)?.error||(v.rejections||[]).join('; ')||(v.tested?'Prüfergebnisse verfügbar; nur das aktuelle BUY der besten grünen Version kann kaufen':'Kein berechnetes Ergebnis verfügbar'))}</small></span></div>`).join('')||'Waiting for active versions and individual test results.';
  $('t212-data-status').textContent=`Daily data: ${data.status||'waiting'} · ${data.loaded??0}/${data.total??t.mappings?.count??0} listings${data.symbol?' · '+data.symbol:''}${data.at?' · '+time(data.at):''} · Loop evaluation: ${evaluation.status||'waiting'}${evaluation.version?' · '+evaluation.version:''}`;
  $('t212-diagnosis').innerHTML=(t.diagnosis||[]).map(d=>`<div class="log-row"><b class="${d.ok===true?'buy':d.ok===false?'sell':'hold'}">${d.ok===true?'✓':d.ok===false?'✗':'•'} ${escape(d.step)}</b><span>${escape(d.detail)}</span></div>`).join('');
  $('t212-data-errors').innerHTML=[...Object.entries(t.errors||{}),...Object.entries(evaluation.errors||{})].map(([key,message])=>`<div class="log-row"><b>${escape(key)}</b><span>${escape(message)}</span></div>`).join('');
  $('t212-loop-toggle').textContent=lp.entries_enabled?'Pause loop entries':'Enable loop entries'; $('t212-loop-toggle').disabled=!t.configured;
  $('t212-rules').textContent=`${lp.ready_problem?'Trading-Loop: '+lp.ready_problem+' · ':''}${regimeText(t.regime,'Marktlage')}`+(t.sizing?` · pro Aktie höchstens ${pct100(t.sizing.position_fraction)} %, investiert höchstens ${pct100(t.sizing.gross_fraction)} %`:'')
    +Object.entries(t.cooldown||{}).filter(([,c])=>c.active).map(([m,c])=>` · ${BOT_NAMES[m]}: ${c.reason}`).join('');
  $('t212-positions').innerHTML=(account?.positions||[]).map(p=>`<div class="position"><b>${escape(p.symbol)}</b><span>${escape(p.qty)} shares</span><span>${money(Number(p.market_value),p.currency)}</span><span>${money(Number(p.unrealized_pl),p.currency)} unrealized</span></div>`).join('')||'No open Trading 212 positions.';
}
async function trading212Control(action,strategy='all') {
  try {const r=await api('/api/trading212/control',{action,strategy});toast(r.warning||'Trading 212 setting saved.');await refresh();} catch(err){toast(err.message);}
}
$('t212-toggle').addEventListener('click',()=>trading212Control(state?.trading212?.entries_enabled?'pause':'resume'));
$('t212-retest').addEventListener('click',()=>trading212Control('retest'));
$('t212-loop-toggle').addEventListener('click',()=>trading212Control(state?.trading212?.loop?.entries_enabled?'pause':'resume','loop'));
$('t212-reset').addEventListener('click',()=>{if(confirm('Reset the Trading 212 drawdown peak? Entries will stay paused.'))trading212Control('reset_peak');});
refresh(); setInterval(refresh,5000);
