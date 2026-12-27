import {$,$$,api,clock,esc,icon,notify,stamp} from './ui.js'
import {position} from './player.js'

const button=(id,label,style='')=>`<button type="button" data-act="${id}" class="btn ${style}">${label}</button>`
const external=(url,label)=>`<a class="text-btn" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label)} ${icon('ExternalLink',14)}</a>`
const guide=(topic,label)=>`<a class="btn" download href="/api/providers/guide/${topic}">${icon('Download',15)}${label}</a>`
const selectOptions=rows=>rows.map(([id,name])=>`<option value="${esc(id)}">${esc(name)}</option>`).join('')
const check=(name,label)=>`<label class="pick"><input type="checkbox" name="${name}"><span>${esc(label)}</span></label>`
const setting=(id,action)=>`<button type="button" class="btn" data-${action}="${esc(id)}">Remove</button>`
const modelName=(catalog,m)=>[catalog[m.provider]?.name||m.provider,m.model,m.resource].filter(Boolean).join(' · ')
const targets=[
  ['Microsoft Azure','https://portal.azure.com/#browse/Microsoft.Compute%2FVirtualMachines'],
  ['Google Compute Engine','https://console.cloud.google.com/compute/instances'],
  ['Amazon EC2','https://console.aws.amazon.com/ec2/'],
  ['Apple Mac','https://developer.apple.com/documentation/foundationmodels']
]

