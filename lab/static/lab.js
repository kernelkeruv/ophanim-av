import {$,$$,icon,tool,kindIcon,stageNames,fmtSize,clock,esc,date,stamp,bars,api,notify,copy} from './ui.js'
import {showPlayer,position,seek,control,markers,pause,release} from './player.js'

const app=$('#app'), modal=$('#modal')
const brand='<div class="brand"><img src="/static/mark.svg" alt="">Ophanim AV<span>Cloud Lab</span></div>'
const tabs=[['workspace','PanelsTopLeft','Workspace'],['sources','Cloud','Sources & devices'],['activity','History','Activity']]
let state, item, selectedId, view='workspace', pane='notes', kind='all', query='', newest=true
let refreshVersion=0, submitting=false
const guide='<a class="btn" download href="/api/hosting-guide">Download hosting guide</a>'
const current=()=>state?.cases.find(c=>c.id===state.case_id)
const currentCase=()=> 'cases/'+state.case_id
const filePath=()=> 'evidence/'+item.id
const pending=job=>['queued','running'].includes(job.status)
const example=()=>current()?.reference.startsWith('DEMO-')
const text=(label,value)=>value==null||value===''?'':`<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`
const original=()=>`<a class="btn" download href="/api/${filePath()}/original">${icon('Download',16)}Download original</a>`
const blank=(ico,name,detail,extra='')=>`<div class="blank">${icon(ico,31)}<h2>${esc(name)}</h2><p>${esc(detail)}</p>${extra}</div>`
const addButton=`<button type="button" class="btn primary" data-act="add">${icon('Plus',17)}Add evidence</button>`
const createButton=`<button type="button" class="btn primary" data-act="create">${icon('Plus',17)}New case</button>`
function header(){
  return `<header>${brand}
    <nav class="nav" aria-label="Lab navigation">${tabs.map(([id,ic,label])=>
       `<button class="${view===id?'active':''}" data-view="${id}">${icon(ic,17)}${label}</button>`).join('')}</nav>
    <div class="row account">
      <span class="online row"><i class="dot"></i><span>Lab online</span></span>
      ${tool('help','CircleHelp','Lab guide',19)}
      <button class="avatar" title="Workspace account" aria-label="Workspace account" data-act="account">AV</button>
    </div></header>`
}
function caseBar(){
  const active=current()
  return `<div class="between casebar">
    <div class="row case-title">
      <button class="case-select" data-act="cases" title="Switch or create case">
        ${icon('FolderClosed',23)}<h1 class="clip">${esc(active.title)}</h1>${icon('ChevronDown',19)}
      </button>
      ${active.reference?`<span class="case-ref clip">${esc(active.reference)}</span>`:''}
    </div>
    <div class="actions"><button class="btn" data-act="export">${icon('Download',16)}Export case</button>${addButton}</div>
  </div>`
}
function workspace(){
  if(!current())return `<div class="welcome card">${blank('FolderPlus','Create your first case','Organize evidence, notes and analysis in one private workspace.',createButton)}</div>`
  if(!state.evidence.length)return caseBar()+`<div class="welcome card">${blank('CloudUpload','This case is ready for evidence','Drop photos, video or audio here, or choose a cloud source.',addButton)}</div>`
  return caseBar()+`
    <main class="board">
      <aside class="card side library">
        <div class="between panel-head"><div class="row"><h2>Evidence</h2><span class="count" id="file-count"></span></div>
           ${tool('filter','ListFilter','Filter and sort evidence',19)}</div>
        <label class="search">${icon('Search',16)}<input type="search" placeholder="Search evidence" aria-label="Search evidence"></label>
        <div class="list"></div>
        <div class="list-footer between"><span id="total"></span><button class="text-btn" data-act="filter">${icon('ArrowUpDown',14)}Sort</button></div>
      </aside>
      <section class="center">
        <section class="card player" aria-label="Media viewer"></section>
        <section class="card notes" aria-label="Findings and notes">
          <div class="between notes-head"></div><div class="notes-list"></div>
        </section>
      </section>
      <aside class="card side inspector"></aside>
    </main>`
}
function render(){
  release()
  app.innerHTML=header()+'<div class="container">'+(view==='workspace'?workspace():view==='sources'?sources():activity())+'</div>'
  if(view==='workspace' && item){
    const input=$('.search input')
    input.value=query
    input.oninput=()=>{query=input.value;library()}
    library()
    showPlayer(item)
    details()
    notes()
  }
}
function library(){
  const files=state.evidence.filter(f=>(kind==='all'||kind===f.kind) &&
     [f.name,f.source,f.sha256,f.kind].join(' ').toLowerCase().includes(query.trim().toLowerCase()))
  if(!newest)files.reverse()
  $('#file-count').textContent=files.length
  $('.library .icon').classList.toggle('chosen',kind!=='all'||!newest)
  $('.list').innerHTML=files.map(f=>{
    const meta=f.metadata
    const status=pending(f)?'Analyzing…':f.status==='failed'?'Check analysis':meta.duration?clock(meta.duration):fmtSize(f.size)
    return `<button class="file ${f.id===selectedId?'selected':''}" data-file="${f.id}" aria-pressed="${f.id===selectedId}" title="${esc(f.name)}">
      <span class="thumb ${f.kind}">${f.kind==='audio'?bars(meta.waveform):Object.keys(meta).length?
        `<img alt="" loading="lazy" src="/api/evidence/${f.id}/preview">`:icon(kindIcon[f.kind])}</span>
      <span class="grow"><span class="clip file-name">${esc(f.name)}</span>
        <span class="meta">${icon(kindIcon[f.kind],13)}${esc(f.name.split('.').pop().toUpperCase())} <span>·</span> ${status}</span>
      </span></button>`
  }).join('')||'<div class="small-empty">No matches. <button class="text-btn" data-act="reset">Clear filters</button></div>'
  $('#total').textContent=files.length+' file'+(files.length===1?'':'s')+' · '+fmtSize(files.reduce((sum,f)=>sum+f.size,0))
}
function notes(){
  const rows=pane==='notes'?[...item.notes].sort((a,b)=>a.time-b.time):item.events
  $('.notes-head').innerHTML=`<div class="tabs">
    <button data-pane="notes" class="${pane==='notes'?'active':''}">Notes <span class="count">${item.notes.length}</span></button>
    <button data-pane="events" class="${pane==='events'?'active':''}">Detections <span class="count">${item.events.length}</span></button>
    </div><button class="add" data-act="note">${icon('Plus',16)}Add note</button>`
  $('.notes-list').innerHTML=rows.map(n=>`<div class="note">
    ${item.kind==='image'?icon(n.text?'StickyNote':'ScanLine',16):
      `<button class="timestamp" data-seek="${n.time}" title="Jump to ${clock(n.time,true)}">${clock(n.time,true)}</button>`}
    <div>${n.text?esc(n.text):`<b>${esc(n.label)}</b> <span>${esc(n.detail)}</span>`}</div>
    ${n.created?`<span class="note-date" title="${stamp(n.created)}">${date(n.created)}</span>`:''}</div>`).join('')||
    `<div class="small-empty">${pane==='notes'?'Add a note to record your observations.':pending(item)?'Analysis is in progress.':'No events detected. Try another analysis stage.'}</div>`
  markers(item)
}
function details(){
  const m=item.metadata
  const check=state.audit.find(a=>a.evidence_id===item.id && ['SHA-256 verified','Verification failed'].includes(a.action))
  const verified=check?.action==='SHA-256 verified'
  const jobs=state.jobs.filter(j=>j.evidence_id===item.id)
  const last=jobs.find(pending)||jobs[0]
  const target=last?.device_id?state.devices.find(d=>d.id===last.device_id)?.name||'Paired device':'Cloud Lab'
  $('.inspector').innerHTML=`
    <div class="between panel-head"><h2>File details</h2>${tool('metadata','TableProperties','View all metadata',18)}</div>
    <section class="section"><h3>Media information</h3>
      <dl>${text('Format',item.name.split('.').pop().toUpperCase())}${text('File size',fmtSize(item.size))}
      ${text('Duration',m.duration?clock(m.duration,true):'')}
      ${text('Resolution',m.width?m.width+' × '+m.height:'')}${text('Frame rate',m['Frame rate'])}
      ${text('Codec',m.codec==='H264'?'H.264':m.codec)}${text('Audio',m.Audio?.split(' · ').slice(0,2).join(' · '))}
      ${text('Brightness',m['Mean brightness'])}</dl>
    </section>
    <section class="section"><h3>Provenance</h3>
      <dl>${text('Source',item.source)}${text('Added',date(item.created))}${text('Time',item.created.slice(11,19)+' UTC')}
      ${text('Captured',m.captured?.replace('T',' '))}</dl>
    </section>
    <section class="section">
      <div class="between"><h3>File integrity</h3>${check?`<span class="pill ${verified?'ok':'bad'}" title="${stamp(check.created)}">${icon(verified?'ShieldCheck':'CircleAlert',14)}${verified?'Verified':'Mismatch'}</span>`:''}</div>
      <div class="hash"><div class="between"><span class="small muted">SHA-256</span>${tool('copyHash','Copy','Copy SHA-256',14)}</div>
        <code>${esc(item.sha256)}</code></div>
      <div class="row"><button class="text-btn" data-act="verify">${icon('RefreshCw',14)}Verify integrity</button></div>
    </section>
    <section class="section">
      <div class="between"><h3>Analysis</h3><span class="pill ${item.status==='ready'?'ok':item.status==='failed'?'bad':''}">${esc(({ready:'Complete',failed:'Failed',queued:'Queued',running:'Running'})[item.status])}</span></div>
      <p class="stat">${esc(stageNames[last?.stage]||'Media inspection')} · ${esc(target)}</p>
      ${item.error?`<p class="stat bad">${esc(item.error)}</p>`:''}
      ${m.Inspection?`<p class="stat">${esc(m.Inspection)}</p>`:''}
      <button class="btn" data-act="jobs">${icon('Activity',15)}Analysis history</button>
    </section>`
}
function select(id) {
  const next=state.evidence.find(f=>f.id===id)
  if(!next)return
  item=next; selectedId=id; pane='notes'
  if(view!=='workspace') {view='workspace';render();return}
  $$('.file').forEach(el=>{
    el.classList.toggle('selected',el.dataset.file===id)
    el.setAttribute('aria-pressed',el.dataset.file===id)
  })
  showPlayer(item); details(); notes()
  $('.inspector').scrollTop=$('.notes-list').scrollTop=0
  if(matchMedia('(max-width:760px)').matches)$('.center').scrollIntoView({block:'start',behavior:'smooth'})
}
function activity(){
  if(!current())return workspace()
  return caseBar()+`<main class="card wide"><div class="between panel-head"><h2>Case activity</h2>
    <button class="btn" data-act="refresh">${icon('RefreshCw',15)}Refresh</button></div>
    <p class="intro">Recorded actions for this case and workspace device changes. Times are in UTC.</p>
    ${state.audit.map(a=>`<div class="log-row">
      <span class="muted small">${stamp(a.created)}</span><strong>${esc(a.action)}</strong>
      ${a.evidence_id?`<button data-file="${a.evidence_id}" class="clip">${esc(a.detail)}</button>`:`<span class="muted">${esc(a.detail)}</span>`}</div>`).join('')}
    </main>`
}
function sources() {
  const row=(ic,name,sub,button)=>`<div class="source-row row"><div class="tile">${icon(ic,21)}</div>
    <div class="grow"><h3>${esc(name)}</h3><p>${esc(sub)}</p></div>${button}</div>`
  return `<div class="casebar between"><h1>Sources & devices</h1>
    <button class="btn primary" data-act="pair">${icon('Plus',16)}Pair device</button></div>
  <main class="sourcegrid">
  <section class="card wide"><div class="between panel-head"><h2>Cloud sources</h2>
    <button class="text-btn" data-act="setup">${icon('Settings2',16)}Setup guide</button></div>
    <p class="intro">Read media from storage folders enabled on your lab server. Only selected files are copied into the case.</p>
    ${state.remotes.map((alias,i)=>row('Cloud',alias,alias==='Demo storage'?'Sample folder on the lab server':'Configured folder',
       `<button class="btn" data-remote="${i}">Browse${icon('ChevronRight',15)}</button>`)).join('')}
    ${row('CloudUpload','Browser upload','Select files on this computer or phone.',current()?addButton:createButton)}
    ${row('FolderOpen','Drive, iCloud & photo libraries','Connect storage or use your device’s file picker.','<button class="btn" data-act="setup">How to connect</button>')}
  </section>
  <section class="card wide"><div class="between panel-head"><h2>Processing devices</h2><button class="icon" data-act="refresh" aria-label="Refresh devices">${icon('RefreshCw',16)}</button></div>
    <p class="intro">Analysis runs on the cloud server by default. Pair a trusted OphanimAV computer to send recordings or run selected jobs.</p>
    ${row('Server','Cloud Lab','Default processing location','<span class="pill ok">Online</span>')}
    ${state.devices.map(d=>row('Laptop',d.name,d.last_seen?'Last seen '+stamp(d.last_seen):'Waiting for device',
      `<button class="btn" data-revoke="${d.id}">Revoke</button>`)).join('')}
    <button class="text-btn connect" data-act="pair">${icon('Link2',17)}Pair an OphanimAV device</button>
  </section></main>`
}
function signedOut(){
  refreshVersion++
  modal.close()
  release()
  state=item=selectedId=null
  app.innerHTML=`<div class="login"><form class="card" id="login">${brand}<h1>Sign in to your lab</h1>
    <label>Workspace password<input name="password" type="password" autocomplete="current-password" required></label>
    <button class="btn primary">Sign in</button><p id="login-error" role="alert"></p></form></div>`
  $('#login').onsubmit=async e=>{
    e.preventDefault()
    try{await api('login',{password:e.target.password.value});await refresh()}
    catch(err){$('#login-error').textContent=err.message}
  }
}
window.addEventListener('signedout',signedOut)
async function refresh({caseId=state?.case_id, pick=selectedId, soft=false}={}){
  const version=++refreshVersion
  try{
    const next=await api('state'+(caseId?'?case_id='+encodeURIComponent(caseId):''))
    if(version!==refreshVersion)return
    const prev=item, old=state
    if(soft)pick=selectedId
    state=next
    schedulePoll()
    item=state.evidence.find(f=>f.id===pick)||state.evidence[0]
    selectedId=item?.id
    if(!soft || !prev || !item || prev.id!==item.id || state.case_id!==old.case_id){
      render()
    }else{
      $('.online').innerHTML='<i class="dot"></i><span>Lab online</span>'
      if(view==='sources' && JSON.stringify(old.devices)!==JSON.stringify(next.devices))render()
      if(view==='workspace'){
        if(JSON.stringify(old.evidence)!==JSON.stringify(next.evidence))library()
        if(JSON.stringify(prev)!==JSON.stringify(item)||old.audit.length!==state.audit.length){
          details(); notes()
          if(!Object.keys(prev.metadata).length && (Object.keys(item.metadata).length||prev.error!==item.error))showPlayer(item)
        }
      }else if(view==='activity' && old.audit.length!==next.audit.length)render()
    }
  }catch(err){
    if(version!==refreshVersion)return
    if(!state)app.innerHTML=blank('CircleAlert','Could not open Cloud Lab',err.message,'<button class="btn" data-act="refresh">Retry</button>')
    else if($('.online'))$('.online').innerHTML='<i class="dot down"></i><span>Reconnecting</span>'
    if(!soft)notify(err.message,true)
  }
}

