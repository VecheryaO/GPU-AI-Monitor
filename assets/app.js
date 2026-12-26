'use strict';
const $=id=>document.getElementById(id);
const escapeHTML=v=>String(v??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt=(v,d=1)=>v==null||!Number.isFinite(Number(v))?'—':Number(v).toLocaleString('ru-RU',{maximumFractionDigits:d});
const dt=t=>t?new Date(t*1000).toLocaleString('ru-RU',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}):'—';
const seconds=s=>s==null?'—':s<60?Math.max(0,Math.round(s))+' с':s<3600?Math.floor(s/60)+' мин '+Math.round(s%60)+' с':Math.floor(s/3600)+' ч '+Math.floor(s%3600/60)+' мин';
const bytes=b=>b==null?'—':fmt(b/1073741824)+' ГБ';
const statuses={running:'Выполняется',starting:'Подготовка',waiting:'В очереди',completed:'Готово',error:'Ошибка',cancelled:'Отменено'};
const titles={windows:['Работа Windows','Процессы, ресурсы и предпочтение iGPU для обычной работы.'],sessions:['Сессии','Прошлые запуски и сохранённое состояние станции.'],overview:['Обзор','Ресурсы, генерации и состояние вашей станции.'],history:['История задач','Все генерации в одном месте. Найдите запуск и изучите результат.'],energy:['Энергия','Измеренный расход видеокарт и стоимость по вашему тарифу.'],events:['События','Важные изменения во время работы станции.'],settings:['Настройки','Источники данных, оформление и поведение приложения.']};
let state=null,settings={},page='overview',gpu='',metric='load',range=3600,loading=false,lastChart=0,offset=0,jobRows=[],jobCount=0,selectedDetail=null;
let archive=null,liveState=null,sessionRequest=0;
let chartPoints=[],lastEvents=0,native=!!window.chrome?.webview,showAllQueue=false;
const darkQuery=matchMedia('(prefers-color-scheme: dark)');
function theme(){document.documentElement.dataset.theme=settings.theme==='system'?(darkQuery.matches?'dark':'light'):(settings.theme||'dark');if(native)window.chrome.webview.postMessage({type:'theme',dark:document.documentElement.dataset.theme==='dark'});}
darkQuery.addEventListener('change',theme);
async function api(path,options){let r=await fetch(path,options);if(!r.ok){let data=await r.json().catch(()=>({error:'Ошибка '+r.status}));throw Error(data.error||r.status);}return r.json();}
function empty(text,icon='\uE73E'){return '<div class="empty"><span class="empty-icon" aria-hidden="true">'+icon+'</span>'+escapeHTML(text)+'</div>';}
function table(head,rows){return '<div class="table-scroll"><table><thead><tr>'+head.map(x=>'<th scope="col">'+x+'</th>').join('')+'</tr></thead><tbody>'+rows.join('')+'</tbody></table></div>';}
function healthTag(j){let labels={suspected_hang:'Возможно зависание',no_progress:'Долго без прогресса',unknown:'Прогресс недоступен'};return (j.cancel_requested_at?'<span class="tag error">'+(state.updated-j.cancel_requested_at>15?'Остановка задерживается':'Остановка запрошена')+'</span>':'')+(labels[j.health]?'<span class="tag '+(j.health==='suspected_hang'?'error':'')+'" title="'+escapeHTML(j.health_reason)+'">'+labels[j.health]+'</span>':'');}
function tag(status){let c=status==='error'?'error':status==='completed'?'good':status==='running'?'good':'';return '<span class="tag '+c+'">'+escapeHTML(statuses[status]||status)+'</span>';}
function nav(name){
  if(!titles[name])return;if(archive&&name!=='overview')leaveArchive();page=name;
  document.querySelectorAll('.page').forEach(e=>e.classList.toggle('hidden',e.id!==name));
  document.querySelectorAll('.nav').forEach(e=>{let active=e.dataset.page===name;e.classList.toggle('active',active);if(active)e.setAttribute('aria-current','page');else e.removeAttribute('aria-current');});
  $('pageTitle').textContent=titles[name][0];$('pageSubtitle').textContent=titles[name][1];
  if(name==='sessions')loadSessions().catch(showError);if(name==='history')loadJobs().catch(showError);if(name==='energy')loadEnergy().catch(showError);if(name==='events')renderEvents();
  if(name==='overview'){renderOverview();loadChart().catch(showError);}
  if(name==='windows'){loadDesktop().catch(showError);loadWindows().catch(showError);}
}
document.querySelectorAll('.nav').forEach(b=>{b.setAttribute('aria-label',titles[b.dataset.page][0]);b.title=titles[b.dataset.page][0];b.addEventListener('click',()=>nav(b.dataset.page));});
function showError(error){$('connection').classList.remove('hidden');$('connection').textContent=error.message||String(error);}
function metricCard(label,value,note,glyph,percent){return '<article class="metric"><div class="metric-label"><span class="glyph" aria-hidden="true">'+glyph+'</span>'+label+'</div><div class="metric-value">'+value+'</div><div class="metric-note">'+escapeHTML(note)+'</div>'+(percent==null?'':'<div class="mini-track"><progress max="100" value="'+Math.max(0,Math.min(100,percent))+'" aria-label="'+label+'"></progress></div>')+'</article>';}
function gpuOptions(){
  let gpus=state?.gpus||[];if(!gpus.some(g=>g.uuid===gpu))gpu=gpus[0]?.uuid||'';
  let opts=gpus.map((g,i)=>'<option value="'+escapeHTML(g.uuid)+'">GPU '+i+' · '+escapeHTML(g.name)+'</option>').join('');
  if($('gpuSelect').innerHTML!==opts)$('gpuSelect').innerHTML=opts;
  $('gpuSelect').hidden=gpus.length<2;$('gpuSelect').value=gpu;$('gpuSelect').disabled=gpus.length<2;
}
function queueStop(j,i){
  if(archive||!['running','starting','waiting'].includes(j.status))return '';
  let disabled=state?.restored_session||!j.can_cancel||j.cancel_requested_at;
  let reason=state?.restored_session?'Ожидаем текущие данные':j.cancel_requested_at?'Остановка уже запрошена':!j.can_cancel?(j.cancel_reason||'Остановка недоступна: проверьте текущую очередь'):'Остановить только эту задачу';
  return '<div><button class="danger-button queue-stop" data-stop="'+i+'" '+(disabled?'disabled':'')+' title="'+escapeHTML(reason)+'" aria-label="Остановить задачу '+escapeHTML(j.job_id??j.id)+'">'+(j.cancel_requested_at?'Остановка запрошена':'Остановить')+'</button>'+(j.can_force?'<button class="danger-button queue-stop" data-force="'+i+'">Завершить…</button>':'')+(j.can_restart_job?'<button class="queue-stop" data-repeat="'+i+'">Перезапустить задание…</button>':'')+'</div>';
}
function renderOverview(){
  if(!state)return;gpuOptions();let g=(state.gpus||[]).find(g=>g.uuid===gpu)||{},h=state.host||{};
  $('gpuName').textContent=g.name||'Данные NVIDIA недоступны';
  let mem=g.memory_total?100*g.memory_used/g.memory_total:null;
  $('metrics').innerHTML=metricCard('Загрузка GPU',fmt(g.load)+' <small>%</small>',g.pstate?'Состояние '+g.pstate:'Ожидание измерений','\uE9D9',g.load)+
    metricCard('Видеопамять',fmt(g.memory_used==null?null:g.memory_used/1024)+' <small>/ '+fmt(g.memory_total==null?null:g.memory_total/1024)+' ГБ</small>',g.memory_total?'Свободно '+fmt((g.memory_total-g.memory_used)/1024)+' ГБ':'Объём недоступен','\uE950',mem)+
    metricCard('Температура',fmt(g.temperature,0)+' <small>°C</small>',g.fan!=null?'Вентилятор · '+fmt(g.fan,0)+' %':'Вентилятор · нет данных','\uE9CA',g.temperature)+
    metricCard('Мощность',fmt(g.power)+' <small>Вт</small>','Пик '+fmt(g.peak_power)+' Вт · лимит '+fmt(g.power_limit,0)+' Вт','\uE945',g.power_limit&&g.power!=null?100*g.power/g.power_limit:null);
  let vramCard=$('metrics').children[1];vramCard.insertAdjacentHTML('beforeend','<button class="memory-link" id="showGpuMemory">По процессам…</button>');$('showGpuMemory').addEventListener('click',()=>openMemory('gpu'));
  let allJobs=state.jobs||[],jobs=showAllQueue?allJobs:allJobs.slice(0,3),running=allJobs.filter(j=>j.status==='running');$('queueCount').textContent=allJobs.length;
  const setup=!archive&&!state.restored_session&&!allJobs.length&&!settings.ports?.length&&!settings.bionic_path;
  $('sourceSetup').classList.toggle('hidden',!setup);
  $('queue').hidden=setup;
  $('runningCount').textContent=running.length?running.length+' в работе':jobs.length?'Ожидают запуска':setup?'Не подключено':'Нет активных задач';$('runningCount').className='tag '+(running.length?'good':'');
  $('queue').innerHTML=jobs.length?'<div class="queue-scroll">'+jobs.map((j,i)=>'<div class="queue-row"><span class="queue-number">'+String(i+1).padStart(2,'0')+'</span><div><button class="task-link task-title" data-active="'+i+'">'+escapeHTML(j.model)+'</button><div class="task-subtitle">'+escapeHTML(j.prefix||j.id)+'</div></div><div>'+tag(j.status)+healthTag(j)+'<div class="task-subtitle">'+escapeHTML(j.source)+' · '+escapeHTML(j.port||'CUDA FIFO')+'</div>'+queueStop(j,i)+'</div><div class="task-progress">'+(j.progress?fmt(j.progress.percent,0)+' % · '+j.progress.step+' / '+j.progress.steps:'<span>'+escapeHTML(j.phase||'Ожидает запуска')+'</span>')+(j.progress?'<progress max="100" value="'+Number(j.progress.percent)+'" aria-label="Шаги узла"></progress>':'')+(j.no_progress_seconds!=null&&j.health!=='active'?'<div class="task-subtitle">Без изменений '+seconds(j.no_progress_seconds)+'</div>':'')+'<div class="task-subtitle">'+(j.started?(j.observed?'Наблюдаем ≥ ':'В работе ')+seconds(state.updated-j.started):'Отправлено '+dt(j.created))+(j.eta?'<br>Осталось ≈ '+seconds(j.eta.low_seconds)+' – '+seconds(j.eta.high_seconds):'')+'</div></div></div>').join('')+'</div>'+(allJobs.length>3?'<button class="queue-more" id="toggleQueue">'+(showAllQueue?'Свернуть':'Показать все '+allJobs.length+' задач')+'</button>':''):empty('Очередь свободна. Новые задачи появятся здесь.');
  const resident=(state.ai_executors||[]).filter(p=>p.memory_bytes>0&&!allJobs.some(j=>j.key===p.job_key||(p.port&&j.status!=='waiting'&&String(j.port)===String(p.port))));
  if(resident.length&&!running.length)$('runningCount').textContent='Занято '+memoryBytes(resident.reduce((sum,p)=>sum+p.memory_bytes,0))+' VRAM';
  $('residentModels').innerHTML=resident.length?'<h3>Занимают видеопамять вне активных заданий</h3>'+table(['Модель / исполнитель','PID','VRAM','Действие'],resident.map((p,i)=>'<tr><td>'+escapeHTML(p.model||p.kind)+'<small>'+escapeHTML(p.name)+(p.model?'':' · имя модели недоступно')+'</small><span class="tag">Память занята</span></td><td>'+p.pid+'</td><td>'+memoryBytes(p.memory_bytes)+'</td><td><button class="danger-button" data-resident="'+i+'" '+(archive||state.restored_session?'disabled':'')+'>Завершить…</button></td></tr>'))+'<p class="footnote">Память включает модели, контекст и кэш исполнителя. Эти процессы не занимают место в FIFO. Завершение исполнителя освобождает его память и прерывает все его запросы.</p>':'';
  $('residentModels').querySelectorAll('[data-resident]').forEach(b=>b.addEventListener('click',()=>{const p=resident[Number(b.dataset.resident)];(p.port?confirmExecutor('kill',null,p.port):confirmAIExecutor('kill',p)).catch(showError);}));
  if($('toggleQueue'))$('toggleQueue').addEventListener('click',()=>{showAllQueue=!showAllQueue;renderOverview();});
  $('queue').querySelectorAll('[data-repeat]').forEach(b=>b.addEventListener('click',()=>confirmExecutor('restart_job',jobs[Number(b.dataset.repeat)]).catch(showError)));
  $('queue').querySelectorAll('[data-force]').forEach(b=>b.addEventListener('click',()=>confirmExecutor('kill',jobs[Number(b.dataset.force)]).catch(showError)));
  $('queue').querySelectorAll('[data-stop]').forEach(b=>b.addEventListener('click',()=>confirmStop(jobs[Number(b.dataset.stop)])));
  $('queue').querySelectorAll('[data-active]').forEach(b=>b.addEventListener('click',()=>detail(jobs[Number(b.dataset.active)])));
  $('services').innerHTML=(state.services||[]).map(s=>'<div class="service"><span>ComfyUI <strong>:'+s.port+'</strong></span><span class="service-status '+(s.online?'':'off')+'">'+(s.control_state==='restarting'?'Перезапускается…':s.online?'● Доступен':'○ Нет связи')+'</span>'+(!archive&&!state.restored_session?'<button data-restart="'+s.port+'">Перезапустить…</button>':'')+'</div>').join('');
  if(!archive&&!state.services?.length&&!settings.ports?.length)$('services').textContent='Опрос ComfyUI отключён';
  $('services').querySelectorAll('[data-restart]').forEach(b=>b.addEventListener('click',()=>confirmExecutor('restart',null,Number(b.dataset.restart)).catch(showError)));
  $('host').innerHTML=[['CPU',fmt(h.cpu,0)+' %'],['Память RAM',fmt(h.ram_percent,0)+' %'],['RAM занято',bytes(h.ram_used)],['Свободно на диске',bytes(h.disk_free)]].map(([k,v])=>'<div class="host-item"><span>'+k+'</span><strong>'+v+'</strong></div>').join('');
  $('host').insertAdjacentHTML('beforeend','<button class="memory-link" id="showRamMemory">RAM по процессам…</button>');$('showRamMemory').addEventListener('click',()=>openMemory('ram'));
  const processes=state.ai_executors||[];
  $('processes').innerHTML=processes.length?table(['ИИ-исполнитель','PID','VRAM','RAM','Управление'],processes.map((p,i)=>'<tr><td>'+escapeHTML(p.kind)+'<small>'+escapeHTML(p.name)+(p.job_key?' · CUDA FIFO':p.port?' · ComfyUI :'+p.port:' · вне CUDA FIFO')+'</small></td><td>'+p.pid+'</td><td>'+memoryBytes(p.memory_bytes)+'</td><td>'+memoryBytes(p.ram_bytes)+'</td><td><button class="danger-button" data-ai-kill="'+i+'" '+(archive||state.restored_session?'disabled':'')+'>Завершить…</button> <button data-ai-restart="'+i+'" '+(archive||state.restored_session||(!p.can_restart&&!p.port&&!p.job_key)?'disabled':'')+' title="'+escapeHTML(p.reason||'Перезапустить ИИ-исполнитель')+'">Перезапустить…</button></td></tr>')):empty('Локальные ИИ-исполнители GPU сейчас не обнаружены.','\uE950');
  const controlAI=(operation,p)=>{const job=p.job_key?(state.jobs||[]).find(j=>j.key===p.job_key):null;if(job)return confirmExecutor(operation==='restart'?'restart_job':'kill',job);if(p.port)return confirmExecutor(operation,null,p.port);return confirmAIExecutor(operation,p);};
  $('processes').querySelectorAll('[data-ai-kill]').forEach(b=>b.addEventListener('click',()=>controlAI('kill',processes[Number(b.dataset.aiKill)]).catch(showError)));
  $('processes').querySelectorAll('[data-ai-restart]').forEach(b=>b.addEventListener('click',()=>controlAI('restart',processes[Number(b.dataset.aiRestart)]).catch(showError)));

}
function renderConnection(){
  if(archive){$('sideStatus').textContent='Просмотр сохранённой сессии';$('sideDot').className='status-dot';$('updated').textContent='Снимок '+dt(state.updated);$('connection').classList.add('hidden');$('footerStatus').textContent='Сохранённые данные';return;}
  let age=state?.updated?Date.now()/1000-state.updated:Infinity;
  let stale=age>Math.max(10,(settings.interval||2)*3);
  $('sideDot').className='status-dot '+(stale?'bad':'good');$('sideStatus').textContent=stale?'Нет свежих данных':'Монитор работает';
  $('updated').textContent=state?.updated?'Обновлено '+new Date(state.updated*1000).toLocaleTimeString('ru-RU'):'Сбор данных…';
  let problems=[];if(state?.restored_session)problems.push('Восстановлена прошлая сессия. Ожидаем текущие измерения.');if(stale)problems.push('Данные устарели. Последнее измерение: '+dt(state?.updated)+'.');
  if(state?.gpu_error)problems.push('GPU: '+state.gpu_error);if(state?.error)problems.push(state.error);
  if(settings.tariff_until&&new Date(settings.tariff_until+'T23:59:59')<new Date())problems.push('Срок тарифа истёк. Обновите его в настройках.');
  $('connection').textContent=problems.join(' ');$('connection').classList.toggle('hidden',!problems.length);
  $('footerStatus').textContent=stale?'Ожидание связи':'Все данные остаются на этом компьютере';
}
async function refresh(){
  if(loading)return;loading=true;
  try{
    liveState=await api('/api/status');if(archive)return;state=liveState;renderConnection();
    if(page==='overview')renderOverview();if($('memoryDialog').open)renderMemory();if(page==='events')renderEvents();
    $('eventBadge').textContent=(state.events||[]).filter(e=>e.kind==='warning'||e.kind==='error').length||'';
    if(page==='overview'&&Date.now()-lastChart>15000)await loadChart();
    if(native)window.chrome.webview.postMessage({type:'status',load:state.gpus?.[0]?.load,temperature:state.gpus?.[0]?.temperature});
  }catch(e){renderConnection();showError(Error('Нет связи с монитором. Повторное подключение выполняется автоматически.'));$('sideStatus').textContent='Нет связи';$('sideDot').className='status-dot bad';}
  finally{loading=false;}
}
$('refresh').addEventListener('click',()=>{lastChart=0;refresh();if(page==='sessions')loadSessions().catch(showError);if(page==='history')loadJobs().catch(showError);if(page==='energy')loadEnergy().catch(showError);});
$('gpuSelect').addEventListener('change',()=>{gpu=$('gpuSelect').value;renderOverview();loadChart().catch(showError);});
$('chartRange').addEventListener('change',()=>{range=Number($('chartRange').value);loadChart().catch(showError);});
document.querySelectorAll('[data-metric]').forEach(b=>b.addEventListener('click',()=>{metric=b.dataset.metric;document.querySelectorAll('[data-metric]').forEach(x=>x.classList.toggle('selected',x===b));drawChart();}));
async function loadChart(){
  let end=archive?archive.snapshot.updated:Date.now()/1000,start=archive?Math.max(archive.started,end-range):end-range;let params=new URLSearchParams({start,end});if(gpu)params.set('gpu',gpu);
  let selection=archive?.id;let data=await api('/api/history?'+params);if(selection!==archive?.id)return;chartPoints=data.points;lastChart=Date.now();$('exportMetrics').href='/api/export?'+params;drawChart();
}
function drawChart(){
  let unit={load:'%',memory_used:'ГБ',temperature:'°C',power:'Вт'}[metric];
  const val=p=>p[metric]==null?null:metric==='memory_used'?p[metric]/1024:p[metric];
  let values=chartPoints.map(val).filter(v=>v!=null);let points=chartPoints;
  $('chartSubtitle').textContent=({load:'Загрузка',memory_used:'Видеопамять',temperature:'Температура',power:'Мощность'}[metric])+' · '+(archive?'сохранённая сессия':range===3600?'последний час':range===86400?'последние сутки':'последняя неделя');
  if(!values.length){$('chart').innerHTML=empty('История появится после первых измерений.','\uE9D9');$('chartStats').textContent='Нет измерений';return;}
  let max=metric==='load'?100:Math.max(1,...values)*1.15,min=0,W=620,H=165,L=38,R=12,T=12,B=27;
  let end=archive?archive.snapshot.updated:Date.now()/1000,start=archive?Math.max(archive.started,end-range):end-range,span=Math.max(1,end-start),x=t=>L+(t-start)/span*(W-L-R),y=v=>H-B-(v-min)/(max-min)*(H-T-B);
  let grid=[0,.5,1].map(n=>{let v=max*n;return '<line class="gridline" x1="'+L+'" x2="'+(W-R)+'" y1="'+y(v)+'" y2="'+y(v)+'"/><text x="'+(L-7)+'" y="'+(y(v)+3)+'" text-anchor="end">'+fmt(v,0)+'</text>';}).join('');
  let path='',last=null;const gap=Math.max(30,range/900*2);
  for(let p of points){let v=val(p);if(v==null){last=null;continue;}let join=last!=null&&p.ts-last<=gap;path+=(join?' L':' M')+x(p.ts).toFixed(1)+','+y(v).toFixed(1);last=p.ts;}
  let axis=[0,.5,1].map(n=>{let t=start+n*span;return '<text x="'+x(t)+'" y="'+(H-4)+'" text-anchor="'+(n===0?'start':n===1?'end':'middle')+'">'+new Date(t*1000).toLocaleString('ru-RU',range>86400?{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}:{hour:'2-digit',minute:'2-digit'})+'</text>';}).join('');
  let relevant=(state?.events||[]).filter(e=>e.ts>=start&&e.ts<=end).slice(0,20);
  let events=relevant.map(e=>'<circle cx="'+x(e.ts)+'" cy="'+(H-B)+'" r="3" fill="var(--warning)"><title>'+escapeHTML(e.message)+'</title></circle>').join('');
  $('chart').innerHTML='<svg role="img" aria-label="'+escapeHTML($('chartSubtitle').textContent)+'. Минимум '+fmt(Math.min(...values))+', максимум '+fmt(Math.max(...values))+' '+unit+'" viewBox="0 0 '+W+' '+H+'" preserveAspectRatio="none">'+grid+'<path class="plotline" d="'+path+'"/>'+events+axis+'</svg>';
  $('chartStats').textContent='Мин '+fmt(Math.min(...values))+' · Макс '+fmt(Math.max(...values))+' · Среднее '+fmt(values.reduce((a,b)=>a+b,0)/values.length)+' '+unit;
}
function jobParams(){let p=new URLSearchParams({q:$('jobSearch').value,status:$('jobStatus').value,port:$('jobPort').value,limit:50,offset});if($('jobFrom').value)p.set('start',new Date($('jobFrom').value+'T00:00:00').getTime()/1000);if($('jobTo').value)p.set('end',new Date($('jobTo').value+'T23:59:59').getTime()/1000);return p;}
let jobRequest=0;
async function loadJobs(){
  const request=++jobRequest;let params=jobParams(),data=await api('/api/jobs?'+params);if(request!==jobRequest)return;
  jobRows=data.items;jobCount=data.total;
  $('jobTable').innerHTML=data.items.length?table(['Модель / задание','job_id','Статус','Сервис / автор','Завершение','Длительность'],data.items.map((j,i)=>'<tr><td><button class="task-link" data-detail="'+i+'">'+escapeHTML(j.model)+'</button><small>'+escapeHTML(j.prefix||j.id)+'</small></td><td class="job-id">'+escapeHTML(j.job_id??j.id)+'</td><td>'+tag(j.status)+'</td><td>'+escapeHTML(j.port||'CUDA FIFO')+'<small>'+escapeHTML(j.source)+'</small></td><td>'+dt(j.finished)+'</td><td>'+seconds(j.duration_seconds??(j.finished&&j.started?j.finished-j.started:null))+'</td></tr>')):empty('Задания по выбранным условиям не найдены.','\uE721');
  $('jobTable').querySelectorAll('[data-detail]').forEach(b=>b.addEventListener('click',()=>detail(jobRows[Number(b.dataset.detail)])));
  $('jobTotal').textContent=jobCount?`${offset+1}–${Math.min(offset+50,jobCount)} из ${jobCount}`:'0 заданий';$('prevJobs').disabled=offset===0;$('nextJobs').disabled=offset+50>=jobCount;
  params.delete('offset');params.delete('limit');params.set('type','jobs');$('exportJobs').href='/api/export?'+params;
}
let debounce;['jobSearch','jobStatus','jobPort','jobFrom','jobTo'].forEach(id=>$(id).addEventListener(id==='jobSearch'?'input':'change',()=>{offset=0;clearTimeout(debounce);debounce=setTimeout(()=>loadJobs().catch(showError),200);}));
$('prevJobs').addEventListener('click',()=>{offset=Math.max(0,offset-50);loadJobs().catch(showError);});$('nextJobs').addEventListener('click',()=>{offset+=50;loadJobs().catch(showError);});
function detail(j){
  selectedDetail=j;let duration=j.duration_seconds??(j.finished&&j.started?j.finished-j.started:null);
  let fields=[['Модель',j.model],['Статус',statuses[j.status]||j.status],['Источник',j.source],['Сервис',j.port||'CUDA FIFO'],[j.observed?'Первое наблюдение':'Запуск',dt(j.started)],['Завершение',dt(j.finished)],['Длительность',seconds(duration)],['job_id',j.job_id??j.id],['prompt_id ComfyUI',j.prompt_id],['Повтор задания',j.restarted_from],['Текущий узел',j.current_node],['Последний прогресс',dt(j.last_progress_at)]];
  $('jobDetail').innerHTML='<div class="detail-grid">'+fields.map(([k,v])=>'<div><small>'+k+'</small><span>'+escapeHTML(v)+'</span></div>').join('')+'</div>'+(j.error?'<div class="notice bad-text">'+escapeHTML(j.error)+'</div>':'')+(j.caption?'<h3>Промпт</h3><div class="detail-prompt">'+escapeHTML(j.caption)+'</div>':'')+(j.energy?'<p>Энергия всех GPU за интервал: '+fmt(j.energy.kwh,5)+' кВт·ч. Включает параллельную нагрузку; покрытие: '+escapeHTML(Object.entries(j.energy.measured_seconds_by_gpu||{}).map(([k,v])=>k.slice(0,12)+' · '+seconds(v)).join(', ')||'нет измерений')+'.</p>':'')+(j.eta?'<p>Оценка по '+j.eta.samples+' сопоставимым запускам: осталось '+seconds(j.eta.low_seconds)+' – '+seconds(j.eta.high_seconds)+'.</p>':'<p>Прогноз появится после пяти сопоставимых запусков с точным временем начала.</p>')+'<div class="output-images">'+(j.outputs||[]).slice(0,12).map(a=>{let url='/api/asset?'+new URLSearchParams({port:j.port,filename:a.filename,subfolder:a.subfolder||'',type:a.type||'output'});return a.kind==='images'?'<a href="'+escapeHTML(url)+'" target="_blank" rel="noopener"><img loading="lazy" src="'+escapeHTML(url)+'" alt="'+escapeHTML(a.filename)+'"></a>':'<a class="button" href="'+escapeHTML(url)+'">'+escapeHTML(a.filename)+'</a>';}).join('')+'</div>';
  $('jobDetail').querySelectorAll('a').forEach(a=>{a.removeAttribute('target');a.setAttribute('download','');a.title='Сохранить результат';});
  $('jobDetail').insertAdjacentHTML('afterbegin','<div class="task-health">'+healthTag(j)+(j.health_reason?'<p>'+escapeHTML(j.health_reason)+(j.no_progress_seconds!=null?' Без изменений: '+seconds(j.no_progress_seconds)+'.':'')+'</p>':'')+'</div>');
  if(!archive&&!state?.restored_session&&['running','starting','waiting'].includes(j.status)){$('jobDetail').insertAdjacentHTML('beforeend',j.can_cancel&&!j.cancel_requested_at?'<button class="danger-button" id="stopTask">Остановить задачу…</button>':'<p class="footnote">'+(j.cancel_requested_at?'Остановка уже запрошена. Если узел не реагирует, дождитесь его завершения и проверьте ComfyUI.':escapeHTML(j.cancel_reason||'Остановка недоступна: проверьте текущую очередь.'))+'</p>');if($('stopTask'))$('stopTask').addEventListener('click',()=>confirmStop(j));}
  if(!archive&&!state?.restored_session&&(state.cuda_fifo_revision||0)>=2&&(j.key?.startsWith('bionic:')||j.prompt_id)){
    $('jobDetail').insertAdjacentHTML('beforeend','<button id="restartJob" class="button">Перезапустить задание…</button>');$('restartJob').addEventListener('click',()=>confirmExecutor('restart_job',j).catch(showError));
  }
  $('jobDetail').insertAdjacentHTML('beforeend','<h3>Журнал остановок</h3><div id="taskActions">Загрузка…</div>');
  if(archive)$('taskActions').innerHTML=actionTable((state.actions||[]).filter(a=>a.key===j.key));
  else api('/api/actions?'+new URLSearchParams({key:j.key})).then(d=>{if(selectedDetail?.key===j.key&&$('taskActions'))$('taskActions').innerHTML=actionTable(d.items);}).catch(e=>{if($('taskActions'))$('taskActions').textContent=e.message;});
  if(!archive&&!state?.restored_session&&j.can_force&&['running','starting','waiting'].includes(j.status)){$('jobDetail').insertAdjacentHTML('beforeend','<button id="forceTask" class="danger-button">Завершить процесс задачи…</button>');$('forceTask').addEventListener('click',()=>confirmExecutor('kill',j).catch(showError));}
  $('jobDialog').showModal();
}
$('closeDialog').addEventListener('click',()=>$('jobDialog').close());$('jobDialog').addEventListener('click',e=>{if(e.target===$('jobDialog')){let r=$('jobDialog').getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)$('jobDialog').close();}});
function monthName(m){return new Date(m.start*1000).toLocaleDateString('ru-RU',{month:'long',year:'numeric',timeZone:'Europe/Moscow'});}
function configure(field){
  nav('settings');
  const input=$('settingsForm').elements.namedItem(field);
  input.scrollIntoView({block:'center'});input.focus({preventScroll:true});
}
$('setupPorts').addEventListener('click',()=>configure('ports'));
function coverageText(m){return (m.first_recorded_day?'Измерения с '+m.first_recorded_day.split('-').reverse().join('.')+'. ':'Измерений пока нет. ')+fmt(m.measured_seconds/3600,1)+' ч измерений · '+m.recorded_days+' дней с данными · покрытие '+fmt(m.coverage*100,1)+' %. '+(m.partial?'Учёт неполный: интервалы без измерений не включены. ':'')+(m.tariff==null?'Укажите тариф в настройках для расчёта стоимости.':'Стоимость только GPU по текущему тарифу '+fmt(m.tariff,4)+' '+m.currency+'/кВт·ч.')+(m.overlapping_archives?' Пересекающиеся архивные счётчики учтены один раз.':'');}
async function loadMonthOverview(){
  let data=await api('/api/energy'),m=data.month;if(!m)return;
  const panel=$('monthOverview');
  if(!$('openMonthly')){
    panel.innerHTML='<div><h2 id="monthTitle"></h2><p id="monthNote"></p></div><strong id="monthUse"></strong><strong id="monthCost"></strong><button id="setupTariff">Указать тариф</button><button id="openMonthly">Подробнее</button>';
    $('setupTariff').addEventListener('click',()=>configure('tariff'));
    $('openMonthly').addEventListener('click',()=>{$('energyMonth').value=panel.dataset.month;nav('energy');});
  }
  panel.dataset.month=m.month;
  $('monthTitle').textContent=monthName(m);
  $('monthNote').textContent='Все GPU · '+(m.measured_seconds?fmt(m.measured_seconds/3600,1)+' ч измерений'+(m.partial?' · неполный учёт':''):'ожидаем измерения');
  $('monthUse').textContent=m.measured_seconds?fmt(m.kwh,4)+' кВт·ч':'— кВт·ч';
  $('monthCost').hidden=m.tariff==null;
  $('monthCost').textContent=m.measured_seconds?'≈ '+fmt(m.cost,2)+' '+m.currency:'—';
  $('setupTariff').hidden=m.tariff!=null;
}
let energyRequest=0;
async function loadEnergy(){
  const request=++energyRequest;
  let value=$('energyMonth').value,d=await api('/api/energy'+(value?'?month='+encodeURIComponent(value):'')),m=d.month;if(request!==energyRequest||!m)return;
  if(!value)$('energyMonth').value=m.month;
  $('energyMetrics').innerHTML=metricCard('Расход за месяц',fmt(m.kwh,4)+' <small>кВт·ч</small>',monthName(m),'\uE945')+metricCard('Стоимость за месяц',m.cost==null||!m.measured_seconds?'—':'≈ '+fmt(m.cost,2)+' <small>'+escapeHTML(m.currency)+'</small>',m.cost==null?'Тариф не задан':'Тариф '+fmt(m.tariff,4)+' / кВт·ч','\uE8D4')+metricCard('Покрытие измерениями',fmt(m.coverage*100,1)+' <small>%</small>',fmt(m.measured_seconds/3600,1)+' ч · '+m.recorded_days+' дней с данными','\uE787');
  $('energyCoverage').textContent=coverageText(m);
  let bars=m.days,max=Math.max(.001,...bars.map(v=>v.kwh||0));
  $('energyChart').innerHTML=bars.length?bars.map(v=>'<div class="bar-column"><span class="bar-value">'+(v.kwh==null?'—':fmt(v.kwh,3))+'</span><svg height="'+(v.kwh==null?1:Math.max(3,v.kwh/max*100))+'" viewBox="0 0 40 100" preserveAspectRatio="none" role="img" aria-label="'+v.date+': '+(v.kwh==null?'нет измерений':fmt(v.kwh,4)+' кВт·ч')+'"><rect width="40" height="100" rx="3" fill="var(--accent)" opacity=".75"/></svg><small>'+v.date.slice(8)+'</small></div>').join(''):empty('Нет измерений за выбранный месяц.');
  $('energyTable').innerHTML=table(['Дата','Расход GPU','Стоимость по текущему тарифу','Время измерений'],m.days.slice().reverse().map(v=>'<tr><td>'+v.date+'</td><td>'+(v.kwh==null?'Нет измерений':fmt(v.kwh,5)+' кВт·ч')+'</td><td>'+(v.cost==null?'—':'≈ '+fmt(v.cost,2)+' '+escapeHTML(m.currency))+'</td><td>'+seconds(v.measured_seconds)+'</td></tr>'));
}
$('energyMonth').addEventListener('change',()=>loadEnergy().catch(showError));

