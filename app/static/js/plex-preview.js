(() => {
'use strict';
const $=id=>document.getElementById(id), status=$('status'), grid=$('grid'), video=$('video');
let history=[],page=null,generation=0,selected=null,transcode=null,playGeneration=0;
async function api(path,options={}){
    const token=localStorage.getItem('nomad_auth_token');
    const r=await fetch('/api/plex'+path,{credentials:'same-origin',...options,headers:{...(token?{Authorization:'Bearer '+token}:{}),...(options.headers||{})}});
    if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||'HTTP '+r.status);}
    return r.json();
}
function stopPlayback(){++playGeneration;video.pause();video.removeAttribute('src');video.load();if(transcode){const id=transcode;transcode=null;api('/hls/'+id+'/stop',{method:'POST',keepalive:true}).catch(()=>{});}}
function close(){stopPlayback();$('player').hidden=true;selected=null;}
$('close').onclick=close;
function fail(e){status.textContent=e.message||String(e);}
async function load(reset){
    const current=++generation;
    if(reset){grid.replaceChildren();page.start=0;}
    status.textContent='Loading '+page.title+'…';$('more').hidden=true;
    const p=page;
    try{
        const d=await api(p.path+'?start='+p.start+'&size=48');
        if(current!==generation)return;
        for(const x of d.items){
            const b=document.createElement('button');b.className='tile';
            if(x.thumb){const img=document.createElement('img');img.loading='lazy';img.alt='';const parts=x.thumb.split('/');img.src='/api/plex/art/'+parts[3]+(parts[5]?'?v='+parts[5]:'');b.append(img);}
            const t=document.createElement('span');t.textContent=x.title;const sub=document.createElement('small');sub.textContent=[x.type,x.year].filter(Boolean).join(' · ');t.append(sub);b.append(t);
            b.onclick=()=>{if(['show','season'].includes(x.type)){history.push({...p,start:0});open('/items/'+x.id+'/children',x.title);}else detail(x.id);};
            grid.append(b);
        }
        p.start=d.next;status.textContent=p.title+' · '+grid.children.length+' of '+d.total;
        $('more').hidden=!(d.items.length&&d.next<d.total);
    }catch(e){if(current===generation)fail(e);}
}
function open(path,title){close();page={path,title,start:0};$('back').hidden=!history.length;load(true);}
$('more').onclick=()=>load(false);
$('back').onclick=()=>{const p=history.pop();if(p)open(p.path,p.title);};
async function detail(id){
    close();const current=++generation;
    try{const d=await api('/items/'+id);if(current!==generation)return;selected=d;
        $('title').textContent=d.title;$('description').textContent=d.summary||'';$('versions').replaceChildren();
        for(const v of d.versions){const o=document.createElement('option');o.value=v.index;o.textContent=[v.resolution,v.container,v.video,v.audio].filter(Boolean).join(' · ');$('versions').append(o);}
        $('play').disabled=$('original').disabled=!d.versions.length;$('playstatus').textContent=d.versions.length?'Compatible playback uses the Plex server to convert to H.264/AAC. Original playback avoids conversion.':'No supported single-part media found.';
        $('player').hidden=false;$('player').scrollIntoView({behavior:'smooth',block:'start'});
    }catch(e){fail(e);}
}
$('original').onclick=()=>{if(!selected)return;stopPlayback();video.src='/api/plex/stream/'+selected.id+'/'+$('versions').value;
    const resume=Number(selected.resume||0)/1000;
    if(resume>0)video.addEventListener('loadedmetadata',()=>{if(Number.isFinite(video.duration)&&resume<video.duration)video.currentTime=resume;},{once:true});
    video.play().catch(()=>{$('playstatus').textContent='Press play in the video controls. If it fails, the original codec may not be browser compatible.';});};
$('play').onclick=async()=>{
    if(!selected)return;
    stopPlayback();
    const g=playGeneration, item=selected;
    $('playstatus').textContent='Starting Plex transcoder…';
    try{
        const d=await api('/items/'+item.id+'/transcode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({version:Number($('versions').value),quality:4000})});
        if(g!==playGeneration){api('/hls/'+d.id+'/stop',{method:'POST',keepalive:true}).catch(()=>{});return;}
        transcode=d.id;video.src=d.url;
        video.play().catch(()=>{$('playstatus').textContent='Press play in the video controls.';});
    }catch(e){if(g===playGeneration)$('playstatus').textContent=e.message;}
};
let lastEvent='idle';
for(const event of ['loadstart','loadedmetadata','loadeddata','canplay','playing','waiting','stalled','seeking','seeked','pause','error','ended']){
    video.addEventListener(event,()=>{lastEvent=event;});
}
setInterval(()=>{
    if($('player').hidden)return;
    let buffered=[];
    for(let i=0;i<video.buffered.length;i++)buffered.push(video.buffered.start(i).toFixed(2)+'–'+video.buffered.end(i).toFixed(2));
    $('diagnostics').textContent='Event: '+lastEvent+' | Ready: '+video.readyState+' | Network: '+video.networkState+'\nTime: '+video.currentTime.toFixed(2)+' / '+video.duration+' | Paused: '+video.paused+'\nBuffered: '+(buffered.join(', ')||'none')+'\nVideo: '+video.videoWidth+'×'+video.videoHeight+' | Error: '+(video.error?.message||video.error?.code||'none');
},500);
video.addEventListener('playing',()=>{$('playstatus').textContent=transcode?'Plex compatible stream playing':'Original stream playing';});
video.addEventListener('error',()=>{$('playstatus').textContent='Playback failed. Media error '+(video.error?.code||'unknown')+'; inspect the Nomad/Plex logs.';});
window.addEventListener('pagehide',close);
api('/libraries').then(d=>{status.textContent=d.libraries.length?'Choose a library.':'No movie or TV libraries available.';for(const l of d.libraries){const b=document.createElement('button');b.textContent=l.title;b.onclick=()=>{history=[];open('/libraries/'+l.id,l.title);};$('libs').append(b);}}).catch(fail);
})();