function show(title,content,submit='',callback=null) {
  pause()
  modal.innerHTML=`<form id="action"><div class="between dialog-head"><h2 id="modalTitle">${esc(title)}</h2>
      ${tool('close','X','Close')}</div>
    <div class="dialog-body">${content}</div>
    <div id="error" role="alert"></div>
    ${submit?`<div class="dialog-actions"><button type="button" class="btn" data-act="close">Cancel</button>
      <button type="submit" class="btn primary" id="confirm">${esc(submit)}</button></div>`:''}
    </form>`
  const form=$('#action')
  form.onsubmit=async e=>{
    e.preventDefault()
    if(!callback || submitting)return
    const confirm=$('#confirm')
    const label=confirm.textContent
    try{
      submitting=true
      confirm.disabled=true; confirm.textContent='Working…'
      $('#error').textContent=''
      const result=await callback(new FormData(form))
      if(result!==false && form.isConnected)modal.close()
    }catch(error){if($('#error'))$('#error').textContent=error.message}
    finally{submitting=false;confirm.disabled=false;confirm.textContent=label}
  }
  if(!modal.open)modal.showModal()
  modal.scrollTop=0
  $('input:not([type=hidden]):not([type=file]),textarea',modal)?.focus()
}
const option=(action,ic,label,detail='')=>`<button type="button" class="option" data-act="${action}">${icon(ic,20)}
    <span class="grow">${esc(label)}${detail?`<small>${esc(detail)}</small>`:''}</span>${icon('ChevronRight',16)}</button>`