const actionStates={force_sending:'Принудительная остановка',force_killed:'Процесс завершён ОС',restarting:'ComfyUI запускается',restarted:'ComfyUI снова отвечает',force_failed:'Завершение не выполнено',restart_failed:'Ошибка восстановления',sending:'Проверка / отправка',accepted:'Ожидаем завершения',unknown:'Ответ не получен',unconfirmed:'Итог не подтверждён',rejected:'Не отправлено / отклонено',cancelled:'Отменено',completed:'Успела завершиться',error:'Завершилась с ошибкой'};
function actionTable(items){return items?.length?table(['Запрос','job_id / prompt_id','Результат'],items.map(a=>'<tr><td>'+dt(a.requested)+'</td><td class="job-id">'+escapeHTML(a.job_id||a.key)+'<small>'+escapeHTML(a.prompt_id||'До передачи в ComfyUI')+'</small></td><td>'+escapeHTML(actionStates[a.state]||a.state)+'<small>'+escapeHTML(a.message)+'</small><small>Обновлено: '+dt(a.updated)+'</small></td></tr>')):empty('Запросов остановки пока нет.');}
function renderEvents(){
  $('actionList').innerHTML=actionTable(state?.actions||[]);
  let events=state?.events||[];let icons={task:'\uE73E',queue:'\uE8A5',service:'\uE839',warning:'\uE7BA',error:'\uEA39',recovery:'\uE73E'};
  $('eventList').innerHTML=events.length?events.map(e=>'<div class="event-row '+escapeHTML(e.kind)+'"><span class="event-glyph" aria-hidden="true">'+(icons[e.kind]||'\uE946')+'</span><div><p>'+escapeHTML(e.message)+'</p><small>'+dt(e.ts)+'</small></div></div>').join(''):empty('Здесь появятся завершения задач и изменения состояния.','\uE7F4');
}
function fillSettings(){
  for(let [k,v]of Object.entries(settings)){let el=$('settingsForm').elements.namedItem(k);if(!el)continue;el.setAttribute('aria-label',el.closest('.setting-row')?.querySelector('strong')?.textContent||k);if(el.type==='checkbox')el.checked=v;else el.value=k==='ports'?v.join(', '):v;}
  $('jobPort').innerHTML='<option value="">Все сервисы</option>'+(settings.ports||[]).map(p=>'<option>'+p+'</option>').join('');syncSwitches();theme();
}
function syncSwitches(){document.querySelectorAll('.switch input').forEach(el=>{el.setAttribute('aria-label',el.closest('.setting-row')?.querySelector('strong')?.textContent||el.id);el.nextElementSibling.textContent=el.checked?'Вкл.':'Выкл.';});}
document.querySelectorAll('.switch input').forEach(el=>el.addEventListener('change',syncSwitches));
$('settingsForm').addEventListener('submit',async e=>{
  e.preventDefault();let data={};
  for(let key of Object.keys(settings)){if(key==='version')continue;let el=e.target.elements.namedItem(key);if(!el)continue;data[key]=el.type==='checkbox'?el.checked:el.type==='number'?(el.value===''?null:Number(el.value)):key==='ports'?el.value.split(',').map(s=>s.trim()).filter(Boolean).map(Number):el.value;}
  try{settings=await api('/api/settings',{method:'POST',headers:{'Content-Type':'application/json','X-GPU-Monitor':'1'},body:JSON.stringify(data)});fillSettings();loadMonthOverview().catch(showError);$('saveStatus').textContent='Настройки сохранены';setTimeout(()=>$('saveStatus').textContent='',4000);await refresh();}
  catch(err){$('saveStatus').textContent='Не сохранено: '+err.message;}
});
if(native){document.querySelectorAll('.native-setting').forEach(e=>e.classList.remove('hidden'));window.chrome.webview.addEventListener('message',e=>{if(e.data.type==='nativeSettings'){$('autostart').checked=e.data.autostart;$('alwaysOnTop').checked=e.data.alwaysOnTop;syncSwitches();}});['autostart','alwaysOnTop'].forEach(id=>$(id).addEventListener('change',()=>window.chrome.webview.postMessage({type:id,value:$(id).checked})));window.chrome.webview.postMessage({type:'getNativeSettings'});}