export function connections({get,show,option,hint,codeBlock,refresh,batch,activate}){
  const modal=$('#modal')
  function page(){
    const {state,current,createButton,addButton}=get()
    const {models,catalog}=state.models
    const row=(ic,name,sub,action)=>`<div class="source-row row"><div class="tile">${icon(ic,21)}</div>
      <div class="grow"><h3>${esc(name)}</h3><p>${esc(sub)}</p></div>${action}</div>`
    const card=(name,action,desc,content)=>`<section class="card wide">
      <div class="between panel-head"><h2>${name}</h2>${action}</div><p class="intro">${desc}</p>${content}</section>`
    return `<div class="casebar between"><h1>Sources & devices</h1>
      ${button('pair',icon('Plus',16)+'Pair device','primary')}</div>
      <main class="sourcegrid">
      ${card('AI models',button('addModel',icon('Plus',15)+'Add model'),
        'Use a developer API key to connect a model. Review the exact input before each request.',
        models.map(m=>row('MessageSquareText',catalog[m.provider].name,[m.model,m.resource].filter(Boolean).join(' · '),setting(m.id,'remove-model'))).join('')||
        row('KeyRound','OpenAI, Claude & Gemini','Azure OpenAI, Vertex AI, Bedrock and more',button('addModel','View providers'))+
        row('ShieldCheck','Review before sending','Choose the text and optional JPEG for each request.',guide('models','Guide')))}
      ${card('Compute',button('refresh',icon('RefreshCw',14)+'Refresh'),
        'Run analysis here or assign a job to a paired computer or virtual machine.',
        row('Server','Cloud Lab','Default processing location','<span class="pill ok">Online</span>')+
        state.devices.map(d=>row('Laptop',d.name,d.last_seen?'Last seen '+stamp(d.last_seen):'Waiting for device',
           `<button type="button" class="btn" data-revoke="${d.id}">Revoke</button>`)).join('')+
        row('Cpu','Cloud workers','Azure, Google Cloud, AWS or a Mac',button('compute','Set up')))}
      ${card('Cloud storage',guide('storage','Setup guide'),
        'Copy selected files from a server-authorized folder. Connect OneDrive, Google Drive, iCloud Drive, Dropbox or object storage.',
        state.remotes.map((alias,i)=>row('Cloud',alias,alias==='Demo storage'?'Sample folder on this server':'Configured storage folder',
           `<button type="button" class="btn" data-remote="${i}">Browse${icon('ChevronRight',15)}</button>`)).join('')+
        row('FolderOpen','Storage accounts','Choose an approved account and subfolder.',button('storage','Manage folders')))}
      ${card('Photo libraries & uploads',button('setup','Setup guide'),
        'Choose individual photos or videos, or browse exported files in connected storage.',
        row('Images','Google Photos',state.photos?'Select items using Google Photos Picker.':'Use the Picker API or a Takeout export.',button('photos',state.photos?'Choose media':'Set up'))+
        row('Aperture','iCloud Photos','Browse a connected album or choose files on your device.',button('icloud','Options'))+
        row('CloudUpload','Browser upload','Add photos, video or audio from this device.',current?addButton:createButton))}
      </main>`
  }

  function addModel(){
    const {models:settings}=get().state
    const providers=Object.entries(settings.catalog)
    const canSave=settings.enabled && window.isSecureContext
    show('Add an AI model',`<label>Provider<select name="provider">${selectOptions(providers.map(([id,p])=>[id,p.name]))}</select></label>
      <div id="console" class="between"></div>
      <label id="resource"><span></span><input maxlength="120" name="resource" autocomplete="off"></label>
      <label>Model or deployment ID<input ${canSave?'required':'readonly'} maxlength="200" name="model" autocomplete="off" spellcheck="false"></label>
      ${canSave?`<label>API key<input required name="key" type="password" autocomplete="off" maxlength="16384" placeholder="Paste the provider key"></label>
        <p class="small">Saved in a private file on your server. Saving makes no provider request. Usage may incur charges.</p>`:
        hint('Explore provider options here. To save keys, enable a private model directory on your standalone HTTPS server.')}
      ${guide('models','Model and compute guide')}`,canSave?'Save model':'',async data=>{
        const result=Object.fromEntries(data)
        $('[name=key]').value=''
        await api('models',result)
        await refresh({soft:true})
        notify('Model saved')
      })
    const update=()=>{
      const id=$('[name=provider]').value, p=settings.catalog[id]
      $('#console').innerHTML=external(p.console,'Developer console')+`<span class="small muted">${p.vision?'Text and vision models':'Text models'}</span>`
      $('#resource').hidden=!p.resource
      $('#resource span').textContent=p.resource
      $('[name=resource]').required=canSave && Boolean(p.resource)
      $('[name=resource]').readOnly=!canSave
      $('[name=resource]').placeholder=id==='bedrock'?'us-east-1':''
      $('[name=model]').placeholder=p.hint
      for(const el of $$('input',modal))el.value=''
    }
    $('[name=provider]').onchange=update
    update()
  }

  function compute(){
    const {state}=get()
    show('Set up a compute worker',`<label>Host<select id="host">${selectOptions(targets.map(([name],i)=>[i,name]))}</select></label>
      <div id="host-guide"></div>
      <p>Pair the machine with a standalone Lab. It connects outbound, verifies the assigned original, runs the job and returns the results.</p>
      ${state.preview?hint('External pairing requires your own HTTPS deployment.'):button('pair','Pair this worker','primary')}
      ${guide('models','Worker commands and model setup')}`)
    const update=()=>{
      const [name,url]=targets[$('#host').value]
      $('#host-guide').innerHTML=name==='Apple Mac'?
        `<p>Run the OphanimAV companion on a Mac you control. Apple Private Cloud Compute is not available as a general worker endpoint in this Lab.</p>
        ${codeBlock('python lab/device.py work')}`:
        `${external(url,'Open '+name+' console')}<p>Create a private Linux VM with encrypted storage and Docker. Build the worker from the repository on the VM. Cloud hosting costs apply.</p>
        ${codeBlock('docker build -f lab/Dockerfile --target worker -t ophanim-worker .')}`
    }
    $('#host').onchange=update
    update()
  }

  async function storage(){
    const {state}=get()
    const data=await api('storage')
    const available=!state.preview && data.available.length
    show('Cloud storage folders',`<p>Use a dedicated rclone account on the server. The server owner sets the allowed root for each account.</p>
      ${data.configured.map(f=>`<div class="between"><b>${esc(f.name)}</b>${f.managed?setting(f.name,'remove-folder'):'<span class="pill">Server managed</span>'}</div>`).join('')}
      ${available?`<label>Account<select name="remote">${selectOptions(data.available.map(name=>[name,name]))}</select></label>
        <label>Display name<input required maxlength="100" name="name" placeholder="OneDrive intake"></label>
        <label>Subfolder (optional)<input name="folder" placeholder="Cases/Incoming" maxlength="1024"></label>`:
        hint('To enable folder selection, configure approved storage roots on your standalone server.')}
      ${guide('storage','Storage setup instructions')}`,available?'Add folder':'',async data=>{
        await api('storage',Object.fromEntries(data))
        await refresh({soft:true})
        notify('Folder added')
      })
  }

  function icloud(){
    show('iCloud Photos',`<p>Choose a connected iCloud album with a compatible rclone installation or select media in the Apple device’s browser picker. For evidence, export unmodified originals from Photos and keep both components of a Live Photo.</p>
      ${option('add','Images','Browse on this device')}
      ${option('cloud','FolderOpen','Browse exported files in cloud storage')}
      ${guide('storage','iCloud connection guide')}
      ${external('https://www.icloud.com/photos/','Open iCloud Photos')}`)
  }

  function photos(){
    const {state,current}=get()
    const enabled=state.photos && current
    show('Google Photos',`<p>Choose photos and videos in Google Photos, then return here to confirm which files to copy into your case.</p>
      ${hint('Google removes location metadata from these photo downloads and transcodes video. Preserve the camera originals separately.')}
      ${!state.photos?guide('photos','Set up Google Photos Picker'):!current?option('create','FolderPlus','Create a case first'):''}
      ${option('cloud','Cloud','Browse a Takeout export','Select a ZIP in a connected folder')}`,
      enabled?'Start selection':'',async()=>{
        const picker=await api('photos',{})
        show('Select in Google Photos',`<p>Open the picker, finish selecting files, then return to this tab.</p>
          ${external(picker.url,'Open Google Photos Picker')}
          <div id="picks" class="remote-files">Waiting for selection…</div>
          <p class="small">Copy selected files to ${esc(current.title)}. Photos omit location metadata. Videos are transcoded.</p>`,
          'Import selected',async data=>batch(data.getAll('file'),null,picker.id))
        const picks=$('#picks'), confirm=$('#confirm')
        confirm.disabled=true
        let timer
        modal.addEventListener('close',()=>{
          clearTimeout(timer)
          api('photos',{session:picker.id},'DELETE').catch(()=>{})
        },{once:true})
        async function checkSelection(){
          if(!picks.isConnected)return
          try{
            const result=await api('photos/selection',{session:picker.id})
            if(!picks.isConnected)return
            if(!result.ready){timer=setTimeout(checkSelection,Math.max(2,result.interval)*1000);return}
            picks.innerHTML=result.files.map(f=>`<label class="pick"><input name="file" value="${esc(f.id)}" type="checkbox" checked>
              <span class="grow">${esc(f.name)}</span><small>${esc(f.kind)}</small></label>`).join('')||'No supported items selected.'
            picks.onchange=()=>{confirm.disabled=!$('input:checked',picks)}
            picks.onchange()
          }catch(err){picks.textContent=err.message}
        }
        timer=setTimeout(checkSelection,Math.max(2,picker.interval)*1000)
        return false
      })
  }

  function review(){
    const {state,item}=get(), at=position()
    const {models,catalog}=state.models
    const base='evidence/'+item.id
    const speech=item.events.some(e=>e.stage==='speech')
    show('AI review',`<p>${esc(item.name)} · ${item.kind==='image'?'Image':clock(at,true)}</p>
      ${models.length?`<label>Send to<select name="connection">${selectOptions(models.map(m=>[m.id,modelName(catalog,m)]))}</select></label>`:
        `${hint('Preview the exact input without sending it. Add a model on your standalone server to request a review.')}${button('addModel','Explore providers')}`}
      <label>Question<textarea name="question" required maxlength="800" rows="3">What observations and gaps should a human reviewer check against the original?</textarea></label>
      <div>${check('findings','Include up to 20 automated detections')}
      ${speech?check('transcript','Include up to 20 transcript excerpts'):''}
      ${item.kind==='audio'?'':check('image',item.kind==='image'?'Include a reduced JPEG of this image':'Include one JPEG at the playhead')}</div>
      <p class="small">Includes selected technical measurements. Audio, original files, case names and review notes stay in the Lab.</p>`,
      'Preview request',async data=>{
        const draft=await api(base+'/review-preview',{connection:data.get('connection'),time:at,
          question:data.get('question'),image:data.has('image'),findings:data.has('findings'),transcript:data.has('transcript')})
        show('Review before sending',`<h3>${draft.token?esc(modelName(catalog,draft.connection)):'Local preview only'}</h3>
          ${draft.jpeg?`<img class="review-image" alt="JPEG to be shared" src="data:image/jpeg;base64,${draft.jpeg}">`:''}
          <pre class="payload">${esc(draft.prompt)}</pre>
          ${draft.token?`${hint('This sends the displayed material to an external service. Its retention policy and usage fees apply. Model responses can be wrong.')}
          ${draft.connection.provider==='openrouter'?hint('OpenRouter may send this request to a downstream provider.'):''}
          ${check('consent','I authorize sharing this material with the selected provider.')}`:
          '<p>No provider is connected. This preview stays in the Lab.</p>'}`,draft.token?'Send for review':'',async form=>{
            try{
              await api(base+'/reviews',{token:draft.token,consent:form.has('consent')})
              await refresh({soft:true})
              activate('reviews')
              notify('Review saved to this file')
            }catch(err){
              await refresh({soft:true})
              show('Request incomplete',`<p>${esc(err.message)}</p><p>Check the review history before trying again. Nothing will be retried automatically.</p>`)
              return false
            }
          })
        if(draft.token)$('[name=consent]').required=true
        return false
      })
    if(models.length && $('[name=image]')){
      const selector=$('[name=connection]')
      selector.onchange=()=>{
        const enabled=catalog[models[selector.selectedIndex].provider].vision
        $('[name=image]').disabled=!enabled
        if(!enabled)$('[name=image]').checked=false
      }
      selector.onchange()
    }
  }

  function detail(id){
    const {item,state}=get()
    const r=item.reviews.find(r=>r.id===id)
    if(!r)return
    show('AI review record',`<h3>${esc(modelName(state.models.catalog,r))}</h3>
      <p>${stamp(r.created)} · ${r.jpeg_sha256?'Text and one JPEG':'Text only'}</p>
      ${hint('Automated review lead. Verify against the original before relying on it.')}
      <div class="review-response">${esc(r.answer||r.error||'Awaiting response…')}</div>
      <details><summary>Material sent</summary><pre class="payload">${esc(r.prompt)}</pre>
      ${r.jpeg_sha256?'JPEG SHA-256'+codeBlock(r.jpeg_sha256):''}</details>`)
  }

  async function handle(d){
    if(d.reviewId)detail(d.reviewId)
    else if(d.removeModel || d.removeFolder){
      const model=Boolean(d.removeModel)
      show(model?'Remove model':'Remove storage folder',`<p>${model?
        'Delete this saved API key from the Lab? Revoke the key separately with the provider.':
        'Stop browsing this folder from the Lab? Provider access must be revoked separately.'} Existing case records will remain.</p>`,
        'Remove',async()=>{
          await api(model?'models/'+d.removeModel:'storage',model?null:{name:d.removeFolder},'DELETE')
          await refresh({soft:true})
          notify('Connection removed')
        })
    }else return false
    return true
  }
  return {page,handle,actions:{storage,addModel,compute,photos,icloud,review}}
}
