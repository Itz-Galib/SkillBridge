/* One absolute 60,000 ms clock; interactions operate live DOM/React controls. */
const stage = document.getElementById('stage');
const el = id => document.getElementById(id);
const scenes = {};
let currentScene = '', events = [], nextEvent = 0, started = 0, frameId = 0, hiddenAt = 0;
window.__demo = { state: 'ready', duration: 60000, elapsed: 0, scene: '', actions: [], errors: [] };
const camera = () => `<div class="demo-camera"><svg viewBox="0 0 160 185" aria-hidden="true"><path fill="#617a8a" d="M5 185q7-66 75-66t75 66"/><path fill="#ddc3ad" d="M62 107h36v33H62z"/><ellipse cx="80" cy="71" rx="36" ry="46" fill="#e4c9b0"/><path fill="#344656" d="M44 75q-11-62 35-63 49-3 40 66l-10-31q-38 14-54-2z"/><path d="M62 72h8m21 0h8" stroke="#3b4a53" stroke-width="3" stroke-linecap="round"/><path d="M69 94q11 8 23-1" fill="none" stroke="#956d5d" stroke-width="2"/></svg><small>MOCK camera preview</small></div>`;

// Keep shell labels aligned with current navigation (including newly added tools).
candidateNav.splice(7, 0, ['mcp','MCP tools','privacy'], ['agent','AI Copilot','analytics']);
adminNav.splice(12, 0, ['mcp','MCP tools','privacy'], ['agent','AI Copilot','analytics']);
companyNav.splice(6, 0, ['mcp','MCP tools','privacy'], ['agent','AI Copilot','analytics']);
const oldCandidateShell = candidateShell;
candidateShell = (active, title, content) => {
  let html = oldCandidateShell(active, title, content);
  // The original shell split its last item by fixed index. Correct the grouping
  // after adding the current source's MCP/Copilot navigation.
  const sidebar = document.createElement('div'); sidebar.innerHTML = html;
  const groups = sidebar.querySelectorAll('.sidebar-group');
  const navButtons = candidateNav.map(([id,label,name]) => `<button type="button" data-nav="${id}" class="${active===id?'active':''}"><span>${icon(name)}</span>${label}</button>`);
  groups[0].innerHTML = '<p>WORKSPACE</p>' + navButtons.slice(0,4).join('');
  groups[1].innerHTML = '<p>GROWTH</p>' + navButtons.slice(4,-1).join('');
  groups[2].innerHTML = '<p>ACCOUNT</p>' + navButtons.slice(-1).join('');
  return sidebar.innerHTML;
};