let memoryMode='gpu',memoryAll=false;
const memoryBytes=v=>v==null?'Недоступно':v>=1073741824?fmt(v/1073741824,2)+' ГиБ':fmt(v/1048576,1)+' МиБ';
function openMemory(mode){memoryMode=mode;memoryAll=false;$('memorySearch').value='';renderMemory();$('memoryDialog').showModal();}
function renderMemory(){
  let sample=state?.process_memory,rows=sample?.items||[],query=$('memorySearch').value.trim().toLocaleLowerCase();
  $('memoryTitle').textContent=memoryMode==='gpu'?'Видеопамять по процессам':'Оперативная память по процессам';
  document.querySelectorAll('[data-memory-mode]').forEach(b=>b.classList.toggle('selected',b.dataset.memoryMode===memoryMode));
  if(memoryMode==='gpu')rows=rows.filter(p=>(p.gpu_dedicated_bytes||0)>0||(p.gpu_shared_bytes||0)>0);
  if(query)rows=rows.filter(p=>p.name.toLocaleLowerCase().includes(query)||String(p.pid).includes(query));
  let key=memoryMode==='gpu'?'gpu_dedicated_bytes':'ram_bytes';rows=rows.slice().sort((a,b)=>(b[key]||0)-(a[key]||0));
  let shown=memoryAll?rows:rows.slice(0,20);
  $('memoryInfo').textContent=(archive?'Снимок сессии. ':'')+(sample?.updated?'Измерено '+dt(sample.updated)+'. ':'')+(memoryMode==='gpu'?'Все видеокарты Windows. Выделенная память и общая память GPU учитываются отдельно.':'RAM — рабочий набор процесса. Private — выделенная частная память, часть которой может находиться в файле подкачки.');
  $('memoryIssue').textContent=sample?.gpu_error||(!sample?'Детализация ещё не получена; обновляется каждые 10 секунд.':'');
  $('memoryTable').innerHTML=shown.length?table(['Процесс','PID','VRAM · Windows','Общая GPU','RAM','Private'],shown.map(p=>'<tr><td>'+escapeHTML(p.name)+'</td><td>'+p.pid+'</td><td>'+memoryBytes(p.gpu_dedicated_bytes)+'</td><td>'+memoryBytes(p.gpu_shared_bytes)+'</td><td>'+memoryBytes(p.ram_bytes)+'</td><td>'+memoryBytes(p.private_bytes)+'</td></tr>')):empty(sample?.gpu_error&&memoryMode==='gpu'?'Windows не предоставила расход видеопамяти по процессам.':'Процессы не найдены или данные ещё не получены.');
  $('memoryCount').textContent='Показано '+shown.length+' из '+rows.length;$('memoryAll').classList.toggle('hidden',rows.length<=20);$('memoryAll').textContent=memoryAll?'Показать первые 20':'Показать все';
}
$('closeMemory').addEventListener('click',()=>$('memoryDialog').close());
$('memorySearch').addEventListener('input',renderMemory);
$('memoryAll').addEventListener('click',()=>{memoryAll=!memoryAll;renderMemory();});
document.querySelectorAll('[data-memory-mode]').forEach(b=>b.addEventListener('click',()=>{memoryMode=b.dataset.memoryMode;renderMemory();}));

