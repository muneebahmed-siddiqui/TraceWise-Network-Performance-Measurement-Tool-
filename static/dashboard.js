const $=id=>document.getElementById(id), token=document.querySelector('meta[name="nps-token"]').content;
let currentSession='';
let currentWan={};
function syncWanInputs(){
 const form=$('wan'), shape=currentWan[form.elements.namedItem('link').value];
 if(!shape)return;
 for(const key of ['bw','delay_ms','loss'])form.elements.namedItem(key).value=shape[key];
}
$('wan').elements.namedItem('link').addEventListener('change',syncWanInputs);
const fmt=v=>v===null||v===undefined?'—':typeof v==='number'?Number(v.toFixed(3)).toString():String(v);
async function api(path,data){const r=await fetch(path,data?{method:'POST',headers:{'Content-Type':'application/json','X-NPS-Token':token},body:JSON.stringify(data)}:{});const text=await r.text();let value;try{value=JSON.parse(text)}catch{throw Error(`Request failed (${r.status}). Check the Kali terminal.`)}if(!r.ok)throw Error(value.error||`Request failed (${r.status})`);return value}
function notice(s){$('notice').textContent=s}
async function task(fn,message){document.querySelectorAll('button').forEach(b=>b.disabled=true);notice(message);try{await fn()}catch(e){notice(e.message)}finally{document.querySelectorAll('button').forEach(b=>b.disabled=false)}}
let priorDestination = '';
function fields() {
 const form = $('measure'), test = $('test'), t = test.value;
 const host = test.selectedOptions[0].dataset.host;
 const source = form.elements.source, destination = form.elements.destination;
 if (host && !priorDestination) priorDestination = destination.value;
 for (const option of destination.options) option.disabled = Boolean(host && option.value !== host);
 for (const option of source.options) option.disabled = Boolean(host && option.value === host);
 if (host) {
  destination.value = host;
  if (source.value === host) source.value = 'pc0';
 } else if (priorDestination) {
  destination.value = priorDestination;
  priorDestination = '';
 }
 const canCapture = ['ping', 'tcp', 'udp'].includes(t);
 $('capture-field').hidden = !canCapture;
 if (!canCapture) $('capture').checked = false;
 for (const [id, visible] of [['count-field',t === 'ping'], ['seconds-field',['tcp','udp'].includes(t)], ['rate-field',t === 'udp']]) {
  $(id).hidden = !visible;
  $(id).querySelector('input').disabled = !visible;
 }
}
$('test').onchange=fields;fields();
async function state(){const s=await api('/api/state');currentSession=s.session;currentWan=s.wan;syncWanInputs();drawTopology(s);$('session').textContent=`SESSION / ${s.session}`;$('links').replaceChildren();Object.entries(s.wan).forEach(([name,v])=>{const d=document.createElement('div');d.className='link';d.textContent=`${name} · ${s.down_links.includes(name)?'DOWN':'UP'} · ${v.bw} Mbps · ${v.delay_ms} ms · ${v.loss}% loss`;$('links').append(d)});return s}
function show(r){$('detail').textContent=JSON.stringify(r,null,2);$('metrics').replaceChildren();const m=r.metrics||{};const pairs=[['Test',`${r.test}: ${r.source} → ${r.destination}`],['Status',r.status],...Object.entries(m).filter(([k,v])=>k!=='hops'&&v!==null&&v!==undefined)];for(const [k,v] of pairs){const d=document.createElement('div');d.className='metric';const label=document.createElement('span'),value=document.createElement('strong');label.textContent=k.replaceAll('_',' ');value.textContent=fmt(v);d.append(label,value);$('metrics').append(d)}if(r.capture_validation){const p=document.createElement('p');p.textContent='Packet validation: '+r.capture_validation.status+' — see Full record for details.';$('metrics').append(p)}if(m.hops){const p=document.createElement('p');p.textContent=m.hops.map(h=>`${h.ttl}: ${h.ip||'*'} (${fmt(h.rtt_ms)} ms)`).join(' → ');$('metrics').append(p)}}
function download(session,file,label){const a=document.createElement('a');a.className='download';a.textContent=label;a.href=`/download/${encodeURIComponent(session)}/${encodeURIComponent(file)}`;return a}
async function records(){const s=$('sessions').value;$('rows').replaceChildren();$('downloads').replaceChildren();if(!s)return;const data=await api('/api/results/'+encodeURIComponent(s));for(const file of data.csv_files)$('downloads').append(download(s,file,'Download '+file));for(const file of (data.captures||[]))$('downloads').append(download(s,file,file));$('file-warning').textContent=data.unreadable.length?`Could not read: ${data.unreadable.join(', ')}`:'';for(const r of data.records){const row=document.createElement('tr'),m=r.metrics||{};for(const value of [r.started_at_utc,r.test,`${r.source} → ${r.destination}`,r.status,m.rtt_avg_ms,m.service_time_ms,m.throughput_mbps,m.udp_loss_percent??m.loss_percent]){const td=document.createElement('td');td.textContent=fmt(value);row.append(td)}const td=document.createElement('td'),b=document.createElement('button');b.className='secondary';b.textContent='Inspect';b.onclick=()=>task(async()=>{show(await api(`/api/result/${encodeURIComponent(s)}/${encodeURIComponent(r.filename)}`));notice('Saved record loaded.');},'Loading record…');td.append(b,document.createTextNode(' '),download(s,r.filename,'JSON'));row.append(td);$('rows').append(row)}if(!data.records.length){const row=document.createElement('tr'),td=document.createElement('td');td.colSpan=9;td.textContent='No measurements in this session yet.';row.append(td);$('rows').append(row)}}
async function sessions(selectCurrent=false) {
 const old = $('sessions').value;
 const all = await api('/api/sessions');
 if (!all.includes(currentSession)) await state();
 $('sessions').replaceChildren(...all.map(name => new Option(name, name)));
 $('sessions').value = selectCurrent || !all.includes(old) ? currentSession : old;
 await records();
}
$('sessions').onchange=()=>task(records,'Loading saved measurements…');$('refresh').onclick=()=>task(async()=>{await state();await sessions();notice('Updated.');},'Refreshing…');
$('measure').onsubmit=e=>{e.preventDefault();const data=Object.fromEntries(new FormData(e.target));if($('capture').checked)data.capture=true;task(async()=>{const r=await api('/api/measure',data);show(r);await sessions(true);notice(r.error?`Test ${r.status}: ${r.error}`:`${r.test.toUpperCase()} finished: ${r.status}. Result saved.`);},'Measurement running… This may take a few minutes for long tests. WAN changes wait until it finishes.')};
$('wan').onsubmit=e=>{e.preventDefault();const data=Object.fromEntries(new FormData(e.target));data.action=e.submitter.value;task(async()=>{await api('/api/wan',data);await state();notice('WAN configuration updated.');},'Applying WAN settings…')};
task(async()=>{await state();await sessions(true);notice('Ready. Select a test and endpoints.');},'Connecting to the network…');