function setupContent() {
  const perm = (id,title,hint,button) => `<div class="ies-perm" id="perm-${id}"><span class="ies-perm-icon">${id==='camera'?'◉':id==='microphone'?'♩':id==='share'?'▣':'⛶'}</span><div class="ies-perm-text"><b>${title}</b><span>${hint}</span></div><button type="button" class="ies-perm-btn" data-perm="${id}" disabled>${button}</button></div>`;
  return `<div class="page-title"><div><span class="eyebrow">SKILL DEVELOPMENT</span><h1>Initial Exam Setup</h1></div></div><div class="demo-setup-grid"><div>
  <article class="ies-card"><div class="ies-card-head"><div><span class="ies-kicker">SYSTEM CHECK</span><h3>Initial Exam Setup</h3></div></div><div class="ies-chips">${['Desktop device','Browser supported','Network stable','Face & phone detection ready','Face verification model ready'].map(s=>`<span class="ies-chip ok">✓ ${s}</span>`).join('')}</div></article>
  <article class="ies-card"><span class="ies-kicker">STEP 1</span><h3>Monitoring Consent</h3><p>Local face, phone and sound-level monitoring. Event-triggered camera and screen snapshots are kept for authorized human review. No continuous video or raw audio is stored. Flags never automatically fail you.</p><label class="ies-check"><input id="monitoring-consent" type="checkbox">I consent to this exam monitoring and time-limited screenshot storage.</label></article>
  <article class="ies-card"><span class="ies-kicker">STEP 2</span><h3>Camera &amp; Microphone</h3>${perm('camera','Camera','Used for the identity check and on-device monitoring.','Enable camera')}${perm('microphone','Microphone','Local sound-level check only; audio is never recorded.','Enable microphone')}</article>
  <article class="ies-card"><span class="ies-kicker">STEP 3</span><h3>Identity Verification</h3><label class="ies-check"><input id="manual-review" type="checkbox" disabled>If comparison is unavailable, I acknowledge referral to human identity review; this is not an automatic rejection.</label></article>
  <article class="ies-card"><span class="ies-kicker">STEP 4</span><h3>Screen Sharing &amp; Full-screen</h3>${perm('share','Screen sharing','Choose “Entire screen” in the browser picker.','Enable screen sharing')}${perm('fullscreen','Full-screen mode','Do this last. Leaving full-screen pauses the exam.','Enable full-screen')}</article></div>
  <aside class="demo-setup-aside"><h3>Initial Exam: CV + Fundamentals</h3><p><strong>40 questions · 40 minutes</strong></p><ul><li>20 fundamental questions</li><li>16 CV-skill questions</li><li>4 project / scenario probes</li></ul><div id="setup-preview">${camera()}</div><p id="setup-identity" class="muted">Identity check pending</p><p class="muted">MOCK permissions · no devices accessed</p><button id="start-initial" class="btn" disabled>Start Initial exam · 40 minutes</button></aside></div>`;
}
function examContentCurrent() {
  const flags = [['Camera','On'],['Microphone','On'],['Face verification','Manual review'],['Face','One face'],['Phone','None seen'],['Voice','Quiet'],['Screen share','Active'],['Full screen','Active'],['Tab focus','In exam'],['Copy / paste','Blocked'],['Marked questions','None']];
  return `<section class="tech-exam exam3"><header class="exam3-top"><div class="exam3-title"><span class="exam3-kind">Initial exam</span><b>Question <span id="exam-number">39</span> of 40</b><span class="exam3-saving">Saved</span></div><div class="exam3-progress"><div class="exam3-progress-track"><span id="exam-progress" style="width:95%"></span></div><small id="exam-answered">38 / 40 answered</small></div><div class="exam3-timer"><span>Time left</span><b id="exam-timer">02:18</b></div></header>
  <div class="exam3-grid"><aside class="exam3-nav"><div class="exam3-nav-head"><b>Questions</b><span>40 total</span></div><div class="exam3-qgrid">${Array.from({length:40},(_,i)=>`<button class="exam3-q ${i<38?'answered':i===38?'current':'todo'}" data-q="${i+1}">${i+1}</button>`).join('')}</div><ul class="exam3-legend"><li><i class="sw current"></i>Current</li><li><i class="sw answered"></i>Answered</li><li><i class="sw skipped"></i>Skipped</li><li><i class="sw"></i>Not answered</li><li><i class="sw flag">⚑</i>Flagged</li></ul><div class="exam3-actions"><button class="exam3-submit" id="exam-submit" disabled>Submit assessment</button><button class="exam3-quit">Quit assessment</button></div></aside>
  <main class="exam3-main"><fieldset class="exam3-fieldset"><article class="exam3-card"><div class="exam3-card-head"><span class="exam3-chip" id="question-chip">Question 39</span><span class="exam3-meta" id="exam-meta">SQL · Medium · MCQ · 2 marks</span><button class="exam3-flag-btn" id="exam-flag">⚑ Flag Question</button></div><div class="exam3-card-body"><h3 class="exam3-question" id="exam-question">Which SQL clause filters grouped rows after aggregation?</h3><div class="exam3-options" id="exam-options">${['WHERE','HAVING','GROUP BY','ORDER BY'].map((s,i)=>`<label class="exam3-opt" data-option="${i}"><input type="radio" name="q39"><span class="exam3-opt-letter">${String.fromCharCode(65+i)}</span><span class="exam3-opt-text">${s}</span></label>`).join('')}</div><p class="exam3-note">Your answer is saved as you move. You can revisit any question before submitting.</p></div></article><nav class="exam3-pager"><button class="exam3-pg prev">← Previous</button><span id="question-count" class="exam3-pager-count">39 / 40</span><button class="exam3-pg next" id="exam-next">Next Question →</button></nav></fieldset></main>
  <aside class="exam3-side"><section class="exam3-cam"><div class="exam3-side-head"><b>Camera</b><span class="exam3-live on">Live · MOCK</span></div>${camera()}</section><section class="exam3-flags"><div class="exam3-side-head"><b>Monitoring flags</b><span class="exam3-count warn">Manual review</span></div><ul class="exam3-flag-list">${flags.map(([label,value])=>`<li class="exam3-flag ${label==='Face verification'?'warn':'ok'}"><i></i><span>${label}</span><b ${label==='Marked questions'?'id="marked-count"':''}>${value}</b></li>`).join('')}</ul><p class="exam3-evidence">Advisory signals only. Human review, never automatic failure.</p></section></aside></div></section>`;
}