let stopTarget=null,stopBusy=false;
function confirmStop(j){
  stopTarget={key:j.key,model:j.model,port:j.port,prompt_id:j.prompt_id};
  $('stopDescription').textContent=j.model+' · job_id '+(j.job_id??j.id)+(j.prompt_id?' · ComfyUI :'+j.port+' · prompt_id '+j.prompt_id+'. Генерация будет прервана или удалена из очереди. Незавершённый результат может быть потерян.':'. Ожидающее задание будет отменено до запуска. Остальные задания продолжат работу.');
  $('stopError').textContent='';$('confirmStop').disabled=false;$('cancelStop').disabled=false;$('stopDialog').showModal();$('cancelStop').focus();
}
$('cancelStop').addEventListener('click',()=>$('stopDialog').close());
$('stopDialog').addEventListener('cancel',e=>{if(stopBusy)e.preventDefault();});
$('confirmStop').addEventListener('click',async()=>{
  if(stopBusy||!stopTarget||archive)return;stopBusy=true;$('confirmStop').disabled=true;$('cancelStop').disabled=true;
  try{let result=await api('/api/jobs/cancel',{method:'POST',headers:{'Content-Type':'application/json','X-GPU-Monitor':'1'},body:JSON.stringify({key:stopTarget.key})});$('stopDialog').close();$('jobDialog').close();await refresh();$('connection').textContent=result.message;$('connection').classList.remove('hidden');}
  catch(error){$('stopError').textContent=error.message;}
  finally{stopBusy=false;$('confirmStop').disabled=false;$('cancelStop').disabled=false;}
});

