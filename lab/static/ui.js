export const $ = (selector, parent=document) => parent.querySelector(selector)
export const $$ = (selector, parent=document) => [...parent.querySelectorAll(selector)]
export const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
}[ch]))
export const icon = (name, size=18, solid=false) =>
  `<svg aria-hidden="true" class="ico${solid?' solid':''}" style="--sz:${size}px"><use href="/static/icons.svg#${name}"/></svg>`
export const tool = (action, name, title, size=18, solid=false) =>
  `<button class="icon" type="button" data-act="${action}" aria-label="${esc(title)}" title="${esc(title)}">${icon(name,size,solid)}</button>`
export const kindIcon = {video:'Video',image:'Image',audio:'AudioLines'}
export const stageNames = {inspect:'Media inspection',speech:'Speech transcription',objects:'Object detection',context:'Scenes & motion'}
export const tail = url => url.split('/').pop()
export const fmtSize = bytes => bytes>=2**30 ? (bytes/2**30).toFixed(2)+' GB' : bytes>=2**20 ?
  (bytes/2**20).toFixed(1)+' MB' : bytes>=1024 ? (bytes/1024).toFixed(1)+' KB' : bytes+' B'
const two = n => String(n).padStart(2,'0')
export function clock(seconds, fraction=false) {
  const n = Math.max(0, Math.floor((Number(seconds)||0)*100))
  const h = Math.floor(n/360000)
  return (h ? two(h)+':' : '')+two(Math.floor(n/6000)%60)+':'+two(Math.floor(n/100)%60)+(fraction?'.'+two(n%100):'')
}
export const date = iso => new Date(iso).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric',timeZone:'UTC'})
export const stamp = iso => date(iso)+' · '+new Date(iso).toISOString().slice(11,19)+' UTC'
export function bars(waveform, length=18) {
  if (!waveform?.length) return icon('AudioLines',24)
  const h=waveform.map(Number)
  return `<svg class="soundbars" viewBox="0 0 ${length*4} 40" preserveAspectRatio="none" aria-hidden="true">${Array.from({length},(_,i)=>{
    const v = Math.max(1,Math.max(...h.slice(Math.floor(i*h.length/length),Math.ceil((i+1)*h.length/length)))*20)
    return `<rect x="${i*4}" y="${20-v}" width="2.2" height="${2*v}" rx="1" fill="currentColor"/>`
  }).join('')}</svg>`
}
export async function api(path, payload, method) {
  const options={method:method||(payload?'POST':'GET'),headers:{'X-Ophanim':'1'}}
  if (payload instanceof FormData) options.body=payload
  else if (payload) {
    options.headers['Content-Type']='application/json'
    options.body=JSON.stringify(payload)
  }
  const response=await fetch('/api/'+path,options)
  const data=await response.json().catch(()=>({error:'The lab did not return a valid response.'}))
  if (response.status===401 && path!=='login') window.dispatchEvent(new Event('signedout'))
  if (!response.ok || data.error) throw Error(data.error||'Request failed')
  return data
}
let timer
export function notify(message, bad=false) {
  const toast=$('#notice')
  clearTimeout(timer)
  toast.innerHTML=icon(bad?'CircleAlert':'CircleCheck',18)+'<span>'+esc(message)+'</span>'
  toast.className=bad?'visible problem':'visible'
  timer=setTimeout(()=>toast.className='',bad?6000:3200)
}
export async function copy(text) {
  await navigator.clipboard.writeText(text)
  notify('Copied to clipboard')
}