const codeBlock=str=>`<div class="snippet"><code>${esc(str)}</code>${tool('copy','Copy','Copy',15)}</div>`
const hint=msg=>`<div class="hint">${icon('Info',17)}<div>${esc(msg)}</div></div>`
function chooseCase(){
  show('Cases',state.cases.map(c=>`<button type="button" data-case="${c.id}" class="option">
      ${icon('FolderClosed')}<span class="grow">${esc(c.title)}<small>${esc(c.reference)} · ${c.count} files</small></span>
      ${state.case_id===c.id?icon('Check'):''}</button>`).join('')+createButton)
}
async function openCase(id) {
  modal.close()
  view='workspace';kind='all';query='';pane='notes'
  await refresh({caseId:id,pick:null})
}
function uploadDialog(files=[]){
  const label=esc(current().title)
  show('Add evidence',`<p>Upload to <b>${label}</b>. The lab stores the original bytes and inspects each file on the server.</p>
    ${state.preview?hint('Use sample files in this preview. Set up a private HTTPS server before storing sensitive evidence.'):''}
    <label class="drop" id="zone">${icon('CloudUpload',32)}<strong>Drop files here or browse</strong>
      <span>Video, audio and images · Up to 2 GB each</span>
      <input type="file" multiple accept="audio/*,image/*,video/*,.heic,.heif,.mov,.mkv,.m4a" id="files" aria-label="Select evidence files">
    </label><div id="chosen"></div>
    ${option('cloud','Cloud','Browse cloud storage','Transfer directly from configured sources')}
    ${option('devices','MonitorSmartphone','OphanimAV devices','Send media from a paired workstation')}`,
    'Upload files',async()=>batch([...files],false))
  const update=()=>{
    $('#chosen').innerHTML=[...files].map(file=>`<div class="between small"><span class="clip">${esc(file.name)}</span><span>${fmtSize(file.size)}</span></div>`).join('')
    $('#confirm').disabled=!files.length
  }
  $('#files').onchange=e=>{files=e.target.files;update()}
  $('#zone').ondrop=e=>{e.preventDefault();e.stopPropagation();files=[...e.dataTransfer.files];update()}
  update()
}
async function batch(files,remote){
  if(!files.length)throw Error('Select at least one file.')
  const base=currentCase()
  let first,duplicates=0, imported=0
  const failures=[]
  $('.dialog-body').innerHTML='<p id="step"></p><progress></progress>'
  for(const [i,file] of files.entries()){
    const data=remote?{alias:remote,path:file,import_archive:file.toLowerCase().endsWith('.zip')}:new FormData()
    if(!remote)data.append('file',file)
    $('#step').textContent='Importing '+(i+1)+' of '+files.length+' · '+(remote?file:file.name)
    try{
      const result=await api(base+(remote?'/remote':'/evidence'),data)
      first ||= result.id
      if(data.import_archive){
        imported+=result.added
        duplicates+=result.duplicates
        if(result.failed)failures.push(file+' — '+result.failed+' archive entries failed')
      }else if(result.duplicate)duplicates++;else imported++
    }catch(err){failures.push((remote?file:file.name)+' — '+err.message)}
    if(!modal.open)return
  }
  kind='all';query='';pane='notes';view='workspace'
  await refresh({pick:first})
  const message=imported+' added'+(duplicates?' · '+duplicates+' duplicates skipped':'')
  if(failures.length){
    show('Upload summary',`<p>${message} · ${failures.length} failed</p>${failures.map(f=>`<p>${esc(f)}</p>`).join('')}`)
    return false
  }
  notify(message)
}
async function cloud(index=0) {
  if(!current())return actions.create()
  if(!state.remotes.length)return actions.setup()
  const alias=state.remotes[index]
  show('Add from cloud storage',`<label>Source<select id="alias">${state.remotes.map((s,i)=>
     `<option value="${i}" ${index===i?'selected':''}>${esc(s)}</option>`).join('')}</select></label>
    <div class="row"><input id="folder" aria-label="Relative path" placeholder="Folder path (optional)">
      <button type="button" class="btn" id="browse">List files</button></div>
    <div class="remote-files"></div>
    <div hidden id="archive-info">${hint('A ZIP selection imports all supported media inside it. The lab records the archive hash and discards the temporary ZIP. Keep the original export. Limit of 200 media files and 2 GiB expanded per ZIP.')}</div>
    <p class="small">Select files to copy into ${esc(current().title)}. The server reads the source directly.</p>`,
    'Add selected', data=>batch(data.getAll('file'),alias))
  const results=$('.remote-files'), confirm=$('#confirm')
  $('#alias').onchange=e=>cloud(Number(e.target.value))
  let request=0
  async function list(){
    const id=++request
    results.textContent='Listing files…';confirm.disabled=true;$('#archive-info').hidden=true
    try{
      const {files}=await api('sources?'+new URLSearchParams({alias,path:$('#folder').value.trim()}))
      if(id!==request)return
      results.innerHTML=files.map(f=>`<label class="pick"><input name="file" value="${esc(f.path)}" type="checkbox">
         <span class="grow">${esc(f.path)}</span><small>${fmtSize(f.size)}</small></label>`).join('')||
         '<p>No supported media found in this folder.</p>'
      if(files.length>=200)results.innerHTML+='<p>Showing the first 200 files. Enter a subfolder to narrow the list.</p>'
    }catch(err){results.textContent=err.message}
  }
  results.onchange=()=>{
    const checked=$$('input:checked',results)
    const archive=checked.some(input=>input.value.toLowerCase().endsWith('.zip'))
    $('#archive-info').hidden=!archive
    confirm.textContent=archive?'Import including ZIP contents':'Add selected'
    confirm.disabled=!checked.length
  }
  $('#browse').onclick=list
  await list()
}
function analyze(){
  const available=[
    ['inspect','Inspect metadata and measure audio levels and visual changes. Up to 5 minutes of media.'],
    ['context','Find scene changes and camera-compensated motion in video.'],
    ['speech','Transcribe speech with cached Whisper weights.'],
    ['objects','Locate objects using configured local YOLO weights.']
  ].filter(([id])=>id==='inspect'||(id==='context'?item.kind==='video':id==='speech'?item.kind!=='image':item.kind!=='audio'))
  const eid=filePath()
  show('Run analysis',`<p>${esc(item.name)}</p>
    <label>Process on<select name="device"><option value="">Cloud Lab · Server</option>
    ${state.devices.map(d=>`<option value="${d.id}">${esc(d.name)} · Paired device</option>`).join('')}</select></label>
    <div id="transfer" hidden>${hint('This gives the paired computer access to a copy of the original for processing. Start the worker on that computer.')}</div>
    <div class="stages">${available.map(([id,desc])=>`<label class="pick"><input type="radio" name="stage" value="${id}" ${id===(item.kind==='video'?'context':'inspect')?'checked':''}>
      <span><b>${stageNames[id]}</b><small>${esc(desc)}</small></span></label>`).join('')}</div>
    <p class="small">Additional stages cover up to 15 minutes. Speech and object detection require models on the chosen machine. Verify detections against the original.</p>`,
    'Start analysis',async data=>{
      await api(eid+'/jobs',{stage:data.get('stage'),device_id:data.get('device')||null})
      pane='events'
      await refresh({soft:true})
      notes()
      notify('Analysis queued')
    })
  const device=$('[name=device]')
  function updateStages(){
    $('#transfer').hidden=!device.value
    for(const field of $$('input[name=stage]',modal)){
      field.disabled=!device.value && ['objects','speech'].includes(field.value) && !state.model_stages.includes(field.value)
      const label=$('b',field.parentElement)
      label.textContent=stageNames[field.value]+(field.disabled?' · Unavailable on server':'')
      if(field.disabled && field.checked)$('input[value=inspect]',modal).checked=true
    }
  }
  device.onchange=updateStages
  updateStages()
}
function fileOptions(){
  show(item.name,`${option('metadata','TableProperties','All metadata')}${option('share','Share2','Share with a device')}
      ${option('jobs','ListChecks','Analysis history')}${option('verify','ShieldCheck','Verify SHA-256')}
      ${original()}`)
}
function share(){
  show('Share an original',`<p>Allow a paired device to download ${esc(item.name)}. Removing access does not delete previous downloads.</p>
    ${state.devices.map(d=>`<div class="between"><span>${esc(d.name)}</span>
        <button type="button" class="btn" data-share="${d.id}" data-evidence="${item.id}">${item.shared_with.includes(d.id)?'Remove access':'Allow download'}</button></div>`).join('')||option('pair','Laptop','Pair a device')}
    ${item.shared_with.length?'<p>Run this on an authorized computer to add the file to the local review library.</p>'+codeBlock('python lab/device.py pull '+item.id):''}`)
}
function pair(){
  if(state.preview)return show('Pair a device',`<p>This private preview uses a browser sign-in. To pair a workstation, run the standalone Lab on a private HTTPS host.</p>
    <p>In that Lab, open Sources & devices, choose Pair device and enter the generated token on your computer. You can then upload selected files or assign analysis to that machine.</p>${guide}`)
  show('Pair a device',`<p>Use a trusted computer that runs OphanimAV. It can see case names, upload files, and download originals you share or assign to it.</p>
    <label>Device name<input required name="name" maxlength="90" placeholder="Review workstation"></label>`,'Generate token',async data=>{
      const device=await api('devices',{name:data.get('name')})
      await refresh({soft:true})
      if(view==='sources')render()
      show('Finish pairing',`<p>From the OphanimAV source folder on the computer, run</p>
        ${codeBlock('python lab/device.py pair --url '+location.origin)}
        <p>Enter this device token at the prompt. It is shown only once. Store it privately.</p>
        ${codeBlock(device.token)}
        <p>To use the computer for analysis, leave this command running.</p>${codeBlock('python lab/device.py work')}
        <button type="button" class="btn primary" data-act="devices">View devices</button>`)
      return false
    })
}
const actions={
  close:()=>modal.close(),
  cases:chooseCase,
  create:()=>show('New case',`<label>Case name<input required maxlength="140" name="title" placeholder="Case name"></label>
    <label>Reference (optional)<input name="reference" maxlength="80" placeholder="Case number"></label>`,'Create case',
     async data=>openCase((await api('cases',Object.fromEntries(data))).id)),
  add:()=>uploadDialog(),cloud:()=>cloud(),analyze,fileOptions,share,pair,
  refresh:()=>refresh(),
  devices:()=>{modal.close();view='sources';render()},
  copyHash:()=>copy(item.sha256),
  verify:async()=>{
    const checked=item
    const {valid}=await api('evidence/'+checked.id+'/verify',{})
    await refresh({soft:true})
    show(valid?'Integrity verified':'Integrity check failed',`<p>${esc(checked.name)}</p>${hint(valid?
       'The current SHA-256 matches the hash recorded at intake. Authenticity requires separate review.':
       'The stored original is missing or has changed. Investigate before relying on this file.')}
       ${codeBlock(checked.sha256)}<p class="small">This check is recorded in Activity.</p>`)
  },
  filter:()=>show('Filter and sort evidence',`<label>Media type<select name="kind">${['all','video','audio','image'].map(k=>
      `<option value="${k}" ${kind===k?'selected':''}>${k==='all'?'All files':k[0].toUpperCase()+k.slice(1)}</option>`).join('')}</select></label>
    <label>Order<select name="order"><option value="new">Newest first</option><option value="old" ${newest?'':'selected'}>Oldest first</option></select></label>`,'Apply',
    data=>{kind=data.get('kind');newest=data.get('order')==='new';library()}),
  reset:()=>{query=$('.search input').value='';kind='all';library()},
  metadata:()=>show('All metadata',`<p>${esc(item.name)}</p><dl>${text('Source',item.source)}${text('Added (UTC)',item.created)}
     ${text('Bytes',item.size)}${Object.entries(item.metadata).filter(([key])=>key!=='waveform').map(([k,v])=>text(k,v)).join('')}</dl>
     ${sourceDetails(item)}
     <h3>Evidence ID</h3>${codeBlock(item.id)}<h3>Original SHA-256</h3>${codeBlock(item.sha256)}${original()}`),
  jobs:()=>show('Analysis history',`<p>${esc(item.name)}</p>${state.jobs.filter(j=>j.evidence_id===item.id).map(j=>
     `<div class="job"><div class="between"><b>${esc(stageNames[j.stage])}</b><span class="tag">${esc(j.status)}</span></div>
     <small>${stamp(j.created)} · ${esc(j.device_id?state.devices.find(d=>d.id===j.device_id)?.name||'Paired device':'Cloud Lab')}</small>
     ${j.error?`<p>${esc(j.error)}</p>`:''}</div>`).join('')}
     <button class="btn" type="button" data-act="analyze">Run analysis</button>`),
  note:()=>{
    const at=position(), path=filePath()
    show('Add note',`<p>${esc(item.name)}${item.kind==='image'?'':' · '+clock(at,true)}</p>
      <label>Observation<textarea name="text" rows="4" maxlength="8000" required placeholder="Record what you observed…"></textarea></label>
      <p class="small">Saved notes stay in the case record and appear in exported reports.</p>`,'Save note',async data=>{
        const {id}=await api(path+'/notes',{text:data.get('text'),time:at})
        pane='notes';await refresh({soft:true});notes()
        const idx=[...item.notes].sort((a,b)=>a.time-b.time).findIndex(n=>n.id===id)
        $$('.note')[idx]?.scrollIntoView({block:'nearest'})
        notify('Note saved')
      })
  },
  export:()=>show('Export case',`<p>${esc(current().title)} · ${state.evidence.length} files</p>
      <p>Includes recorded SHA-256 hashes, file metadata, source labels, analysis, notes and case activity. Original media stays in the lab.</p>
      <a class="btn primary" href="/api/${currentCase()}/manifest" download>${icon('FileJson',17)}Download JSON manifest</a>
      <button type="button" data-act="print" class="btn">${icon('FileText',17)}Print report / Save PDF</button>
      ${hint('Exports may contain private information. Check all automated findings before legal use.')}`),
  print:printReport,
  setup:()=>show('Connect storage',`<h3>Google Drive, iCloud Drive and other storage</h3>
    <p>On your lab server, authorize a compatible rclone remote outside the browser. Prefer read-only access. Enable only the intended folder in OPHANIM_LAB_REMOTES and restart the server.</p>
    ${codeBlock('{"Review folder":"drive:Cases/Intake"}')}
    <p>See lab/DEPLOY.md for setup. Configured folders appear under Sources & devices. The server copies selected items directly.</p>
    <h3>Google Photos and iCloud Photos</h3><p>Send a Google Takeout export to a connected Drive folder. Browse that folder and select the ZIP to import its media on the server. You can also use exported iCloud originals in a connected folder, or select photos in your phone’s browser.</p>
    ${state.preview?hint('Demo storage uses a sample directory. No personal cloud accounts are connected to this preview.'):''}
    ${guide}`),
  help:()=>show('Cloud Lab guide',`<h3>Review a case</h3><p>Use the folder menu to create or switch cases. Add evidence from a browser, an enabled storage folder or a paired OphanimAV computer.</p>
    <p>Select a recording. Click the waveform to seek, use Space to play and pause, and press the arrow keys to step by the estimated frame duration. Choose Add note to mark the current time.</p>
    <h3>Check the record</h3><p>Hash verification compares the stored bytes with the intake hash. Review the original before drawing conclusions. All times in the activity log use UTC.</p>
    ${example()?hint('Sample case only. Unrelated Pexels traffic clips and generated roadway noise demonstrate the controls. The annotations are examples.'):''}
    ${option('setup','Cloud','Connect storage')}${option('devices','Laptop','Sources & devices')}`),
  account:()=>show('Lab account',`<h3>Workspace owner</h3>
    ${state.preview?hint('Owner-only Cloud preview. Use sample media here. Set up a private HTTPS server for persistent use with devices.'):
     '<p>Single-owner session. Sign out before leaving this computer.</p><button type="button" class="btn" data-act="logout">Sign out</button>'}
    ${option('help','CircleHelp','Lab guide')}`),
  logout:async()=>{await api('logout',{});signedOut()}
}