async function loadSessions(){
  let data=await api('/api/sessions');
  $('sessionList').innerHTML=data.items.length?table(['Начало','Последнее сохранение','Состояние',''],data.items.map(s=>'<tr><td>'+dt(s.started)+'</td><td>'+dt(s.saved)+'</td><td>'+escapeHTML(s.id===data.current?'Текущая':s.ended?'Завершена':'Без штатного завершения')+'</td><td><button data-session="'+escapeHTML(s.id)+'">Открыть</button></td></tr>')):empty('Сессии появятся после первого измерения.');
  $('sessionList').querySelectorAll('[data-session]').forEach(b=>b.addEventListener('click',()=>openSession(b.dataset.session).catch(showError)));
}
async function openSession(id){
  let request=++sessionRequest,data=await api('/api/sessions/'+encodeURIComponent(id));if(request!==sessionRequest)return;
  nav('overview');archive=data;state=data.snapshot;localStorage.setItem('gpu-monitor-session',id);
  $('sessionMessage').textContent='Сохранённая сессия от '+dt(data.started)+'. Снимок: '+dt(state.updated)+'. Показания и очередь относятся к этому времени.';
  $('sessionBanner').classList.remove('hidden');renderConnection();renderOverview();await loadChart();
}
function leaveArchive(){
  ++sessionRequest;archive=null;localStorage.removeItem('gpu-monitor-session');$('sessionBanner').classList.add('hidden');state=liveState;lastChart=0;
  renderConnection();if(state)renderOverview();
}
$('returnLive').addEventListener('click',()=>{leaveArchive();refresh();});