function normalizeFixtureContent(html) {
  return html.replace(/86/g,'76').replace(/78/g,'50').replace(/87/g,'100').replace(/15 Nov 2026|16 Nov 2026|Tue 17 November/g,'18 Nov 2026');
}
function makeScene(name, html) {
  let node = el('scene-'+name);
  if (!node) { node = document.createElement('div'); node.id = 'scene-'+name; node.className='scene'; stage.insertBefore(node,el('report-overlay')); }
  node.innerHTML = normalizeFixtureContent(html); scenes[name] = node;
}
function buildScenes() {
  window.resetActual();
  for (const id of ['report-overlay','action-overlay','honesty-overlay','company-drawer']) el(id).style.display='none';
  makeScene('dashboard',candidateShell('overview','Dashboard',dashboardContent().replace('2 completed','0 completed').replace('Latest score: 86%','Verify your skills').replace('1 active','0 active').replace('2 confirmed skills','3 claimed skills')));
  makeScene('journey',candidateShell('journey','Skill Journey','<div class="page-title"><div><span class="eyebrow">SKILL DEVELOPMENT</span><h1>Skill journey</h1></div></div><div id="actual-profile"></div>'));
  makeScene('setup',candidateShell('journey','Initial Exam Setup',setupContent()));
  makeScene('exam',examContentCurrent());
  makeScene('result-pending',candidateShell('exams','My Exams',resultContent(false)));
  makeScene('admin-reviews',adminShell('assessments','Assessment reviews',adminAssessmentContent()));
  makeScene('admin-integrity',adminShell('integrity','Exam integrity',adminIntegrityContent().replace('no hard flags','manual identity review').replace('No integrity flags recorded for this attempt.','Identity comparison unavailable: candidate acknowledged manual review.').replace('No trust reasons recorded. Clipboard, window and screen-share events are all clear.','Camera, microphone, screen-share and full-screen event records reviewed. Identity confirmation remains a human decision.')));
  makeScene('result-published',candidateShell('exams','My Exams',resultContent(true)));
  for (const [kind,title] of [['learning','Learning & Retakes'],['agent','AI Copilot'],['passport','Skill Passport'],['mcp','MCP tools'],['jobs','Find Jobs'],['applications','My Applications']]) makeScene(kind,candidateShell(kind,title,`<div id="actual-${kind}"></div>`));
  makeScene('credential','<div id="actual-credential"></div>');
  makeScene('company',companyShell('applicants','Applicants',companyContent()));
  // Replace the old report prose with inspectable reference / original response.
  el('report-overlay').querySelector('.ad-eval-card').innerHTML = `<div class="ad-eval-head"><b>Q39 · SQL aggregation</b><span class="ad-eval-status approved">Stored-key check</span></div><div class="demo-review-fields"><div><b>Question</b>Which SQL clause filters grouped rows after aggregation?</div><div><b>Original response</b>HAVING</div><div><b>Stored reference</b>HAVING filters groups after aggregation.</div><div><b>Reviewed marks</b>2 / 2 · original answer preserved</div></div><p class="muted" style="margin-top:12px">MOCK evidence fixture · all descriptive marks reviewed against stored rubrics.</p>`;
  // Remove misleading selection copy: passports are automatically issued.
  scenes['result-published'].querySelector('.row:last-child')?.remove();
  const pending = scenes['result-pending'].querySelector('.assessment-objective span');
  pending.innerHTML = 'MCQ-only feedback · MOCK prepared attempt<br><small>Provisional, not your final assessment score.</small>';
  for(const row of scenes['result-published'].querySelectorAll('.gaps li'))if(row.querySelector('strong')?.textContent==='Python')row.querySelector('.muted').textContent='Intermediate';
  bindLocalControls();
}