function drawTopology(state){for(const [key,shape] of Object.entries(state.wan)){const edge=$('edge-'+key);if(!edge)continue;const down=state.down_links.includes(key);edge.classList.toggle('down',down);$('status-'+key).textContent=`${key} · ${down?'DOWN':'UP'}`;$('shape-'+key).textContent=`${shape.bw} Mbps · ${shape.delay_ms} ms · ${shape.loss}% loss`;}}

function serviceResponse(record) {
 const m = record.metrics || {};
 if (record.status !== 'success') return record.error || record.status;
 switch (record.test) {
  case 'dns': return m.dns_name + ' → ' + m.dns_answer;
  case 'smtp': return 'Message accepted for ' + m.smtp_recipient;
  case 'http': return 'HTTP ' + m.http_status + ' · ' + m.response_bytes + ' bytes';
  case 'ftp': return m.response_bytes + ' bytes · transfer ' + fmt(m.ftp_transfer_ms) + ' ms';
  case 'db': return m.database_row;
  default: return '';
 }
}
function showServiceSuite(suite) {
 const rows = $('service-rows');
 rows.replaceChildren();
 for (const r of suite.results) {
  const row = document.createElement('tr');
  const labels = [r.test.toUpperCase(), r.source + ' → ' + r.destination, r.status,
                  fmt(r.metrics.service_time_ms), serviceResponse(r)];
  for (const label of labels) {
   const cell = document.createElement('td');
   cell.textContent = label;
   row.append(cell);
  }
  const file = r.saved_json.split('/').pop();
  row.insertCell().append(download(suite.session, file, 'JSON'));
  rows.append(row);
 }
 const passed = suite.results.filter(r => r.status === 'success').length;
 const status = passed + ' of ' + suite.results.length + ' service measurements succeeded from ' + suite.source + '.';
 $('service-status').textContent = status;
 $('service-download').replaceChildren(download(suite.session, suite.csv_file, 'Download service summary CSV'));
 $('service-output').hidden = false;
 show(suite.results[suite.results.length - 1]);
 return status;
}
$('services-form').onsubmit = event => {
 event.preventDefault();
 const source = event.target.elements.source.value;
 task(async () => {
  const suite = await api('/api/services', {source});
  const status = showServiceSuite(suite);
  await sessions(true);
  notice(status);
 }, 'Running five application services from ' + source + '…');
};