function sourceDetails(file){
  return (file.provenance||[]).map(row=>`<h3>${esc(row.source)} · ${stamp(row.created)}</h3>
    <dl>${Object.entries(row.details).map(([k,v])=>text(({path:'Source path',archive:'Archive',member:'Member',archive_sha256:'Archive SHA-256'})[k]||k,v)).join('')}</dl>`).join('')
}
function printReport(){
  modal.close()
  const report=document.createElement('article')
  report.id='report'
  report.innerHTML=`<h1>${esc(current().title)}</h1>
    <p>Ophanim AV Cloud Lab · ${esc(current().reference)} · ${stamp(new Date())}</p>
    <p>Case review report. Checksums are from intake. Verify observations against originals. Machine detections are leads only.</p>
    ${state.evidence.map(f=>`<section><h2>${esc(f.name)}</h2><p>${esc(f.source)} · ${stamp(f.created)} · ${f.size} bytes</p>
      <code>SHA-256 ${f.sha256}</code>
      <dl>${Object.entries(f.metadata).filter(([k])=>k!=='waveform').map(([k,v])=>text(k,v)).join('')}</dl>
      ${sourceDetails(f)}
      <h3>Review notes</h3>${f.notes.map(n=>`<p>${clock(n.time,true)} · ${esc(n.text)} (${stamp(n.created)})</p>`).join('')||'None'}
      <h3>Automated findings</h3>${f.events.map(n=>`<p>${clock(n.time,true)} · ${esc(n.label)} · ${esc(n.detail)}</p>`).join('')||'None'}</section>`).join('')}
      <h2>Case activity</h2>${state.audit.filter(a=>a.evidence_id||a.action==='Case created').map(a=>`<p>${stamp(a.created)} · ${esc(a.action)} · ${esc(a.detail)}</p>`).join('')}`
  document.body.append(report)
  window.addEventListener('afterprint',()=>report.remove(),{once:true})
  window.print()
}
async function click(e){
  const el=e.target.closest('button,[data-act],[data-seek]')
  if(!el||submitting||el.disabled||(el.form && el.type==='submit'))return
  const d=el.dataset
  if(d.view){view=d.view;render();await refresh({soft:true})}
  else if(d.file)select(d.file)
  else if(d.pane){pane=d.pane;notes();$('.notes-list').scrollTop=0}
  else if(d.seek!=null){pause();seek(d.seek)}
  else if(d.case)await openCase(d.case)
  else if(d.remote!=null)await cloud(Number(d.remote))
  else if(d.revoke){
    const device=state.devices.find(x=>x.id===d.revoke)
    show('Revoke device',`<p>End access for ${esc(device.name)} and stop accepting results from its pending jobs? Copies already downloaded remain on the device.</p>`,
      'Revoke',async()=>{await api('devices/'+d.revoke,null,'DELETE');await refresh();notify('Device revoked')})
  }else if(d.share){
    if(item.id!==d.evidence)throw Error('The file changed. Reopen sharing for the selected file.')
    const endpoint='evidence/'+d.evidence+'/share'
    if(item.shared_with.includes(d.share))await api(endpoint+'/'+d.share,null,'DELETE')
    else await api(endpoint,{device_id:d.share})
    await refresh({soft:true});share()
  }else if(d.act==='copy')await copy($('code',el.parentElement).textContent)
  else if(Object.hasOwn(actions,d.act))await actions[d.act]()
  else if(d.act)await control(d.act)
}
document.addEventListener('click',e=>click(e).catch(err=>notify(err.message,true)))
modal.oncancel=e=>{if(submitting)e.preventDefault()}
modal.onclose=()=>{if(!modal.open)modal.innerHTML=''}
modal.onclick=e=>{
  if(e.target!==modal||submitting)return
  const box=modal.getBoundingClientRect()
  if(e.clientX<box.left||e.clientX>box.right||e.clientY<box.top||e.clientY>box.bottom)modal.close()
}
document.addEventListener('keydown',e=>{
  if(modal.open||!item||view!=='workspace'||e.target.closest('input,textarea,select,button,a')||e.ctrlKey||e.metaKey||e.altKey)return
  const action={Space:'play',ArrowLeft:'prevFrame',ArrowRight:'nextFrame'}[e.code]
  if(action){e.preventDefault();control(action).catch(err=>notify(err.message,true))}
})
window.addEventListener('dragover',e=>e.preventDefault())
window.addEventListener('drop',e=>{
  e.preventDefault()
  if(current() && !modal.open && e.dataTransfer.files.length) uploadDialog([...e.dataTransfer.files])
})
let pollTimer
function schedulePoll(){
  clearTimeout(pollTimer)
  pollTimer=setTimeout(poll,state?.jobs.some(pending)?1800:12000)
}
async function poll(){
  if(!document.hidden && state && !modal.open && !submitting)await refresh({soft:true})
  if(state)schedulePoll()
}
refresh()