function bindLocalControls() {
  const consent = el('monitoring-consent');
  consent.onchange = () => document.querySelectorAll('[data-perm]').forEach(b=>b.disabled=!consent.checked);
  const ready = new Set();
  document.querySelectorAll('[data-perm]').forEach(b=>b.onclick=()=>{
    const id=b.dataset.perm; ready.add(id); b.textContent=({camera:'Camera active',microphone:'Microphone active',share:'Screen sharing active',fullscreen:'Full-screen active'})[id]; b.className='ies-pill'; b.disabled=true; b.closest('.ies-perm').classList.add('done');
    if(id==='camera') el('manual-review').disabled=false;
    checkReady();
  });
  el('manual-review').onchange=()=>{el('setup-identity').textContent='Manual review acknowledged';checkReady();};
  function checkReady(){el('start-initial').disabled=!(consent.checked&&el('manual-review').checked&&ready.size===4);}
  el('start-initial').onclick=()=>{window.__demo.actions.push({kind:'start',at:window.__demo.elapsed});};
  document.querySelectorAll('[data-option]').forEach(n=>n.onclick=()=>{
    document.querySelectorAll('[data-option]').forEach(other=>other.classList.remove('on'));
    n.classList.add('on'); n.querySelector('input').checked=true; el('exam-next').dataset.saved='true';
  });
  el('exam-flag').onclick=()=>{el('exam-flag').classList.toggle('on');el('marked-count').textContent=el('exam-flag').classList.contains('on')?'1 flagged':'None';};
  el('exam-next').onclick=()=>{
    if(!el('exam-next').dataset.saved)throw Error('Question 39 must have an answer');
    el('exam-number').textContent='40';el('question-chip').textContent='Question 40';el('question-count').textContent='40 / 40';el('exam-meta').textContent='SQL · Medium · SQL · 2 marks';
    el('exam-question').textContent='Count every row in the customers table. Return one column named total.';
    el('exam-options').innerHTML='<details class="exam3-schema" open><summary>SQL schema</summary><pre>customers(id INTEGER PRIMARY KEY, name TEXT, city TEXT)</pre></details><div class="exam3-answer-head"><b>Your answer</b><span>SQL editor</span></div><textarea class="exam3-textarea" id="sql-answer" rows="4" placeholder="SELECT ..."></textarea><button class="exam3-ghost" id="run-sql">Run SQL</button><pre class="exam3-sqlout" id="sql-output" hidden></pre>';
    document.querySelector('[data-q="39"]').className='exam3-q answered';document.querySelector('[data-q="40"]').className='exam3-q current';
    el('exam-answered').textContent='39 / 40 answered';el('exam-progress').style.width='97.5%';
    el('run-sql').onclick=()=>{if(!el('sql-answer').value.trim())throw Error('SQL response missing');el('sql-output').hidden=false;el('sql-output').textContent='total\n20';};
    el('sql-answer').oninput=()=>{el('exam-submit').disabled=!el('sql-answer').value.trim();};
  };
  el('exam-submit').onclick=()=>{el('exam-answered').textContent='40 / 40 answered';el('exam-progress').style.width='100%';};
  el('view-report').onclick=()=>el('report-overlay').style.display='grid';
  for(const id of ['report-close','report-done'])el(id).onclick=()=>el('report-overlay').style.display='none';
  el('approve-academic').onclick=()=>el('action-overlay').style.display='grid';
  el('action-confirm').onclick=()=>{if(!el('action-reason').value.trim())throw Error('Academic reason required');el('action-overlay').style.display='none';window.__demo.academic=true;};
  el('approve-honesty').onclick=()=>el('honesty-overlay').style.display='grid';
  el('honesty-confirm').onclick=()=>{if(!el('honesty-reason').value.trim())throw Error('Honesty reason required');el('honesty-overlay').style.display='none';window.__demo.honesty=true;};
  for(const id of ['review-candidate','review-candidate-2'])el(id).onclick=()=>{if(!window.mockFixtureState().shared)throw Error('Employer evidence requires candidate consent');el('company-drawer').style.display='flex';};
  stage.onclick=event=>{
    const link=event.target.closest('a');
    if(link){event.preventDefault();if(link.getAttribute('href')?.startsWith('#/p/'))show('credential');}
  };
}