async function start(){try{settings=await api('/api/settings');fillSettings();await refresh();await loadMonthOverview().catch(()=>{$('monthOverview').textContent='Сводка временно недоступна';});let saved=localStorage.getItem('gpu-monitor-session');if(saved)await openSession(saved).catch(()=>localStorage.removeItem('gpu-monitor-session'));}catch(e){showError(e);}setInterval(()=>refresh(),2000);setInterval(()=>{if(page==='history')loadJobs().catch(showError);if(page==='energy')loadEnergy().catch(showError);if(page==='overview')loadMonthOverview().catch(showError);},15000);}
start();

let executorPlan=null,executorBusy=false;
async function confirmExecutor(operation,job=null,port=null){
  if(archive||state?.restored_session)return;
  const plan=await api(job?'/api/jobs/preview':'/api/executors/preview',{method:'POST',headers:{'Content-Type':'application/json','X-GPU-Monitor':'1'},body:JSON.stringify({operation,key:job?.key,port})});
  plan.executePath=job?'/api/jobs/execute':'/api/executors/execute';showExecutorPlan(plan,operation);
}
async function confirmAIExecutor(operation,process){
  if(archive||state?.restored_session)return;
  const plan=await api('/api/ai-executors/preview',{method:'POST',headers:{'Content-Type':'application/json','X-GPU-Monitor':'1'},body:JSON.stringify({operation,pid:process.pid,created:process.created})});
  plan.executePath='/api/ai-executors/execute';showExecutorPlan(plan,operation);
}
function showExecutorPlan(plan,operation){
  executorPlan=plan;
  $('executorTitle').textContent=operation==='restart_job'?'Перезапустить задание в CUDA FIFO?':operation==='restart'?'Перезапустить ИИ-исполнитель?':'Завершить ИИ-процесс?';
  $('executorDescription').textContent=(plan.job_id?'job_id '+plan.job_id+' · ':'')+(plan.port?'ComfyUI :'+plan.port+' · ':'')+'PID '+(plan.pid??'не требуется')+'. '+plan.warning;
  $('executorAffected').textContent='Затронутые известные задачи: '+(plan.affected.map(j=>j.model+' · job_id '+j.job_id).join('; ')||'нет в последнем снимке')+'. Список может быть неполным.';
  $('executorError').textContent='';$('executeExecutor').textContent=operation==='restart_job'?'Перезапустить выбранное задание':operation==='restart'?'Перезапустить':'Завершить сейчас';$('executeExecutor').disabled=false;
  $('executorDialog').showModal();$('cancelExecutor').focus();
}
$('cancelExecutor').addEventListener('click',()=>{if(!executorBusy)$('executorDialog').close();});
$('executorDialog').addEventListener('cancel',e=>{if(executorBusy)e.preventDefault();});
$('executeExecutor').addEventListener('click',async()=>{
  if(executorBusy||!executorPlan)return;executorBusy=true;$('executeExecutor').disabled=true;$('cancelExecutor').disabled=true;
  $('executorError').textContent=executorPlan.operation==='restart'?'Завершение процесса и запуск ComfyUI…':'Принудительное завершение процесса…';
  try{
    const result=await api(executorPlan.executePath,{method:'POST',headers:{'Content-Type':'application/json','X-GPU-Monitor':'1'},body:JSON.stringify({token:executorPlan.token,route:executorPlan.job_route})});
    $('executorDialog').close();$('jobDialog').close();await refresh();$('connection').textContent=result.message;$('connection').classList.remove('hidden');
  }catch(error){$('executorError').textContent=error.message+' Для повтора закройте окно и подтвердите операцию заново.';}
  finally{executorBusy=false;$('cancelExecutor').disabled=false;}
});

