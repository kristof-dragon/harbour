// Real-browser regression checks; isolated synthetic API, no SSH or Docker actions.
// Run with Playwright available in NODE_PATH (or installed locally).
const assert=require('node:assert/strict'),fs=require('node:fs'),http=require('node:http'),path=require('node:path');
const {chromium}=require('playwright');
const now=Math.floor(Date.now()/1000),thresholds={cpu:85,memory:85,disk:85,disk_free_gb:10,temperature:80};
const service={id:'web',name:'web',container:'stack-web-1',project:'stack',image:'example/web:latest',version:'1.0',image_id:'sha256:abc',health:'healthy',state:'running',ports:[],mounts:[],working_dir:'/stack',config_files:['/stack/compose.yaml'],update:{status:'available',version:'1.1'},restart_policy:'always'};
const metrics={cpu:24.2,cores:4,memory:{percent:42,total:8e9,used:3.36e9},disks:[{mount:'/',total:100e9,used:42e9,free:58e9,percent:42,monitor:true,present:true,card:true,warn:true}],os:'Linux',kernel:'6.1',docker:'29',uptime:3600,temperature:{package:48,package_label:'CPU package',sensors:[{label:'CPU package',celsius:48,kind:'cpu_package'}]}};
const servers=Array.from({length:24},(_,i)=>({id:'host-'+i,name:'Host '+i,host:'192.0.2.'+(i+1),port:22,metrics:structuredClone(metrics),services:[structuredClone(service)],warnings:[],updates:1,checked:now,update_checked:now,monitoring_enabled:true,connection_status:'up',poll_seconds:15,latency_ms:2,thresholds,server_type:'docker'}));
let job={id:'task',server_id:'host-0',server_name:'Host 0',actor:'admin',action:'pull_up',status:'running',created:now,progress:{completed:0,total:2,label:'Pulling web',phase:'executing',started:now,heartbeat:now},target_names:['stack / web'],output:Array.from({length:100},(_,i)=>'Download layer '+i).join('\n')};
let queued={...structuredClone(job),id:'queued',status:'queued',queue_position:1,waiting_for:'pull_up',progress:{}};
let dashboard={servers,thresholds,jobs:[queued,job]},requests=0,refreshAll=0,lastPlan=null,lastSettings=null;
const history={from:now-3600,to:now,hours:1,resolution_seconds:60,poll_seconds:15,points:Array.from({length:61},(_,i)=>({time:now-3600+i*60,cpu:i===30?null:20+i/10,memory:40,disk:42,temperature:48,cpu_peak:30,temperature_peak:52,disks:[],samples:4,attempts:4})),disk_mounts:['/']};
let telegram={enabled:false,chat_id:'',token_saved:false,demo:true,last_sent:null,last_error:'',next_attempt:0,rules:[],servers:servers.map(s=>({id:s.id,name:s.name,monitoring_enabled:true}))},telegramTests=0;
let rejectCardSave=false;const cardWrites=[];
const mergeLayout=(s,patch={})=>{const old=s.card_layout||{default_size:'medium',sizes:{},order:[]};s.card_layout={default_size:patch.default_size||old.default_size,sizes:{...(patch.reset_sizes?{}:old.sizes),...patch.sizes},order:patch.order||old.order,positions:{...old.positions,...patch.positions}};};
const server=http.createServer((req,res)=>{const file=path.join(process.cwd(),'harbour/static',req.url==='/'?'index.html':req.url.replace('/static/',''));try{res.setHeader('Content-Type',file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':file.endsWith('.svg')?'image/svg+xml':'text/html');res.end(fs.readFileSync(file));}catch{res.writeHead(404).end();}});
(async()=>{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const executable=process.env.HARBOUR_TEST_BROWSER|| (fs.existsSync(chromium.executablePath())?chromium.executablePath():'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome');
 const browser=await chromium.launch({headless:true,executablePath:executable});
 try{
 const page=await browser.newPage({viewport:{width:1280,height:800}}),errors=[];page.on('pageerror',err=>errors.push(err.message));
 await page.route('**/api/**',async route=>{const url=new URL(route.request().url());let data;
 if(url.pathname==='/api/config')data={demo:true,version:'test'};
 else if(url.pathname==='/api/notifications'){if(route.request().method()==='PUT'){const body=route.request().postDataJSON();assert.equal(body.rules.length,servers.length*5);telegram={...telegram,...body,token_saved:!!body.bot_token||telegram.token_saved};delete telegram.bot_token;}data=telegram;}
 else if(url.pathname==='/api/notifications/test'){telegramTests++;data={ok:true,simulated:true};}
 else if(url.pathname==='/api/session/activity')data={ok:true};
 else if(url.pathname==='/api/me')data={id:'admin',name:'admin',role:'admin',csrf:'test'};
 else if(url.pathname==='/api/dashboard'){requests++;data=dashboard;}
 else if(url.pathname==='/api/jobs/task')data=job;
 else if(url.pathname.endsWith('/cards')){
  const body=route.request().postDataJSON(),s=dashboard.servers.find(s=>url.pathname.includes('/'+s.id+'/'));cardWrites.push(body);
  if(rejectCardSave){rejectCardSave=false;await route.fulfill({status:409,json:{detail:'Server is busy; try again'}});return;}
  if(body.resources?.some(r=>r.warn&&r.limit_mode==='custom'&&r.low==null&&r.high==null)){await route.fulfill({status:400,json:{detail:'Set at least one warning limit'}});return;}
  mergeLayout(s,body.layout);
  for(const config of body.resources||[]){const row=s.metrics.resources.find(r=>r.id===config.id);Object.assign(row,config);}
  for(const config of body.volumes||[])Object.assign(s.metrics.disks.find(d=>d.mount===config.mount),config);
  data={ok:true,card_layout:s.card_layout};
 }
 else if(url.pathname.endsWith('/settings')){
  lastSettings=route.request().postDataJSON();const s=dashboard.servers.find(s=>url.pathname.includes('/'+s.id+'/'));
  for(const config of lastSettings.resources){const row=s.metrics.resources.find(r=>r.id===config.id);Object.assign(row,config);row.warning=!!(row.monitor&&row.warn&&row.value!=null&&(row.low!=null&&row.value<=row.low||row.high!=null&&row.value>=row.high));}
  if(lastSettings.card_layout)mergeLayout(s,lastSettings.card_layout);
  s.name=lastSettings.name;data={ok:true,name:s.name};
 }
 else if(url.pathname.endsWith('/history'))data=history;
 else if(url.pathname==='/api/servers/refresh-all'){refreshAll++;data={jobs:[],errors:[]};}
 else if(url.pathname.endsWith('/plan')){lastPlan=route.request().postDataJSON();data={token:'test-plan',commands:[]};}
 else if(url.pathname.endsWith('/check-updates')){data={id:'version-check'};}
 else if(url.pathname==='/api/dismiss-all'){
  let dismissed=0;
  for(const s of dashboard.servers){if(url.searchParams.get('kind')==='warnings'){for(const w of s.warnings){if(!w.dismissed)dismissed++;w.dismissed=true;}}else{for(const c of s.services){if(c.update?.status==='available'&&!c.dismissed){dismissed++;c.dismissed=true;}}s.updates=0;}}
  data={ok:true,dismissed};
 }
 else if(url.pathname==='/api/hide-warnings'){for(const s of dashboard.servers)for(const w of s.warnings)w.hidden=true;data={ok:true};}
 else throw Error('Unexpected request '+url.pathname);
 await route.fulfill({json:data});});
 await page.goto('http://127.0.0.1:'+server.address().port);await page.locator('.server-item').first().waitFor();await page.locator('[data-card-chart=cpu] svg').waitFor();
 assert.equal(await page.locator('[data-key="server:host-0"] .task-badge b').textContent(),'1');
 assert.match(await page.locator('[data-key="server:host-0"] .task-badge').getAttribute('aria-label'),/Pull & Apply running/);
 // Keep native controls, open details, chart objects, text caret and scroll during real data changes.
 await page.locator('details.group>summary').click();await page.locator('.sensor-details>summary').click();await page.locator('#sidebar-menu>summary').click();
 await page.locator('#service-search').fill('web');
 await page.evaluate(()=>{const search=document.querySelector('#service-search');search.setSelectionRange(1,2);const list=document.querySelector('.server-list');list.scrollTop=450;window.proof={list,scroll:list.scrollTop,search,group:document.querySelector('details.group'),sensor:document.querySelector('.sensor-details'),chart:document.querySelector('[data-card-chart=cpu] svg'),menu:document.querySelector('#sidebar-menu'),spin:document.querySelector('.task-running .icon')};window.spinAnimation=proof.spin.getAnimations()[0];window.spinStart=spinAnimation.startTime;});
 dashboard.servers[0].metrics.cpu=37.1;job.progress.heartbeat++;await page.evaluate(()=>load());
 assert.deepEqual(await page.evaluate(()=>({list:proof.list===document.querySelector('.server-list'),scroll:proof.list.scrollTop===proof.scroll,search:proof.search===document.activeElement,caret:proof.search.selectionStart===1&&proof.search.selectionEnd===2,group:proof.group.open,sensor:proof.sensor.open,chart:proof.chart===document.querySelector('[data-card-chart=cpu] svg'),menu:proof.menu.open,animation:spinAnimation===proof.spin.getAnimations()[0]&&spinStart===spinAnimation.startTime})),{list:true,scroll:true,search:true,caret:true,group:true,sensor:true,chart:true,menu:true,animation:true});
 assert.match(await page.locator('[data-key="metric:cpu"] .metric-value').textContent(),/37.1/);
 // An unchanged render must produce zero mutations in the dashboard.
 assert.equal(await page.evaluate(()=>{const observer=new MutationObserver(()=>{});observer.observe(document.querySelector('#shell'),{subtree:true,attributes:true,childList:true,characterData:true});renderSidebar();renderTop();renderMain();const n=observer.takeRecords().length;observer.disconnect();return n;}),0);
 // Mobile menu/list retain their exact scrollers through background polls.
 await page.setViewportSize({width:390,height:844});await page.getByRole('button',{name:'Toggle server list'}).click();
 await page.evaluate(()=>{const list=document.querySelector('.server-list');list.scrollTop=300;window.mobileProof={list,scroll:list.scrollTop,menu:document.querySelector('#sidebar-menu'),top:document.querySelector('#sidebar-menu').scrollTop};});
 dashboard.servers[0].metrics.cpu=39;await page.evaluate(()=>load());
 assert.equal(await page.evaluate(()=>mobileProof.list===document.querySelector('.server-list')&&mobileProof.list.scrollTop===mobileProof.scroll&&document.querySelector('#sidebar').classList.contains('mobile-open')&&mobileProof.menu.open),true);
 assert.deepEqual(await page.evaluate(()=>[...document.querySelectorAll('#shell *')].filter(el=>el.getBoundingClientRect().right>innerWidth+1&&getComputedStyle(el).position!=='fixed'&&!el.closest('.service-table')).map(el=>[el.tagName,el.className,Math.round(el.getBoundingClientRect().right)]).slice(0,20)),[]);
 await page.locator('#server-filters-panel>summary').click();dashboard.servers[0].metrics.cpu=40;await page.evaluate(()=>load());assert.equal(await page.locator('#server-filters-panel').getAttribute('open'),null);
 await page.getByRole('button',{name:'Close server list',exact:true}).click();await page.reload();assert.equal(await page.locator('#server-filters-panel').getAttribute('open'),null);
 await page.setViewportSize({width:1280,height:800});await page.getByRole('button',{name:'Refresh all servers',exact:true}).click();assert.equal(refreshAll,1);
 // Live bar animation is the same object across one-second job polls, even with new log output.
 await page.evaluate(()=>openJob('task'));await page.waitForTimeout(100);await page.evaluate(async()=>{window.bar=document.querySelector('#job-progress .job-indeterminate i');window.animation=bar.getAnimations()[0];await animation.ready;/* No start time exists before the first painted frame. */window.animationStart=animation.startTime;window.output=document.querySelector('#job-output');output.scrollTop=0;});
 job.output+='\nAnother layer';await page.waitForTimeout(2200);
 assert.deepEqual(await page.evaluate(()=>({node:bar===document.querySelector('#job-progress .job-indeterminate i'),animation:animation===bar.getAnimations()[0],start:animationStart===animation.startTime,scroll:output.scrollTop})),{node:true,animation:true,start:true,scroll:0});
 assert.match(await page.locator('#job-progress').textContent(),/Elapsed/);
 // Polls patch individual terminal rows, preserve selections on unchanged
 // rows, and keep scroll position while reading earlier output.
 await page.evaluate(()=>{window.logRows=[...output.children];const selection=getSelection(),range=document.createRange();range.selectNodeContents(logRows[0]);selection.removeAllRanges();selection.addRange(range);});
 job.output=job.output.replace('Download layer 99','Layer 99: Pull complete');
 await page.waitForFunction(()=>document.querySelector('#job-output').textContent.includes('Layer 99: Pull complete'));
 assert.deepEqual(await page.evaluate(()=>({same:logRows.every((row,i)=>row===output.children[i]),selection:getSelection().toString(),scroll:output.scrollTop})),{same:true,selection:'Download layer 0\n',scroll:0});
 assert.equal(await page.evaluate(()=>{const observer=new MutationObserver(()=>{});observer.observe(output,{subtree:true,childList:true,characterData:true,attributes:true});renderJobOutput(output,output.textContent);const n=observer.takeRecords().length;observer.disconnect();return n;}),0);
 await page.evaluate(()=>{getSelection().removeAllRanges();output.scrollTop=output.scrollHeight;});
 job.output+='\nDigest: sha256:abc\nStatus: Downloaded newer image';
 await page.waitForFunction(()=>document.querySelector('#job-output').textContent.includes('Status: Downloaded newer image'));
 assert.equal(await page.evaluate(()=>output.scrollHeight-output.scrollTop-output.clientHeight<2),true);
 job.output='pull · stack\naaaa: Pull complete\nbbbb: Pull complete\nDigest: sha256:abc\n\nup · stack\n[+] Running 2/2\n ✔ Container stack-web-1  Started\n ✔ Container stack-db-1   Healthy\n<script>window.compromised=true</script>\n'+ 'Long diagnostic: '+'x'.repeat(180);
 await page.waitForFunction(()=>document.querySelector('#job-output').textContent.includes('stack-web-1'));
 assert.equal(await page.locator('#job-output script').count(),0);
 assert.equal(await page.evaluate(()=>window.compromised),undefined);
 await page.setViewportSize({width:390,height:844});
 assert.equal(await page.evaluate(()=>getComputedStyle(output).whiteSpace),'pre');
 await page.waitForFunction(()=>document.documentElement.scrollWidth<=innerWidth);
 await page.evaluate(()=>{output.scrollLeft=100;});
 job.output=job.output.replace('Running 2/2','Running 3/3');
 await page.waitForFunction(()=>document.querySelector('#job-output').textContent.includes('Running 3/3'));
 assert.equal(await page.evaluate(()=>output.scrollLeft),100);
 await page.setViewportSize({width:1280,height:800});
 job.output=job.output.split('\n<script>')[0];
 await page.waitForFunction(()=>!document.querySelector('#job-output').textContent.includes('<script>'));
 job.progress.completed=1;await page.waitForTimeout(1100);assert.equal(await page.locator('#job-progress progress').getAttribute('value'),'1');
 job.status='succeeded';job.progress.completed=2;job.finished=now+8;await page.waitForTimeout(1100);assert.equal(await page.locator('#job-progress progress').getAttribute('value'),'2');
 fs.mkdirSync('test-results',{recursive:true});await page.screenshot({path:'test-results/docker-terminal-progress.png'});
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 await page.evaluate(()=>openJob('task'));assert.equal(await page.locator('#job-output').textContent(),job.output);
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 // Hover, absent readings, multiple series, keyboard and touch inspection.
 await page.getByRole('button',{name:'Explore history',exact:true}).click();await page.locator('[data-chart-keys]').waitFor();
 await page.evaluate(()=>{historyState.mode='combined';renderHistory();const svg=document.querySelector('[data-chart-keys]');const p=new DOMPoint(55+785*.25,120).matrixTransform(svg.getScreenCTM());svg.dispatchEvent(new PointerEvent('pointermove',{bubbles:true,clientX:p.x,clientY:p.y}));});
 assert.equal(await page.locator('.chart-tooltip').isVisible(),true);assert.match(await page.locator('.chart-tooltip').textContent(),/CPU.*21.5%/);assert.match(await page.locator('.chart-tooltip').textContent(),/CPU \/ SoC.*48.0°C/);
 assert.equal(await page.locator('.chart-cursor').getAttribute('visibility'),'visible');
 await page.evaluate(()=>showChartReading(document.querySelector('[data-chart-keys]'),historyState.data.points[30].time));assert.match(await page.locator('.chart-tooltip').textContent(),/No sample/);
 await page.locator('[data-chart-keys]').focus();await page.keyboard.press('End');assert.match(await page.locator('.chart-tooltip').textContent(),/26.0%/);await page.keyboard.press('Escape');assert.equal(await page.locator('.chart-tooltip').isVisible(),false);assert.equal(await page.locator('.history-modal').isVisible(),true);
 await page.evaluate(()=>{const svg=document.querySelector('[data-chart-keys]'),p=new DOMPoint(450,120).matrixTransform(svg.getScreenCTM());svg.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,pointerType:'touch',clientX:p.x,clientY:p.y}));});assert.equal(await page.locator('.chart-tooltip').isVisible(),true);
 assert.equal(await page.evaluate(()=>{const svg=document.querySelector('[data-chart-keys]'),bounds=document.querySelector('.history-content').getBoundingClientRect();return new DOMPoint(400,301).matrixTransform(svg.getScreenCTM()).y<=bounds.bottom;}),true);
 if(process.env.HARBOUR_TEST_CAPTURE){fs.mkdirSync('test-results',{recursive:true});await page.evaluate(()=>{historyState.hours=1;renderHistory();showChartReading(document.querySelector('[data-chart-keys]'),historyState.data.points[15].time);});await page.screenshot({path:'test-results/history-tooltip-v017.png'});}
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 // Live status changes keep the icon nodes and match between container and Activity views.
 const c=dashboard.servers[0].services[0];job.targets='["old-container-id"]';job.target_names=['stack / '+c.container];
 for(const theme of ['light','dark']){
  await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);
  for(const [runtime,health,tone,label] of [['running','healthy','green','healthy'],['running','unhealthy','red','unhealthy'],['running','starting','yellow','Starting'],['exited','unhealthy','grey','Stopped'],['running',null,'green','no health check']]){
   c.state=runtime;c.health=health;await page.evaluate(()=>load());
   await page.evaluate(()=>{state.tab='containers';renderMain();});
   const group=page.locator('details.group>summary .status-icon');
   if(await page.locator('details.group').getAttribute('open')===null)await page.locator('details.group>summary').click();
   const container=page.locator('.service-summary .status-icon');
   assert.match(await group.getAttribute('class'),new RegExp('status-'+tone));assert.match(await container.getAttribute('aria-label'),new RegExp(label));
   const colour=await container.evaluate(el=>getComputedStyle(el).color);
   await page.evaluate(()=>{state.tab='activity';renderMain();});
   const activity=page.locator('[data-key="job:task"] .status-icon');
   assert.match(await activity.getAttribute('class'),new RegExp('status-'+tone));assert.equal(await activity.evaluate(el=>getComputedStyle(el).color),colour);
   assert.equal(await page.locator('[data-key="job:task"]>.tag').textContent(),'succeeded');
  }
 }
 // A mixed stack prioritises unhealthy / starting services; absent targets are never guessed healthy.
 c.state='running';c.health='healthy';
 dashboard.servers[0].services.push({...structuredClone(c),id:'starting',name:'starting',container:'stack-starting-1',health:'starting'});
 await page.evaluate(()=>load());await page.evaluate(()=>{state.tab='containers';state.search='';renderMain();});
 assert.match(await page.locator('details.group>summary .status-icon').getAttribute('class'),/status-yellow/);
 dashboard.servers[0].services[1].health='unhealthy';await page.evaluate(()=>load());
 assert.match(await page.locator('details.group>summary .status-icon').getAttribute('class'),/status-red/);
 dashboard.servers[0].services.splice(1);c.project=null;job.target_names=['removed-container'];
 await page.evaluate(()=>load());await page.evaluate(()=>{state.tab='activity';renderMain();});
 assert.match(await page.locator('[data-key="job:task"] .status-icon').getAttribute('class'),/status-grey/);
 // A preview opened before a check finishes sees the result without dispatching a pull.
 c.project='stack';c.update={status:'unknown',error:'Previous check failed'};
 await page.evaluate(()=>load());await page.evaluate(()=>preview('pull',['web']));
 assert.match(await page.locator('#docker-preview-targets').textContent(),/Unknown/);
 c.update={status:'available',version:'26.10.0',digest:'sha256:candidate',checked:now};
 await page.evaluate(()=>load());
 assert.match(await page.locator('#docker-preview-targets').textContent(),/26\.10\.0/);
 await page.locator('.docker-action-modal [data-action=close]').first().click();
 // Badge state and the available image line follow the registry result.
 c.project='stack';c.version='26.09.2';
 for(const [status,version,updates,label] of [['current','26.09.2',0,'Current'],['available','26.10.0',1,'Update'],['current','26.08.0',0,'Current'],['unverified',null,0,'Version unverified']]){
  c.update={status,version,digest:'sha256:candidate',reason:'Version comparison'};dashboard.servers[0].updates=updates;
  await page.evaluate(()=>load());await page.evaluate(()=>{state.tab='containers';renderMain();});
  if(await page.locator('details.group').getAttribute('open')===null)await page.locator('details.group>summary').click();
  assert.equal(await page.locator('.service-summary>.tag').textContent(),status==='available'?' Update':label);
  assert.equal(await page.locator('.available-version').count(),updates);
  assert.match(await page.locator('.running-version').textContent(),/26\.09\.2/);
  assert.equal(await page.locator('details.group>summary .group-updates').textContent(),updates?' 1':status==='unverified'?'Not verified':'No updates');
  assert.equal(await page.locator('[data-key="server:host-0"] .count-badge.update').count(),updates);
 }
 c.project=null;c.update={status:'available',version:'26.10.0',digest:'sha256:candidate'};dashboard.servers[0].updates=1;
 // Header filters combine with search and constrain bulk actions to matching services.
 const originalServices=dashboard.servers[0].services;
 dashboard.servers[0].services=[['web','stack','running',true],['worker','stack','exited',true],['db','stack','running',false],['boot','stack','restarting',true],['idle',null,'exited',false],['paused',null,'paused',false]].map(([id,project,runtime,update])=>({...structuredClone(c),id,name:id,container:id,project,image:'example/'+id+':latest',state:runtime,update:{status:update?'available':'current',version:update?'26.10.0':'26.09.2'}}));
 await page.evaluate(()=>load());await page.evaluate(()=>{state.tab='containers';state.search='';state.selected.clear();renderMain();});
 assert.equal(await page.locator('.group-name .group-services').textContent(),'4 services');
 assert.equal(await page.locator('.group-name .group-updates').getAttribute('aria-label'),'3 updates available');
 assert.equal(await page.locator('.group-summary>.tag,.group-summary>.muted').count(),0);
 assert.equal(await page.locator('.table-heading .sliding-control').count(),2);
 const statusFilter=page.locator('#container-filter-status'),updateFilter=page.locator('#container-filter-updates');
 const visibleIds=()=>page.locator('.service').evaluateAll(nodes=>nodes.map(n=>n.dataset.open.slice(8)));
 await page.getByRole('checkbox',{name:'Select stack stack',exact:true}).check();
 await statusFilter.getByRole('button',{name:'Running',exact:true}).click();
 assert.deepEqual(await visibleIds(),['web','db','boot']);
 assert.deepEqual(await page.evaluate(()=>[...state.selected]),['web','db','boot']);
 assert.equal(await page.locator('.group-services').textContent(),'3 of 4 services');
 await updateFilter.getByRole('button',{name:'Updates',exact:true}).click();
 assert.deepEqual(await visibleIds(),['web','boot']);
 await page.locator('[data-action=bulk][data-kind=pull_up]').click();
 assert.deepEqual(lastPlan,{action:'pull_up',targets:['web','boot']});
 await page.getByRole('button',{name:'Cancel',exact:true}).click();
 await page.locator('#service-search').fill('web');assert.deepEqual(await visibleIds(),['web']);
 assert.deepEqual(await page.evaluate(()=>[...state.selected]),['web']);
 await page.locator('#service-search').fill('');
 dashboard.servers[0].metrics.cpu++;await page.evaluate(()=>load());
 assert.equal(await statusFilter.getByRole('button',{name:'Running',exact:true}).getAttribute('aria-pressed'),'true');
 assert.deepEqual(await visibleIds(),['web','boot']);
 await statusFilter.getByRole('button',{name:'Stopped',exact:true}).click();assert.deepEqual(await visibleIds(),['worker']);
 await page.getByRole('checkbox',{name:'Select all visible services',exact:true}).check();
 assert.deepEqual(await page.evaluate(()=>[...state.selected]),['worker']);
 await updateFilter.getByRole('button',{name:'No updates',exact:true}).click();assert.deepEqual(await visibleIds(),['idle','paused']);
 assert.deepEqual(await page.evaluate(()=>[...state.selected]),[]);
 await updateFilter.getByRole('button',{name:'No updates',exact:true}).click();
 await statusFilter.getByRole('button',{name:'Stopped',exact:true}).click();assert.equal((await visibleIds()).length,6);
 await page.getByRole('checkbox',{name:'Select all visible services',exact:true}).check();
 assert.deepEqual(await page.evaluate(()=>[...state.selected]),['group:stack','idle','paused']);
 await page.getByRole('checkbox',{name:'Select all visible services',exact:true}).uncheck();
 await page.locator('#service-search').fill('absent');assert.equal(await page.getByText('No matching containers',{exact:true}).isVisible(),true);
 await page.locator('#service-search').fill('');
 if(process.env.HARBOUR_TEST_CAPTURE){
  fs.mkdirSync('test-results',{recursive:true});
  await page.evaluate(()=>document.querySelector('#toasts').style.visibility='hidden');
  for(const theme of ['dark','light']){await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);await page.locator('.service-table').screenshot({path:`test-results/stack-chips-${theme}-v0112.png`});}
 }
 await page.setViewportSize({width:390,height:844});
 await page.evaluate(()=>setMobilePanel(false));await page.waitForTimeout(300);
 await statusFilter.getByRole('button',{name:'Running',exact:true}).click();
 assert.deepEqual(await visibleIds(),['web','db','boot']);
 assert.equal(await page.locator('.container-filters').evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 if(process.env.HARBOUR_TEST_CAPTURE)await page.locator('.service-table').screenshot({path:'test-results/stack-chips-mobile-v0112.png'});
 await statusFilter.getByRole('button',{name:'Running',exact:true}).click();
 await page.setViewportSize({width:1280,height:800});dashboard.servers[0].services=originalServices;await page.evaluate(()=>load());
 // Acknowledgement silences indicators; visibility changes are independent.
 dashboard.servers[0].warnings=[{id:'cpu',title:'CPU usage is high',detail:'99% used',dismissed:false}];
 await page.evaluate(()=>load());await page.getByRole('button',{name:'Open notifications',exact:true}).click();
 assert.ok(await page.locator('.notice').count()>0);await page.getByRole('button',{name:'Acknowledge all warnings',exact:true}).click();
 await page.getByRole('button',{name:'Dismiss all updates',exact:true}).click();
 await page.waitForFunction(()=>state.data.servers.every(s=>s.updates===0));
 assert.equal(await page.locator('.notice').count(),1);
 await page.getByRole('button',{name:'Remove warnings from list',exact:true}).click();
 await page.getByText('Nothing new',{exact:true}).waitFor();assert.equal(await page.locator('.notice').count(),0);
 assert.equal(await page.getByRole('button',{name:'Acknowledge all warnings',exact:true}).isDisabled(),true);
 assert.equal(await page.locator('[data-key="server:host-0"] .count-badge.warn').count(),0);
 assert.equal(await page.locator('[data-action=warnings] b').textContent(),'0');
 await page.getByRole('button',{name:'Close notifications',exact:true}).click();
 await page.setViewportSize({width:390,height:844});await page.evaluate(()=>{state.tab='containers';renderMain();});
 assert.equal(await page.locator('.standalone .status-icon').isVisible(),true);
 assert.equal(await page.locator('.standalone .status-icon').evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 if(process.env.HARBOUR_TEST_CAPTURE){
  dashboard.servers[0].services=[['healthy','running','healthy'],['stopped','exited','unhealthy'],['unhealthy','running','unhealthy'],['starting','running','starting']].map(([id,runtime,health])=>({...structuredClone(c),id,name:id,container:id,state:runtime,health}));
  await page.evaluate(()=>{setMobilePanel(false);document.querySelector('#toasts').style.visibility='hidden';});await page.evaluate(()=>load());
  await page.locator('.service-table').scrollIntoViewIfNeeded();await page.screenshot({path:'test-results/container-status-mobile-v0110.png'});
  await page.setViewportSize({width:1280,height:900});
  for(const theme of ['dark','light']){await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);await page.locator('.service-table').scrollIntoViewIfNeeded();await page.screenshot({path:`test-results/container-status-${theme}-v0110.png`});}
  dashboard.jobs=dashboard.servers[0].services.map((c,i)=>({...job,id:'colour-'+i,targets:JSON.stringify([c.id]),target_names:[c.container]}));
  await page.evaluate(()=>load());await page.evaluate(()=>{state.tab='activity';renderMain();});await page.locator('.activity-row').first().scrollIntoViewIfNeeded();await page.screenshot({path:'test-results/activity-status-v0110.png'});
 }
 // Telegram matrix: independent timers, saved credential handling, dirty guard and mobile layout.
 await page.setViewportSize({width:1280,height:900});
 await page.evaluate(()=>{setMobilePanel(false);document.querySelector('#sidebar-menu').open=true;});
 await page.getByRole('button',{name:'Notifications',exact:true}).click();
 await page.locator('#telegram-form').waitFor();
 assert.equal(await page.locator('.telegram-rule').count(),servers.length*5);
 const cpu=page.getByRole('checkbox',{name:'Host 0 CPU notifications',exact:true});
 const delay=page.getByRole('spinbutton',{name:'Host 0 CPU trigger delay in minutes',exact:true});
 const repeat=page.getByRole('spinbutton',{name:'Host 0 CPU repeat interval in minutes',exact:true});
 assert.equal(await delay.isDisabled(),true);await cpu.check();await delay.fill('2');await repeat.fill('0');
 await page.getByRole('checkbox',{name:'Enable Telegram',exact:true}).check();
 await page.locator('[name=bot_token]').fill('123456789:synthetic_token_only_1234567890');await page.locator('[name=chat_id]').fill('-100123456789');
 await page.getByRole('button',{name:'Simulate test message',exact:true}).click();
 await page.getByText('Save your changes before sending a test message.',{exact:true}).waitFor();assert.equal(telegramTests,0);
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();await page.getByRole('button',{name:'Keep editing',exact:true}).click();
 await page.getByRole('button',{name:'Save',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('[name=bot_token]').value==='');
 assert.equal(await page.locator('#telegram-form').isVisible(),true);
 assert.deepEqual(telegram.rules.find(r=>r.server_id==='host-0'&&r.kind==='cpu'),{server_id:'host-0',kind:'cpu',enabled:true,delay_seconds:120,repeat_seconds:0});
 assert.equal(await page.locator('[name=clear_token]').isDisabled(),false);
 await page.getByRole('button',{name:'Simulate test message',exact:true}).click();
 await page.getByText('Test simulated. No message was sent.',{exact:true}).waitFor();assert.equal(telegramTests,1);
 await page.evaluate(()=>load());assert.equal(await repeat.inputValue(),'0');
 if(process.env.HARBOUR_TEST_CAPTURE){for(const theme of ['dark','light']){await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);await page.locator('.global-settings-modal').screenshot({path:`test-results/telegram-${theme}-v0113.png`});}}
 await page.setViewportSize({width:390,height:844});await page.waitForTimeout(300);
 assert.equal(await page.locator('.global-settings-modal').evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 assert.equal(await page.locator('.telegram-table-wrap').evaluate(el=>el.scrollWidth>el.clientWidth),true);
 if(process.env.HARBOUR_TEST_CAPTURE)await page.locator('.global-settings-modal').screenshot({path:'test-results/telegram-mobile-v0113.png'});
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();assert.equal(await page.locator('#discard-guard').count(),0);
 // Load: current values, three-line overview, all explorer layouts and mobile inspection.
 Object.assign(dashboard.servers[0].metrics,{load1:1.75,load5:1.25,load15:.46});
 for(let i=0;i<history.points.length;i++){
  Object.assign(history.points[i],i<10||i===30?{load1:null,load5:null,load15:null}:{load1:1.15+i/100,load5:.65+i/100,load15:.4+i/1000,load1_peak:2.5,load5_peak:2,load15_peak:.8});
 }
 await page.setViewportSize({width:1280,height:900});
 await page.evaluate(async()=>{state.server='host-0';state.tab='containers';cardCache.clear();await load();await loadCardHistory(current(),true);});
 const loadCard=page.locator('[data-key="metric:load"]');
 assert.deepEqual(await loadCard.locator('.load-values b').allTextContents(),['1.75','1.25','0.46']);
 assert.equal(await loadCard.locator('polyline').count(),6,'Three lines each side of the long gap');
 if(process.env.HARBOUR_TEST_CAPTURE){await loadCard.scrollIntoViewIfNeeded();await page.screenshot({path:'test-results/load-overview.png'});}
 await page.locator('.card-chart[aria-label="Explore Load average history"]').click();
 const loadPlot=page.locator('[data-chart-keys="load1,load5,load15"]');
 await loadPlot.waitFor();
 assert.equal(await loadPlot.locator('polyline').count(),6);
 assert.doesNotMatch(await loadPlot.textContent(),/%/);
 await loadPlot.focus();await page.keyboard.press('End');
 assert.match(await page.locator('.chart-tooltip').textContent(),/Load · 1 min1.75.*Load · 5 min1.25.*Load · 15 min0.46/);
 await page.keyboard.press('Home');assert.match(await page.locator('.chart-tooltip').textContent(),/No sample/);
 await page.locator('#history-stat').selectOption('peak');await loadPlot.focus();await page.keyboard.press('End');
 assert.match(await page.locator('.chart-tooltip').textContent(),/Load · 1 min2.50.*Load · 5 min2.00.*Load · 15 min0.80/);
 await page.locator('#history-stat').selectOption('average');
 for(const theme of ['dark','light']){
  await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);
  if(process.env.HARBOUR_TEST_CAPTURE)await page.locator('.history-modal').screenshot({path:`test-results/load-history-${theme}.png`});
 }
 await page.getByRole('button',{name:'Combined',exact:true}).click();
 assert.equal(await page.locator('[data-chart-keys]').count(),2,'Load has a separate count axis in Combined');
 assert.equal(await page.locator('.load-legend span').count(),3);
 await page.getByRole('button',{name:'Side by side',exact:true}).click();
 assert.equal(await page.locator('.history-grid article').count(),5);
 await page.getByRole('button',{name:'Table',exact:true}).click();
 for(const label of ['Load · 1 min','Load · 5 min','Load · 15 min'])assert.equal(await page.getByRole('columnheader',{name:label,exact:true}).count(),1);
 await page.getByRole('button',{name:'Resource tabs',exact:true}).click();
 await page.getByRole('button',{name:'Load average',exact:true}).click();
 await page.setViewportSize({width:390,height:844});
 assert.equal(await loadPlot.evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 await loadPlot.focus();await page.keyboard.press('End');
 assert.equal(await page.locator('.chart-tooltip').evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 if(process.env.HARBOUR_TEST_CAPTURE)await page.locator('.history-modal').screenshot({path:'test-results/load-history-mobile.png'});
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 assert.equal(await loadCard.evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 console.log('PASS: load overview and history, three series, averages/peaks, legacy gaps, all layouts, desktop/mobile and keyboard tooltips');
 // First CPU reading has no percentage; later cards describe the actual interval.
 dashboard.servers[0].metrics.cpu=null;dashboard.servers[0].metrics.cpu_sample_seconds=null;
 await page.evaluate(()=>load());
 const cpuCard=page.locator('[data-key="metric:cpu"]');
 assert.equal(await cpuCard.locator('.metric-value').textContent(),'—');
 assert.match(await cpuCard.textContent(),/Waiting for next poll/);
 assert.match(await page.locator('[data-key="server:host-0"] .resource-chip').first().textContent(),/—/);
 dashboard.servers[0].metrics.cpu=25;dashboard.servers[0].metrics.cpu_sample_seconds=180;
 await page.evaluate(()=>load());
 assert.equal(await cpuCard.locator('.metric-value').textContent(),'25.0%');
 assert.match(await cpuCard.textContent(),/3m 0s average/);
 dashboard.servers[0].metrics.cpu=0;dashboard.servers[0].metrics.cpu_sample_seconds=60;
 await page.evaluate(()=>load());
 assert.equal(await cpuCard.locator('.metric-value').textContent(),'0.0%');
 assert.match(await cpuCard.textContent(),/1m 0s average/);
 console.log('PASS: CPU baseline waiting state, actual interval label and genuine zero usage');
 // macOS uses the same resource cards for plain and Docker hosts; temperature
 // stays unavailable and resource history remains accessible for either type.
 dashboard.servers[0].metrics.os='macOS 15.7.1';dashboard.servers[0].metrics.kernel='24.6.0';
 dashboard.servers[0].metrics.temperature={package:null,sensors:[],package_count:0};
 for(const type of ['plain','docker']){
  dashboard.servers[0].server_type=type;await page.evaluate(()=>load());
  assert.match(await page.locator('.host-facts').textContent(),/macOS 15.7.1/);
  assert.equal(await page.locator('[data-key="metric:temperature"] .metric-value').textContent(),'—');
  assert.match(await page.locator('[data-key="metric:load"]').textContent(),/system load/);
  assert.equal(await page.getByRole('button',{name:'Explore history',exact:true}).count(),1);
  assert.equal(await page.locator('#service-search').count(),type==='docker'?1:0);
 }
 await page.evaluate(()=>onboard());
 assert.match(await page.locator('#onboard-form').textContent(),/Docker and Plain server types support Linux\/macOS/);
 assert.match(await page.getByRole('button',{name:'Hostname or IP help',exact:true}).getAttribute('data-help'),/Remote Login/);
 assert.equal(await page.locator('[name="server_type"] option').count(),3);
 await page.locator('[name="username"]').fill('Mac.User');
 assert.equal(await page.locator('[name="username"]').evaluate(el=>el.checkValidity()),true);
 await page.locator('[name="username"]').fill('user;id');
 assert.equal(await page.locator('[name="username"]').evaluate(el=>el.checkValidity()),false);
 await page.locator('[name="username"]').fill('harbour');
 assert.equal(await page.locator('.modal').evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 console.log('PASS: macOS plain and Docker cards, unavailable temperature, history and mobile onboarding');
 // Real sensor panel, history selection, independent scale, source escaping and mobile layout.
 const fan={id:'fan:0',label:'Case fan <img src=x onerror=alert(1)>',value:0,unit:'RPM',source:'hwmon'};
 const power={id:'power:0',label:'DC input',value:18.5,unit:'W',source:'SMC'};
 Object.assign(dashboard.servers[0].metrics,{hardware:[fan,power],batteries:[{name:'BAT0',status:'Full'}]});
 for(let i=0;i<history.points.length;i++)history.points[i].hardware=i<10||i===30?[]:[{...fan,value:1200+i,peak:2000},{...power,value:18.5,peak:25}];
 await page.evaluate(()=>load());
 await page.locator('.hardware-panel>summary').click();
 assert.equal(await page.locator('.hardware-panel img').count(),0);
 assert.match(await page.locator('.hardware-panel').textContent(),/0 RPM/);
 assert.match(await page.locator('.hardware-panel').textContent(),/BAT0: Full/);
 await page.evaluate(()=>load());assert.equal(await page.locator('.hardware-panel').evaluate(el=>el.open),true);
 await page.locator('.hardware-table [data-action=sensor-history]').first().click();
 const sensorPlot=page.locator('[data-chart-keys="sensor"]');await sensorPlot.waitFor();
 assert.match(await sensorPlot.textContent(),/RPM/);assert.doesNotMatch(await sensorPlot.textContent(),/%/);
 await sensorPlot.focus();await page.keyboard.press('End');
 assert.match(await page.locator('.chart-tooltip').textContent(),/1,260 RPM/);
 assert.equal(await page.locator('.chart-tooltip img').count(),0);
 await page.keyboard.press('Home');assert.match(await page.locator('.chart-tooltip').textContent(),/No sample/);
 await page.locator('#history-stat').selectOption('peak');await sensorPlot.focus();await page.keyboard.press('End');
 assert.match(await page.locator('.chart-tooltip').textContent(),/2,000 RPM/);
 await page.locator('#history-sensor').selectOption(JSON.stringify(['power:0','W','SMC']));
 await sensorPlot.focus();await page.keyboard.press('End');assert.match(await page.locator('.chart-tooltip').textContent(),/25 W/);
 await page.evaluate(()=>{const reading={id:'current',label:'Battery current',unit:'A',source:'battery',value:.025,peak:.035};for(const p of historyState.data.points)p.hardware=[reading];historyState.sensor=JSON.stringify(['current','A','battery']);historyState.stat='average';renderHistory();});
 await sensorPlot.focus();await page.keyboard.press('End');assert.match(await page.locator('.chart-tooltip').textContent(),/0.025 A/);
 assert.equal(await page.locator('.history-modal').evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 assert.equal(await page.locator('#history-sensor').evaluate(el=>el.getBoundingClientRect().right<=innerWidth),true);
 if(process.env.HARBOUR_TEST_CAPTURE)await page.locator('.history-modal').screenshot({path:'test-results/hardware-mobile.png'});
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 await page.setViewportSize({width:1280,height:900});
 if(process.env.HARBOUR_TEST_CAPTURE){await page.locator('.hardware-panel').scrollIntoViewIfNeeded();await page.screenshot({path:'test-results/hardware-desktop.png'});}
 console.log('PASS: hardware live panel and history, zero, signed scales, averages/peaks, gaps, escaped source labels, mobile selection');
 // Resource selection mirrors Volumes, survives refresh, and saves typed limits.
 const m=dashboard.servers[0].metrics;
 const row=(id,label,value,unit,group,extra={})=>({id,label,value,unit,group,source:group,monitor:true,warn:false,card:true,present:value!=null,limit_mode:'default',low:null,high:null,...extra});
 m.resources=[row('cpu','CPU',m.cpu,'%','cpu',{warn:true,high:85}),row('memory','Memory',m.memory.percent,'%','memory',{warn:true,high:85}),
  ...['load1','load5','load15'].map((key,i)=>row('resource:'+key,'Load · '+[1,5,15][i]+' min',m[key],'','load',{metric:key})),
  row('resource:fan','Case fan',0,'RPM','hardware',{sensor_id:fan.id,source:fan.source}),
  row('resource:power','DC input',18.5,'W','hardware',{sensor_id:power.id,source:power.source})];
 await page.evaluate(async()=>{cardCache.clear();await load();await loadCardHistory(current(),true);});
 assert.equal(await page.locator('[data-key="resource:resource:fan"]').count(),1);
 assert.match(await page.locator('[data-key="resource:resource:fan"]').textContent(),/0 RPM/);
 assert.equal(await page.locator('[data-key="resource:resource:fan"] svg.mini-chart').count(),1);
 if(process.env.HARBOUR_TEST_CAPTURE){await page.locator('[data-key="resource:resource:fan"]').scrollIntoViewIfNeeded();await page.screenshot({path:'test-results/resource-cards.png'});}
 await page.getByRole('button',{name:'Server settings',exact:true}).click();
 const resourceTable=page.locator('.resource-settings');assert.equal(await resourceTable.locator('tbody tr').count(),7);
 const cpuRow=page.locator('[data-resource-setting="cpu"]'),fanRow=page.locator('[data-resource-setting="resource:fan"]'),powerRow=page.locator('[data-resource-setting="resource:power"]');
 await cpuRow.locator('[data-resource-option=monitor]').uncheck();
 assert.equal(await cpuRow.locator('[data-resource-option=warn]').isChecked(),false);
 assert.equal(await cpuRow.locator('[data-resource-option=card]').isEnabled(),false);
 await fanRow.locator('[data-resource-option=warn]').check();
 assert.equal(await fanRow.locator('[data-resource-limit=mode]').inputValue(),'custom');
 await fanRow.locator('[data-resource-limit=low]').fill('0');
 await fanRow.locator('[data-resource-limit=high]').fill('4500');
 await fanRow.locator('[data-resource-option=card]').uncheck();
 await powerRow.locator('[data-resource-option=monitor]').uncheck();
 await page.evaluate(()=>load());assert.equal(await fanRow.locator('[data-resource-limit=high]').inputValue(),'4500');
 if(process.env.HARBOUR_TEST_CAPTURE)await page.locator('.server-settings-modal').screenshot({path:'test-results/resource-settings-desktop.png'});
 await page.setViewportSize({width:390,height:844});
 assert.equal(await page.locator('.resource-settings-wrap').evaluate(el=>el.getBoundingClientRect().right<=innerWidth&&el.scrollWidth>el.clientWidth),true);
 if(process.env.HARBOUR_TEST_CAPTURE)await page.locator('.server-settings-modal').screenshot({path:'test-results/resource-settings-mobile.png'});
 await page.locator('#server-settings-form button[type=submit]').click();
 await page.getByText('Server settings saved',{exact:true}).waitFor({state:'attached'});
 await page.waitForFunction(()=>!document.querySelector('#server-settings-form').dataset.busy);
 const savedFan=lastSettings.resources.find(r=>r.id==='resource:fan');
 assert.deepEqual(savedFan,{id:'resource:fan',monitor:true,warn:true,card:false,limit_mode:'custom',low:0,high:4500});
 assert.deepEqual(lastSettings.resources.find(r=>r.id==='cpu'),{id:'cpu',monitor:false,warn:false,card:false,limit_mode:'default',low:null,high:null});
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 assert.equal(await page.locator('[data-key="metric:cpu"]').count(),0);
 assert.equal(await page.locator('[data-key="resource:resource:fan"],[data-key="resource:resource:power"]').count(),0);
 await page.getByRole('button',{name:'Server settings',exact:true}).click();
 assert.equal(await fanRow.locator('[data-resource-limit=low]').inputValue(),'0');
 assert.equal(await fanRow.locator('[data-resource-option=warn]').isChecked(),true);
 assert.equal(await powerRow.locator('[data-resource-option=monitor]').isChecked(),false);
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 console.log('PASS: discovered resource cards, per-resource history, Monitor/Warn/Card selection, editable limits, saved state, refresh stability, mobile scrolling');
 { // Per-card layout is shared by the overview, popovers and server overlay.
 for(const r of m.resources)Object.assign(r,{monitor:true,card:true,warn:false,limit_mode:'custom',low:null,high:null});
 await page.setViewportSize({width:1440,height:1100});await page.evaluate(async()=>{document.documentElement.dataset.theme='dark';await load();});
 const grid=page.locator('.resource-card-grid'),cpuCard=grid.locator('[data-resource-card="cpu"]'),loadCard=grid.locator('[data-resource-card="load"]');
 const waitCards=()=>page.waitForFunction(()=>cardSaves.size===0);
 await page.locator('[data-action=card-size-all][data-value=medium]').click();await waitCards();
 const medium=await cpuCard.boundingBox();
 await cpuCard.locator('[data-action=resource-card-settings]').click();
 await page.locator('#resource-card-form [data-action=card-settings-size][data-value=large]').click();
 await page.locator('#resource-card-form button[type=submit]').click();await page.locator('#resource-card-form').waitFor({state:'detached'});
 const large=await cpuCard.boundingBox();assert.equal(large.height,medium.height);assert.equal(large.width,medium.width*1.5);
 assert.equal(await loadCard.getAttribute('data-card-size'),'medium');
 await page.evaluate(()=>load());assert.equal(await cpuCard.getAttribute('data-card-size'),'large');
 await page.getByRole('button',{name:'Server settings',exact:true}).click();
 assert.equal(await page.locator('[data-card-size-value="cpu"]').inputValue(),'large');
 await page.locator('[data-resource-setting="resource:load1"] [data-value=small]').click();
 for(const key of ['load1','load5','load15'])assert.equal(await page.locator('[data-resource-setting="resource:'+key+'"] [data-card-size-value]').inputValue(),'small');
 await page.locator('#server-settings-form button[type=submit]').click();await page.waitForFunction(()=>!document.querySelector('#server-settings-form').dataset.busy);
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();assert.equal(await loadCard.getAttribute('data-card-size'),'small');
 const rowGap=await grid.evaluate(el=>parseFloat(getComputedStyle(el).rowGap)),smallHeight=(medium.height-rowGap)/2;
 assert.equal((await loadCard.boundingBox()).height,smallHeight);
 assert.equal((await grid.locator('[data-resource-card="memory"]').boundingBox()).height,medium.height);
 // Compact names and values open history, including keyboard activation.
 await loadCard.locator('.resource-card-title').click();await page.locator('.history-modal').waitFor();
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 await loadCard.locator('.resource-card-reading').focus();await page.keyboard.press('Enter');await page.locator('.history-modal').waitFor();
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 // The overlay bulk picker also protects unsaved mixed sizes on cancellation.
 await page.getByRole('button',{name:'Server settings',exact:true}).click();
 const sizesBefore=await page.locator('[data-card-size-value]').evaluateAll(els=>els.map(el=>el.value));
 page.once('dialog',dialog=>dialog.dismiss());
 await page.locator('[data-action=overlay-card-size][data-value=small]').click();
 assert.deepEqual(await page.locator('[data-card-size-value]').evaluateAll(els=>els.map(el=>el.value)),sizesBefore);
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 // Invalid warning limits keep the popover open; hiding a card can be reversed in the overlay.
 const fanCard=grid.locator('[data-resource-card="resource:fan"]');await fanCard.locator('[data-action=resource-card-settings]').click();
 await page.locator('#resource-card-form [data-resource-option=warn]').check();await page.locator('#resource-card-form button[type=submit]').click();
 await page.locator('#resource-card-form .form-error').filter({hasText:'Set at least one warning limit'}).waitFor();
 await page.locator('#resource-card-form [data-resource-limit=high]').fill('4000');
 await page.locator('#resource-card-form [data-action=card-settings-size][data-value=small]').click();
 await page.locator('#resource-card-form [data-resource-option=card]').uncheck();
 await page.locator('#resource-card-form button[type=submit]').click();await page.locator('#resource-card-form').waitFor({state:'detached'});assert.equal(await fanCard.count(),0);
 await page.getByRole('button',{name:'Server settings',exact:true}).click();
 assert.equal(await page.locator('[data-resource-setting="resource:fan"] [data-resource-limit=high]').inputValue(),'4000');
 await page.locator('[data-resource-setting="resource:fan"] [data-resource-option=card]').check();
 await page.locator('#server-settings-form button[type=submit]').click();await page.waitForFunction(()=>!document.querySelector('#server-settings-form').dataset.busy);
 if(process.env.HARBOUR_TEST_CAPTURE){await page.locator('.server-settings-modal').evaluate(el=>el.scrollTop=0);await page.screenshot({path:'test-results/card-layout-overlay.png'});}
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();assert.equal(await fanCard.count(),1);
 // Sensor titles/readings route to their own history even without a graph.
 for(const selector of ['.resource-card-title','.resource-card-reading']){
  const target=fanCard.locator(selector),sensor=await target.getAttribute('data-sensor');
  await target.click();await page.locator('.history-modal').waitFor();
  assert.equal(await page.evaluate(()=>historyState.sensor),sensor);
  await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 }
 // Small cards are independent by default; stacking happens only after an explicit drop.
 const firstSmall=await loadCard.boundingBox(),secondSmall=await fanCard.boundingBox();
 assert.equal(secondSmall.y,firstSmall.y);assert.ok(secondSmall.x>firstSmall.x);
 const otherPositions=async()=>grid.locator(':scope>article:not([data-resource-card="resource:fan"])').evaluateAll(els=>els.map(el=>({id:el.dataset.resourceCard,x:el.getBoundingClientRect().x,y:el.getBoundingClientRect().y})));
 const beforeMove=await otherPositions();
 const handle=await fanCard.locator('.resource-card-handle').boundingBox();
 const origin={x:handle.x+handle.width/2,y:handle.y+handle.height/2};
 const drop={x:origin.x+firstSmall.x-secondSmall.x,y:origin.y+smallHeight+rowGap};
 await page.mouse.move(origin.x,origin.y);await page.mouse.down();await page.mouse.move(drop.x,drop.y,{steps:12});
 assert.equal(await page.locator('.resource-card-ghost').count(),1);assert.notEqual(await page.locator('.resource-card-ghost').evaluate(el=>getComputedStyle(el).boxShadow),'none');
 assert.equal(await page.locator('.resource-card-ghost').evaluate(el=>el.offsetHeight),smallHeight);
 assert.equal(await page.locator('.resource-card-slot.invalid').count(),0);
 assert.equal((await page.locator('.resource-card-slot').boundingBox()).x,firstSmall.x);
 await page.evaluate(()=>load());assert.equal(await page.locator('.resource-card-ghost').count(),1);
 if(process.env.HARBOUR_TEST_CAPTURE)await page.screenshot({path:'test-results/card-layout-drag.png'});
 await page.mouse.up();await waitCards();
 assert.equal((await fanCard.boundingBox()).x,firstSmall.x);assert.equal((await fanCard.boundingBox()).y,firstSmall.y+smallHeight+rowGap);
 assert.deepEqual(await otherPositions(),beforeMove);
 await page.reload();await grid.waitFor();
 assert.equal((await fanCard.boundingBox()).x,(await loadCard.boundingBox()).x);
 assert.equal((await fanCard.boundingBox()).y-(await loadCard.boundingBox()).y,smallHeight+rowGap);
 // Move just the lower card to an empty slot. Its former partner stays where it was.
 const stacked=await fanCard.boundingBox(),loadBefore=await loadCard.boundingBox();
 await fanCard.locator('.resource-card-handle').focus();await page.keyboard.press('ArrowRight');await waitCards();
 const separated=await fanCard.boundingBox();assert.ok(separated.x>stacked.x);assert.equal(separated.y,stacked.y);
 assert.deepEqual(await loadCard.boundingBox(),loadBefore);
 await page.evaluate(()=>load());assert.deepEqual(await fanCard.boundingBox(),separated);
 // An occupied slot cannot move another card; Escape cancels without saving.
 const writesBefore=cardWrites.length;
 const moving=await fanCard.locator('.resource-card-handle').boundingBox();
 await page.mouse.move(moving.x+moving.width/2,moving.y+moving.height/2);await page.mouse.down();
 await page.mouse.move(moving.x+moving.width/2+loadBefore.x-separated.x,moving.y+moving.height/2+loadBefore.y-separated.y,{steps:10});
 assert.equal(await page.locator('.resource-card-slot.invalid').count(),1);
 await page.mouse.up();assert.equal(cardWrites.length,writesBefore);assert.deepEqual(await fanCard.boundingBox(),separated);
 await page.mouse.move(moving.x+moving.width/2,moving.y+moving.height/2);await page.mouse.down();await page.mouse.move(moving.x+moving.width/2+20,moving.y+moving.height/2+98,{steps:10});
 await page.keyboard.press('Escape');await page.mouse.up();assert.equal(await page.locator('.resource-card-ghost,.resource-card-slot').count(),0);assert.equal(cardWrites.length,writesBefore);
 rejectCardSave=true;await fanCard.locator('.resource-card-handle').focus();await page.keyboard.press('ArrowDown');await waitCards();
 assert.deepEqual(await fanCard.boundingBox(),separated);
 await page.reload();await grid.waitFor();assert.deepEqual(await fanCard.boundingBox(),separated);
 if(process.env.HARBOUR_TEST_CAPTURE)await page.screenshot({path:'test-results/card-layout-independent.png'});
 const savedOrder=await grid.locator(':scope>article').evaluateAll(els=>els.map(el=>el.dataset.resourceCard));
 // Narrow screens reflow collisions without changing the saved desktop positions.
 const desktopPositions=structuredClone(dashboard.servers[0].card_layout.positions);
 await page.setViewportSize({width:390,height:844});await page.waitForTimeout(150);
 assert.equal(await grid.locator(':scope>article').evaluateAll(els=>els.every((el,i)=>{const a=el.getBoundingClientRect();return a.right<=innerWidth&&els.slice(i+1).every(other=>{const b=other.getBoundingClientRect();return a.right<=b.left||b.right<=a.left||a.bottom<=b.top||b.bottom<=a.top;});})),true);
 assert.deepEqual(dashboard.servers[0].card_layout.positions,desktopPositions);
 await page.setViewportSize({width:1440,height:1100});await page.waitForTimeout(150);
 assert.deepEqual(await fanCard.boundingBox(),separated);
 // Density changes keep order; mobile controls fit and whole-overlay scrolling is preserved.
 const beforeReset=structuredClone(dashboard.servers[0].card_layout),writesBeforeReset=cardWrites.length;
 page.once('dialog',dialog=>{assert.match(dialog.message(),/mixed sizes/);dialog.dismiss();});
 await page.locator('[data-action=card-size-all][data-value=large]').click();await waitCards();
 assert.deepEqual(dashboard.servers[0].card_layout,beforeReset);assert.equal(cardWrites.length,writesBeforeReset);
 page.once('dialog',dialog=>dialog.accept());
 await page.locator('[data-action=card-size-all][data-value=large]').click();await waitCards();assert.deepEqual(await grid.locator(':scope>article').evaluateAll(els=>els.map(el=>el.dataset.resourceCard)),savedOrder);
 assert.equal(await loadCard.evaluate(el=>[...el.querySelectorAll('.metric-label,.resource-card-body,.resource-card-details')].every(n=>n.getBoundingClientRect().bottom<=el.getBoundingClientRect().bottom)),true);
 await page.waitForTimeout(250);
 if(process.env.HARBOUR_TEST_CAPTURE){await page.evaluate(()=>document.querySelector('#toasts').style.visibility='hidden');await page.screenshot({path:'test-results/card-layout-large.png'});}
 await page.setViewportSize({width:390,height:844});await page.waitForTimeout(150);
 for(const size of ['small','medium','large']){
  await page.locator('[data-action=card-size-all][data-value='+size+']').click();await waitCards();
  assert.equal(await grid.locator(':scope>article').evaluateAll(els=>els.every(el=>el.getBoundingClientRect().right<=innerWidth)),true);
  assert.deepEqual(await grid.locator(':scope>article').evaluateAll(els=>[...new Set(els.map(el=>el.getBoundingClientRect().height))]),[size==='small'?smallHeight:medium.height]);
  if(size==='small'){
   assert.equal(await grid.locator(':scope>article').evaluateAll(els=>els.every(el=>[...el.querySelectorAll('.metric-label,.metric-value,.load-values')].every(n=>n.getBoundingClientRect().bottom<=el.getBoundingClientRect().bottom))),true);
   if(process.env.HARBOUR_TEST_CAPTURE)await page.screenshot({path:'test-results/card-layout-small-mobile.png'});
  }
 }
 await cpuCard.locator('[data-action=resource-card-settings]').click();assert.equal(await page.locator('.resource-card-popover').evaluate(el=>el.getBoundingClientRect().right<=innerWidth&&el.getBoundingClientRect().left>=0),true);
 await page.waitForTimeout(250);
 if(process.env.HARBOUR_TEST_CAPTURE)await page.screenshot({path:'test-results/card-layout-mobile.png'});
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 await page.getByRole('button',{name:'Server settings',exact:true}).click();
 assert.equal(await page.locator('.resource-settings-wrap').evaluate(el=>el.scrollHeight===el.clientHeight),true);
 await page.getByRole('button',{name:'Close dialog',exact:true}).click();
 // A regular user's card settings only submit their personal layout.
 await page.evaluate(()=>{state.user.role='user';renderMain();});
 assert.ok(await grid.locator('.resource-card-handle').count()>0);
 await fanCard.locator('[data-action=resource-card-settings]').click();
 assert.match(await page.locator('#modal-title').textContent(),/Case fan/);
 assert.equal(await page.locator('#resource-card-form [data-resource-setting],[data-volume]').count(),0);
 await page.locator('#resource-card-form [data-action=card-settings-size][data-value=small]').click();
 await page.locator('#resource-card-form button[type=submit]').click();await page.locator('#resource-card-form').waitFor({state:'detached'});
 assert.deepEqual(Object.keys(cardWrites.at(-1)),['layout']);
 assert.ok(cardWrites.length>=8);
 console.log('PASS: independent Small slots, optional stacking, empty-slot drop preview, saved positions, occupied-slot protection, cancellation, equal-height 1.5x Large cards, individual and shared sizes, popover warning limits, overlay sync, hide/restore, shadow dragging, polling guard, keyboard ordering, reload persistence, save rollback, mobile fit');
 }
 assert.deepEqual(errors,[]);assert.ok(requests>=4);
 console.log('PASS: changed-value rendering, desktop/mobile scroll, focus/caret, expanded panels, persistent animation, live progress/log scroll, task counts, collapsible filters, refresh-all, chart hover/touch/keyboard/missing values, container and Activity status colours, bulk notification dismissal, inline stack chips, combined service filters and matching-only bulk actions');
 }finally{await browser.close();server.close();}
})().catch(err=>{console.error(err);server.close();process.exitCode=1;});