const mounted = new Set();
function show(name) {
  if(!scenes[name])throw Error('Unknown scene: '+name);
  Object.values(scenes).forEach(n=>n.classList.remove('active'));
  scenes[name].classList.add('active'); currentScene=name; window.__demo.scene=name;
  if(['journey','learning','agent','passport','credential','mcp','jobs','applications'].includes(name)&&!mounted.has(name)){
    window.mountActual('actual-'+(name==='journey'?'profile':name),name==='journey'?'profile':name);mounted.add(name);
  }
  window.__demo.actions.push({kind:'scene',name,at:window.__demo.elapsed});
}
function fitStage(){stage.style.transform=`scale(${Math.min(innerWidth/1440,innerHeight/900)})`;}
addEventListener('resize',fitStage);
function find(selector) {
  let root=scenes[currentScene];
  const overlay=[...stage.querySelectorAll('.ad-modal-backdrop,.cr-drawer-backdrop')].find(n=>n.style.display&&n.style.display!=='none');
  if(overlay)root=overlay;
  if(selector.startsWith('#')&&el(selector.slice(1)))return el(selector.slice(1));
  const [css,text]=selector.split('|');
  const nodes=[...root.querySelectorAll(css)];
  const node=text?nodes.find(n=>n.textContent.trim()===text):nodes[0];
  if(!node)throw Error(`Target missing in ${currentScene}: ${selector}`);
  return node;
}
function prepareTarget(selector) {
  const node=find(selector);
  const r=node.getBoundingClientRect(),s=stage.getBoundingClientRect();
  if(r.top<s.top+12||r.bottom>s.bottom-15)node.scrollIntoView({block:'center',behavior:'instant'});
  return node;
}
function move(selector) {
  const node=prepareTarget(selector),r=node.getBoundingClientRect(),s=stage.getBoundingClientRect(),scale=s.width/1440;
  el('cursor').style.transitionDuration='400ms';el('cursor').style.transform=`translate(${(r.left-s.left+r.width*.45)/scale}px,${(r.top-s.top+r.height*.5)/scale}px)`;
}
function doClick(selector) {
  const node=find(selector); if(node.disabled)throw Error('Disabled target: '+selector);
  const r=node.getBoundingClientRect(),s=stage.getBoundingClientRect();
  if(r.width===0||r.height===0||r.top<s.top-1||r.bottom>s.bottom+1)throw Error('Target not visible: '+selector);
  el('cursor').classList.remove('clicking');void el('cursor').offsetWidth;el('cursor').classList.add('clicking');node.click();
  const cr=el('cursor').getBoundingClientRect(),scale=s.width/1440;
  const cursorError=Math.hypot(cr.left-(r.left+r.width*.45),cr.top-(r.top+r.height*.5))/scale;
  window.__demo.actions.push({kind:'click',selector,scene:currentScene,at:window.__demo.elapsed,cursorError});
}
function setInput(selector,value) {
  const node=find(selector);node.focus({preventScroll:true});
  const proto=node instanceof HTMLTextAreaElement?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto,'value').set.call(node,value);node.dispatchEvent(new Event('input',{bubbles:true}));
}
function at(seconds, fn){events.push({at:Math.round(seconds*1000),fn});}
function clickAt(seconds, selector, after) {at(seconds-.44,()=>move(selector));at(seconds,()=>{doClick(selector);after?.();});}
function typeAt(seconds,selector,text,duration=.8) {
  at(seconds-.1,()=>prepareTarget(selector));
  for(let i=1;i<=text.length;i++)at(seconds+duration*i/text.length,()=>setInput(selector,text.slice(0,i)));
}
function timeline() {
  events=[];nextEvent=0;
  at(0,()=>show('dashboard'));
  clickAt(1.8,'[data-nav="journey"]',()=>show('journey'));
  clickAt(2.8,'button|Use sample CV');
  clickAt(3.7,'button|Analyse CV');
  clickAt(5.0,'summary');
  clickAt(7.3,'button|Confirm skills');
  at(8,()=>show('setup'));
  clickAt(8.6,'#monitoring-consent');
  clickAt(9.4,'[data-perm="camera"]');
  clickAt(10.2,'[data-perm="microphone"]');
  clickAt(11.0,'#manual-review');
  clickAt(11.8,'[data-perm="share"]');
  clickAt(12.6,'[data-perm="fullscreen"]');
  clickAt(13.5,'#start-initial');
  at(14,()=>show('exam'));
  clickAt(15.0,'[data-option="1"]');
  clickAt(15.7,'#exam-flag');
  clickAt(16.5,'#exam-next');
  typeAt(16.8,'#sql-answer','SELECT COUNT(*) AS total FROM customers;',1.3);
  clickAt(19.0,'#run-sql');
  clickAt(20.5,'#exam-submit');
  at(21,()=>show('result-pending'));
  at(23,()=>show('admin-reviews'));
  clickAt(23.8,'#view-report');
  clickAt(25.4,'#report-close');
  clickAt(26.1,'#approve-academic');
  typeAt(26.4,'#action-reason','Stored keys, rubrics and original responses reviewed.',1.0);
  clickAt(28.1,'#action-confirm');
  at(29,()=>show('admin-integrity'));
  clickAt(29.8,'#approve-honesty');
  typeAt(30.2,'#honesty-reason','Timeline reviewed; manual identity referral resolved.',1.0);
  clickAt(32.1,'#honesty-confirm');
  at(33,()=>{if(!window.__demo.academic||!window.__demo.honesty)throw Error('Both reviews required');show('result-published');});
  at(34.7,()=>move('.gaps'));
  clickAt(35.7,'[data-nav="learning"]',()=>show('learning'));
  clickAt(37.8,'button|Mark started');
  clickAt(39.7,'[data-nav="agent"]',()=>show('agent'));
  clickAt(40.6,'button|Study plan');
  clickAt(41.4,'button|Send');
  clickAt(44.0,'.copilot-accept');
  clickAt(45.0,'[data-nav="passport"]',()=>show('passport'));
  clickAt(46.5,'a|Open');
  at(47.7,()=>move('.credential-table-wrap'));
  at(49,()=>show('mcp'));
  typeAt(49.2,'input[aria-label="Passport id or share link"]','mock-passport-2026',.4);
  clickAt(50.3,'button|Verify');
  at(50.9,()=>move('.mcp-result'));
  at(51.9,()=>show('jobs'));
  typeAt(52.2,'input[aria-label="Search jobs"]','SQL',.4);
  clickAt(53.8,'button|Apply now');
  clickAt(55.0,'[data-nav="applications"]',()=>show('applications'));
  clickAt(56.2,'.application-consent input');
  at(57,()=>show('company'));
  clickAt(58.1,'#review-candidate-2');
  events.sort((a,b)=>a.at-b.at);
}