let windowsData=null,windowsAll=false,gpuApps=[],desktopInfo=null,lastWindowsRefresh=0;
const rateSum=(a,b)=>a==null||b==null?null:a+b;
const rateBytes=value=>value==null?'—':fmt(value/1048576,2)+' МиБ/с';
function rendererName(){try{let canvas=document.createElement('canvas'),gl=canvas.getContext('webgl');if(!gl)return 'WebGL адаптер окна недоступен';let ext=gl.getExtension('WEBGL_debug_renderer_info');let name=ext?gl.getParameter(ext.UNMASKED_RENDERER_WEBGL):gl.getParameter(gl.RENDERER);gl.getExtension('WEBGL_lose_context')?.loseContext();return 'WebGL адаптер этого окна: '+name;}catch(e){return 'Не удалось проверить адаптер окна';}}
let gpuDraft=new Map(),monitorSaved='system',monitorDraft=null,restoreGpuDraft=false;
function gpuSwitch(name,current,index=null){
  const options=[['system','Система'],['power_saving','iGPU'],['high_performance','RTX / dGPU']];
  return '<div class="gpu-switch" role="radiogroup" aria-label="'+escapeHTML(name)+'">'+options.map(([mode,label])=>'<label><input type="radio" name="'+name+'" value="'+mode+'" '+(index!==null?'data-gpu-index="'+index+'"':'')+' '+(current===mode?'checked':'')+' '+((mode==='power_saving'&&(!desktopInfo?.has_igpu||desktopInfo?.error))||(mode==='high_performance'&&(desktopInfo?.error||!desktopInfo?.adapters.some(a=>!a.integrated)))?'disabled':'')+'><span>'+label+'</span></label>').join('')+'</div>';
}
function updateGpuApply(){
  const count=gpuDraft.size+(monitorDraft!==monitorSaved?1:0);
  $('applyIgpu').disabled=!count&&!restoreGpuDraft;
  $('applyIgpu').textContent='Применить'+(count&&!restoreGpuDraft?' ('+count+')':'');
  $('undoIgpu').setAttribute('aria-pressed',String(restoreGpuDraft));
  if(restoreGpuDraft)$('igpuResult').textContent='Подготовлен возврат исходных настроек. Нажмите «Применить».';
  else $('igpuResult').textContent=count?'Есть несохранённые изменения. Они вступят в силу после «Применить».':'Выберите GPU переключателями и нажмите «Применить».';
}
function renderGpuChoices(){
  $('gpuApps').innerHTML='<div class="gpu-app-choice"><div class="gpu-app-heading"><strong>GPU Monitor AI · окно</strong>'+gpuSwitch('monitor-gpu',monitorDraft)+'</div><small id="windowRenderer"></small></div><h3>Кандидаты по расходу VRAM dGPU</h3><details><summary>Как считаются показатели</summary><p>Объединены процессы одного EXE. RAM суммирует рабочие наборы и может повторно учитывать общие страницы. Прочерк — расход не подтверждён. Вычислительные и системные процессы исключены. Обновление рейтинга: «Проверить GPU».</p></details>'+(gpuApps.length?gpuApps.map((a,i)=>'<div class="gpu-app-choice"><div class="gpu-app-heading"><strong>'+(i+1)+'. '+escapeHTML(a.name)+(a.process_count===0?' · закрыто':'')+'</strong>'+gpuSwitch('app-gpu-'+i,gpuDraft.get(a.path)??a.preference,i)+'</div><span class="gpu-app-metrics">VRAM dGPU: '+memoryBytes(a.dgpu_bytes)+' · VRAM всего: '+memoryBytes(a.gpu_bytes)+' · RAM: '+memoryBytes(a.ram_bytes)+' · процессов: '+a.process_count+'</span><small>'+escapeHTML(a.path)+'</small></div>').join(''):'<p>Кандидатов сейчас нет. Можно выбрать GPU для самого монитора.</p>');
  $('windowRenderer').textContent=rendererName();updateGpuApply();
}
async function loadDesktop(){
  const [hardware,apps,config]=await Promise.all([api('/api/desktop-gpu'),api('/api/gpu-apps'),api('/api/settings')]);desktopInfo=hardware;gpuApps=apps.items;
  let names=hardware.adapters.filter(a=>a.integrated).map(a=>a.name).join(', ');
  let status=hardware.error?'Не удалось подтвердить iGPU':hardware.has_igpu?'iGPU доступна: '+names:'Windows не обнаружила доступную iGPU. Она может быть отключена в UEFI или драйвере.';
  $('desktopGpu').innerHTML='<p><strong>'+escapeHTML(status)+'</strong></p><p>Рабочий стол сейчас: '+escapeHTML(hardware.primary?.name||'адаптер не определён')+'. '+(hardware.all_desktop_on_igpu?'Все активные экраны подключены к iGPU.':hardware.has_igpu?'Без кабеля можно выбрать iGPU для приложений. Вывод и часть нагрузки рабочего стола остаются на текущей видеокарте.':'')+'</p>';
  monitorSaved=config.monitor_gpu;
  if(monitorDraft===null)monitorDraft=monitorSaved;
  $('restartMonitorWindow').disabled=!native;renderGpuChoices();
}
$('gpuApps').addEventListener('change',e=>{
  if(e.target.name==='monitor-gpu'){monitorDraft=e.target.value;restoreGpuDraft=false;updateGpuApply();return;}
  if(!e.target.matches('[data-gpu-index]'))return;
  const a=gpuApps[Number(e.target.dataset.gpuIndex)];if(e.target.value===a.preference)gpuDraft.delete(a.path);else gpuDraft.set(a.path,e.target.value);restoreGpuDraft=false;updateGpuApply();
});
$('refreshDesktop').addEventListener('click',()=>loadDesktop().catch(showError));
$('openGraphics').addEventListener('click',()=>{if(native)window.chrome.webview.postMessage({type:'graphicsSettings'});else $('igpuResult').textContent='Откройте Параметры Windows → Система → Дисплей → Графика.';});
$('restartMonitorWindow').addEventListener('click',()=>{if(native)window.chrome.webview.postMessage({type:'restartWindow'});});
$('applyIgpu').addEventListener('click',async()=>{
  $('applyIgpu').disabled=true;
  try{
    const apps=gpuApps.filter(a=>gpuDraft.has(a.path)).map(a=>({pid:a.pid,created:a.created,path:a.pid==null?a.path:undefined,mode:gpuDraft.get(a.path)}));
    const body=restoreGpuDraft?{operation:'restore'}:{operation:'batch',apps,monitor_gpu:monitorDraft};
    const result=await api('/api/gpu-preference',{method:'POST',headers:{'Content-Type':'application/json','X-GPU-Monitor':'1'},body:JSON.stringify(body)});
    gpuDraft.clear();restoreGpuDraft=false;monitorDraft=null;
    const message=result.message||('Восстановлено приложений: '+result.restored.length+'. Конфликтов с ручными изменениями: '+result.conflicts.length+'.');
    if(native&&result.monitor_window_restart_required){$('igpuResult').textContent=message+' Перезапускается только окно монитора.';window.chrome.webview.postMessage({type:'restartWindow'});}
    else{await loadDesktop();$('igpuResult').textContent=message+(result.requires_app_restart?' Перезапустите выбранные обычные приложения.':'');}
  }catch(e){updateGpuApply();$('igpuResult').textContent=e.message;}
});
$('undoIgpu').addEventListener('click',()=>{restoreGpuDraft=!restoreGpuDraft;updateGpuApply();});
async function loadWindows(){const [work,overlay]=await Promise.all([api('/api/windows-work'),api('/api/nvidia-overlay')]);windowsData=work;$('overlayStatus').textContent=overlay.processes.length?'Работает · процессов: '+overlay.processes.length:'Оверлей закрыт';$('closeOverlay').disabled=!overlay.processes.length;lastWindowsRefresh=Date.now();renderWindows();}
function renderWindows(){
  if(!windowsData)return;
  const host=liveState?.host||state?.host||{},rates=windowsData.rates||{};
  $('windowsMetrics').innerHTML=metricCard('CPU',fmt(host.cpu)+' <small>%</small>','Общая мощность CPU','\uE950',host.cpu)+metricCard('RAM',bytes(host.ram_used),'Всего '+bytes(host.ram_total),'\uE950',host.ram_percent)+metricCard('Диск',rateBytes(rateSum(rates.disk_read,rates.disk_write)),'Чтение '+rateBytes(rates.disk_read)+' · запись '+rateBytes(rates.disk_write),'\uE8B7')+metricCard('Сеть',rateBytes(rateSum(rates.net_recv,rates.net_sent)),'Приём '+rateBytes(rates.net_recv)+' · отправка '+rateBytes(rates.net_sent),'\uE774');
  const search=$('windowsSearch').value.toLowerCase(),sort=$('windowsSort').value;
  const rows=(windowsData.processes||[]).filter(p=>!search||p.name.toLowerCase().includes(search)||String(p.pid).includes(search)).sort((a,b)=>sort==='ram'?(b.ram_bytes||0)-(a.ram_bytes||0):(b.cpu_percent||0)-(a.cpu_percent||0));
  const shown=windowsAll?rows:rows.slice(0,60);
  $('windowsProcesses').innerHTML=shown.length?table(['Процесс','PID','CPU','RAM','Private'],shown.map(p=>'<tr><td>'+escapeHTML(p.name)+'</td><td>'+p.pid+'</td><td>'+fmt(p.cpu_percent,2)+' %</td><td>'+bytes(p.ram_bytes)+'</td><td>'+bytes(p.private_bytes)+'</td></tr>')):empty('Ожидаем данные процессов…');
  $('windowsAll').textContent=windowsAll?'Показать первые 60':'Показать все ('+rows.length+')';
  $('windowsNote').textContent=windowsData.note||'';
  $('windowsVolumes').innerHTML=table(['Диск','Занято','Свободно','Всего'],(windowsData.volumes||[]).map(d=>'<tr><td>'+escapeHTML(d.path)+'</td><td>'+fmt(d.percent)+' %</td><td>'+bytes(d.free)+'</td><td>'+bytes(d.total)+'</td></tr>'));
}
$('windowsSearch').addEventListener('input',renderWindows);$('windowsSort').addEventListener('change',renderWindows);$('windowsAll').addEventListener('click',()=>{windowsAll=!windowsAll;renderWindows();});
setInterval(()=>{if(page==='windows'&&Date.now()-lastWindowsRefresh>4000)loadWindows().catch(showError);},5000);

$('closeOverlay').addEventListener('click',()=>{$('overlayError').textContent='';$('overlayDialog').showModal();});
$('cancelOverlay').addEventListener('click',()=>$('overlayDialog').close());
$('confirmOverlay').addEventListener('click',async()=>{
  $('confirmOverlay').disabled=true;
  try{const result=await api('/api/nvidia-overlay/close',{method:'POST',headers:{'X-GPU-Monitor':'1'}});await loadWindows();$('overlayStatus').textContent=result.message;$('overlayDialog').close();}
  catch(e){$('overlayError').textContent=e.message;}
  finally{$('confirmOverlay').disabled=false;}
});
