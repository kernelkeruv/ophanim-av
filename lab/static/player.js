import {$,icon,tool,kindIcon,bars,clock,esc,notify} from './ui.js'

let media, selected, duration, playing, observer
export function position(){return media?.currentTime || 0}
export function pause(){media?.pause()}
export function release() {
  observer?.disconnect()
  const old=media
  media=null
  if (old) {old.pause(); old.removeAttribute('src'); old.load()}
}
function wave() {
  const canvas=$('.lane canvas')
  if (!canvas || !media) return
  const w=canvas.clientWidth, h=canvas.clientHeight, scale=window.devicePixelRatio||1
  if(!w) return
  canvas.width=w*scale
  canvas.height=h*scale
  const ctx=canvas.getContext('2d')
  ctx.scale(scale,scale)
  const points=selected.metadata.waveform || []
  const extent=duration>300 && selected.metadata.Inspection ? Math.min(1,300/duration):1
  const cut=position()/(duration||1)
  $('.cursor').style.left=Math.min(100,cut*100)+'%'
  ctx.fillStyle='#dce5f9'
  ctx.fillRect(0,h/2-1,w,2)
  ctx.fillStyle='#315dde'
  ctx.fillRect(0,h/2-1,w*cut,2)
  points.forEach((amplitude,i)=>{
    const step=w*extent/points.length
    const b=Math.min(h-3,Math.max(2,amplitude*h*1.15))
    ctx.fillStyle=i*step<=w*cut?'#2852d8':'#7698ed'
    ctx.fillRect(i*step,h/2-b/2,Math.max(1,step*.64),b)
  })
}
function sync(){
  if(!media) return
  const time=$('#time')
  if (!time) return
  time.innerHTML=clock(position(),true)+' <span class="muted"> / '+clock(duration)+'</span>'
  $('.timeline').setAttribute('aria-valuenow',Math.floor(position()))
  if(playing===media.paused){
    playing=!media.paused
    const play=$('[data-act="play"]')
    play.innerHTML=icon(playing?'Pause':'Play',19,true)
    play.title=playing?'Pause':'Play'
    play.setAttribute('aria-label',play.title)
    const overlay=$('.play-overlay')
    if(overlay) overlay.hidden=playing
  }
  wave()
}
export function seek(t) {
  if(!media) return
  media.currentTime=Math.max(0,Math.min(duration || Infinity,Number(t)))
  sync()
}
export function markers(item) {
  const old=$('.markers')
  if(!old || !duration)return
  old.innerHTML=item.notes.map(n=>`<button class="tick" style="left:${Math.min(100,n.time/duration*100)}%" title="${esc(clock(n.time)+' · '+n.text)}" aria-label="Jump to note at ${clock(n.time)}" data-seek="${n.time}"></button>`).join('')
}
function prepare(){
  if (!media) return
  if(Number.isFinite(media.duration)) duration=media.duration
  const timeline=$('.timeline')
  timeline.setAttribute('aria-valuemax',duration)
  const step=duration>60? Math.ceil(duration/300)*60 : Math.max(1,Math.ceil(duration/6))
  const times=[]
  for(let t=0;t<duration && times.length<10;t+=step) {
    if(duration-t>step*.6 || !t) times.push(t)
  }
  $('.ruler').innerHTML=[...times,duration].map((t,i,a)=>
    `<span style="position:absolute;left:${100*t/(duration||1)}%;transform:translateX(${!i?0:i===a.length-1?-100:-50}%)">${clock(t)}</span>`).join('')
  markers(selected)
  sync()
}
function transport(){
  playing=false
  const speeds=[.25,.5,.75,1,1.25,1.5,2]
  return `<div class="transport">
      ${tool('prevFrame','StepBack','Previous frame',16,true)}
      ${tool('play','Play','Play',19,true)}
      ${tool('nextFrame','StepForward','Next frame',16,true)}
      <span class="time mono" id="time"></span><div class="grow"></div>
      ${tool('mute','Volume2','Mute audio')}
      <label class="speed"><span id="rate">1×</span>
      <select id="speed" aria-label="Playback speed">${speeds.map(n=>`<option value="${n}" ${n===1?'selected':''}>${n}×</option>`).join('')}</select></label>
      ${tool('full','Maximize','Full screen')}
    </div>
    <div class="timeline" tabindex="0" role="slider" aria-label="Seek" aria-valuemin="0">
      <div class="lane ${selected.metadata.waveform?.length?'':'empty'}">
        <canvas></canvas><div class="markers"></div>
      </div>
      <span class="cursor"></span><div class="ruler mono"></div>
    </div>`
}
export function showPlayer(item) {
  release()
  selected=item
  duration=Number(item.metadata.duration)||0
  const address='/api/evidence/'+item.id+'/'
  const available=Object.keys(item.metadata).length>0
  const image=item.kind==='image'
  let display
  if(!available)display=`<div class="fail">${esc(item.error||'Preparing a browser preview…')}</div>`
  else if(image)display=`<img src="${address}media" alt="${esc(item.name)}" data-act="zoom">`
  else if(item.kind==='audio') display=`<div class="audio-cover">${bars(item.metadata.waveform,140)}</div><audio preload="metadata" src="${address}media"></audio>`
  else display=`<video preload="metadata" playsinline poster="${address}preview" src="${address}media" data-act="playToggle"></video>
    <button class="play-overlay" title="Play video" aria-label="Play video" data-act="playToggle">${icon('Play',25,true)}</button>`
  $('.player').innerHTML=`
    <div class="panel-head between">
      <div class="row grow">${icon(kindIcon[item.kind])}<span class="player-title clip" title="${esc(item.name)}">${esc(item.name)}</span></div>
      <div class="actions"><button class="btn run" data-act="analyze">${icon('ScanLine',16)}Run analysis</button>
        ${tool('fileOptions','Ellipsis','File actions',20)}</div>
    </div>
    <div class="stage">${display}</div>
    ${!available?'':image?`<div class="transport"><span class="small muted">Image preview</span><div class="grow"></div>${tool('zoom','ZoomIn','Zoom image')}${tool('full','Maximize','Full screen')}</div>`:transport()}`
  if(!available || image) return
  media=$('.stage video, .stage audio')
  media.addEventListener('loadedmetadata',prepare)
  for(const ev of ['timeupdate','play','pause','seeked'])media.addEventListener(ev,sync)
  media.addEventListener('error',()=>{if(media?.error)notify('This browser cannot play the preview. Download the original for local review.',true)})
  $('#speed').onchange=event=>{
    media.playbackRate=Number(event.target.value)
    $('#rate').textContent=event.target.value+'×'
  }
  const slider=$('.timeline')
  function scrub(ev){
    const rect=slider.getBoundingClientRect()
    seek(duration*(ev.clientX-rect.left)/rect.width)
  }
  slider.onpointerdown=e=>{
    if(e.target.closest('[data-seek]'))return
    slider.setPointerCapture(e.pointerId)
    scrub(e)
  }
  slider.onpointermove=e=>{if(slider.hasPointerCapture(e.pointerId))scrub(e)}
  observer=new ResizeObserver(wave)
  observer.observe(slider)
  prepare()
}
export async function control(act){
  if(act==='full'){
    if(document.fullscreenElement)await document.exitFullscreen()
    else if($('.player').requestFullscreen)await $('.player').requestFullscreen()
    else if(media?.webkitEnterFullscreen)media.webkitEnterFullscreen()
    return
  }
  if(act==='zoom'){
    const large=$('.stage').classList.toggle('zoom')
    $('[data-act="zoom"].icon').innerHTML=icon(large?'ZoomOut':'ZoomIn')
  }
  if(!media) return
  if(act==='play' || act==='playToggle')media.paused?await media.play():pause()
  if(act==='mute'){
    media.muted=!media.muted
    const mute=$('[data-act="mute"]')
    mute.innerHTML=icon(media.muted?'VolumeX':'Volume2')
    mute.title=media.muted?'Unmute audio':'Mute audio'
    mute.setAttribute('aria-label',mute.title)
  }
  if(['prevFrame','nextFrame'].includes(act)){
    pause()
    const fps=parseFloat(selected.metadata['Frame rate'])||25
    seek(position()+(act==='nextFrame'?1:-1)*(selected.kind==='video'?1/fps:1))
  }
}