function fail(error){window.__demo.errors.push(error.message);window.__demo.state='error';console.error(error);cancelAnimationFrame(frameId);el('end-card').classList.add('show');}
function tick(now) {
  if(window.__demo.state!=='playing')return;
  const elapsed=Math.min(60000,Math.max(0,now-started));window.__demo.elapsed=elapsed;
  el('progress').style.width=(elapsed/600)+'%';el('progress').setAttribute('aria-valuenow',String(elapsed/1000));
  try{while(nextEvent<events.length&&events[nextEvent].at<=elapsed)events[nextEvent++].fn();}catch(error){fail(error);return;}
  if(currentScene==='exam'){const sec=138-Math.floor((elapsed-14000)/1000);el('exam-timer').textContent=String(Math.floor(sec/60)).padStart(2,'0')+':'+String(sec%60).padStart(2,'0');}
  if(elapsed>=60000){window.__demo.state='complete';window.__demo.finishedAt=now;window.__demo.playbackMs=60000;el('end-card').classList.add('show');el('cursor').classList.remove('clicking');return;}
  frameId=requestAnimationFrame(tick);
}
function play() {
  cancelAnimationFrame(frameId);mounted.clear();buildScenes();timeline();
  window.__demo={state:'playing',duration:60000,elapsed:0,scene:'',actions:[],errors:[],academic:false,honesty:false};
  el('play-overlay').classList.add('hide');el('end-card').classList.remove('show');el('progress').style.width='0';
  el('action-reason').value='';el('honesty-reason').value='';started=performance.now();window.__demo.startedAt=started;hiddenAt=0;
  frameId=requestAnimationFrame(tick);
}
// Preserve all actions when the tab is hidden: 60 seconds of visible playback.
document.addEventListener('visibilitychange',()=>{
  if(window.__demo.state!=='playing')return;
  if(document.hidden){hiddenAt=performance.now();cancelAnimationFrame(frameId);}
  else if(hiddenAt){started+=performance.now()-hiddenAt;hiddenAt=0;frameId=requestAnimationFrame(tick);}
});
el('play').onclick=play;el('replay').onclick=play;
fitStage();buildScenes();show('dashboard');
