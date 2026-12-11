(() => {
'use strict';
const $=id=>document.getElementById(id), status=$('status'), grid=$('grid'), video=$('video');
let history=[],page=null,generation=0,selected=null,transcode=null,playGeneration=0,hls=null,hlsLoading=null,engine='none',hlsInfo='';
const client=Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
let playItem=null,resumeAt=0,autoFallback=false,played=false,fallbackTimer=null,progressTail=Promise.resolve();
const quality=$('quality');
quality.value=localStorage.getItem('nomad_plex_quality')||'auto';
if(!quality.value)quality.value='auto';
quality.onchange=()=>{localStorage.setItem('nomad_plex_quality',quality.value);};
async function api(path,options={}){
    const token=localStorage.getItem('nomad_auth_token');
    const r=await fetch('/api/plex'+path,{credentials:'same-origin',...options,headers:{...(token?{Authorization:'Bearer '+token}:{}),...(options.headers||{})}});
    if(!r.ok){const d=await r.json().catch(()=>({}));throw new Error(d.detail||'HTTP '+r.status);}
    return r.json();
}
function report(state){
    if(!playItem||!played||!Number.isFinite(video.currentTime))return;
    const id=playItem.id, time=Math.round(video.currentTime*1000);
    const send=()=>api('/items/'+id+'/progress',{method:'POST',keepalive:true,headers:{'Content-Type':'application/json'},body:JSON.stringify({time,state,client})})
        .then(()=>{$('syncstatus').textContent='Watch position synced to Plex';})
        .catch(e=>{$('syncstatus').textContent='Watch sync: '+e.message;});
    progressTail=progressTail.then(send,send);
}
function stopPlayback(){
    report('stopped');
    playItem=null;played=false;autoFallback=false;
    clearTimeout(fallbackTimer);
    ++playGeneration;
    if(hls){const old=hls;hls=null;old.destroy();}
    video.pause();video.removeAttribute('src');
    for(const source of video.querySelectorAll('source'))source.remove();
    video.load();engine='none';hlsInfo='';
    if(transcode){const id=transcode;transcode=null;api('/hls/'+id+'/stop',{method:'POST',keepalive:true}).catch(()=>{});}
}
function loadHls(){
    if(window.Hls)return Promise.resolve(window.Hls);
    if(!hlsLoading)hlsLoading=new Promise((resolve,reject)=>{
        const load=(url,fallback)=>{
            const script=document.createElement('script');
            script.src=url;
            script.onload=()=>window.Hls?resolve(window.Hls):reject(new Error('HLS.js did not initialise'));
            script.onerror=()=>{script.remove();if(fallback)load('https://cdn.jsdelivr.net/npm/hls.js@1.6.16/dist/hls.min.js',false);else reject(new Error('HLS.js unavailable'));};
            document.head.append(script);
        };
        load('/vendor/hls/hls.min.js',true);
    }).catch(e=>{hlsLoading=null;throw e;});
    return hlsLoading;
}
function attemptPlay(g){
    video.play().catch(e=>{if(g===playGeneration&&e.name==='NotAllowedError')$('playstatus').textContent='Tap play in the video controls.';});
}
async function attachCompatible(url,g){
    if($('engine').value==='native'){
        engine='Native HLS';
        video.disableRemotePlayback=false;
        video.src=url;
        applyResume(g);
        attemptPlay(g);
        return;
    }
    const Hls=await loadHls();
    if(g!==playGeneration)return;
    if(!Hls.isSupported())throw new Error('HLS.js unsupported on this browser. Select Native HLS.');
    engine='HLS.js '+Hls.version;
    video.disableRemotePlayback=true;
    const player=new Hls({startPosition:resumeAt,preferManagedMediaSource:true,maxBufferLength:20,maxMaxBufferLength:45,maxBufferSize:24*1024*1024,backBufferLength:20,
        xhrSetup:xhr=>{const token=localStorage.getItem('nomad_auth_token');if(token)xhr.setRequestHeader('Authorization','Bearer '+token);}
    });
    hls=player;
    const active=()=>g===playGeneration&&hls===player;
    player.on(Hls.Events.MEDIA_ATTACHED,()=>{if(active()){hlsInfo='MediaSource attached';player.loadSource(url);}});
    player.on(Hls.Events.MANIFEST_PARSED,(_e,d)=>{if(active()){hlsInfo='Manifest parsed: '+d.levels.length+' level(s)';attemptPlay(g);}});
    player.on(Hls.Events.LEVEL_LOADED,(_e,d)=>{if(active())hlsInfo='Media playlist: '+d.details.fragments.length+' segments; live='+d.details.live;});
    player.on(Hls.Events.FRAG_BUFFERED,(_e,d)=>{if(active())hlsInfo='Buffered segment '+d.frag.sn;});
    player.on(Hls.Events.ERROR,(_e,d)=>{
        if(!active())return;
        hlsInfo=[d.type,d.details,'fatal='+d.fatal,d.response?.code?'HTTP '+d.response.code:'',d.error?.message||d.reason||''].filter(Boolean).join(' | ');
        if(d.fatal){$('playstatus').textContent='HLS.js error: '+hlsInfo;player.stopLoad();if(transcode){const id=transcode;transcode=null;api('/hls/'+id+'/stop',{method:'POST'}).catch(()=>{});}}
    });
    player.attachMedia(video);
}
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
        $('play').disabled=$('original').disabled=$('compatible').disabled=$('restart').disabled=!d.versions.length;$('playstatus').textContent=d.versions.length?(d.resume>0?'Resume at '+Math.floor(d.resume/60000)+' min, or start over.':'Choose quality and play.'):'No supported single-part media found.';
        $('player').hidden=false;$('player').scrollIntoView({behavior:'smooth',block:'start'});
    }catch(e){fail(e);}
}
function applyResume(g){
    if(resumeAt>0)video.addEventListener('loadedmetadata',()=>{if(g===playGeneration&&Number.isFinite(video.duration)&&resumeAt<video.duration)video.currentTime=resumeAt;},{once:true});
}
function compatibleOriginal(v){
    return v&&v.container==='mp4'&&v.video==='h264'&&v.audio==='aac'&&Number(v.width||0)<=1920&&Number(v.height||0)<=1080
        &&Number(v.bitrate||0)>0&&Number(v.bitrate)<=12000
        &&!!video.canPlayType('video/mp4; codecs="avc1.640029, mp4a.40.2"');
}
async function start(mode='auto',from=null){
    if(!selected)return;
    const item=selected, version=Number($('versions').value), v=item.versions.find(x=>x.index===version);
    const target=from===null?Math.max(0,Number(item.resume||0)/1000):Math.max(0,from);
    stopPlayback();
    resumeAt=target;playItem=item;
    const g=playGeneration;
    const direct=mode==='original'||(mode==='auto'&&quality.value==='auto'&&compatibleOriginal(v));
    if(direct){
        engine='Original';autoFallback=mode==='auto';
        video.disableRemotePlayback=false;video.src='/api/plex/stream/'+item.id+'/'+version;
        applyResume(g);attemptPlay(g);
        if(autoFallback)fallbackTimer=setTimeout(()=>{if(g===playGeneration&&!played&&video.readyState<2)start('compatible',target);},15000);
        return;
    }
    $('playstatus').textContent='Starting Plex transcoder…';
    try{
        const d=await api('/items/'+item.id+'/transcode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({version,quality:Number(quality.value)||4000})});
        if(g!==playGeneration){api('/hls/'+d.id+'/stop',{method:'POST',keepalive:true}).catch(()=>{});return;}
        transcode=d.id;
        await attachCompatible(d.url,g);
    }catch(e){if(g===playGeneration)$('playstatus').textContent=e.message;}
}
$('play').onclick=()=>start();
$('original').onclick=()=>start('original');
$('compatible').onclick=()=>start('compatible');
$('restart').onclick=()=>start('auto',0);
let lastEvent='idle';
for(const event of ['loadstart','loadedmetadata','loadeddata','canplay','playing','waiting','stalled','seeking','seeked','pause','error','ended']){
    video.addEventListener(event,()=>{lastEvent=event;});
}
setInterval(()=>{
    if($('player').hidden)return;
    let buffered=[];
    for(let i=0;i<video.buffered.length;i++)buffered.push(video.buffered.start(i).toFixed(2)+'–'+video.buffered.end(i).toFixed(2));
    $('diagnostics').textContent='Engine: '+engine+' | '+hlsInfo+'\nEvent: '+lastEvent+' | Ready: '+video.readyState+' | Network: '+video.networkState+'\nTime: '+video.currentTime.toFixed(2)+' / '+video.duration+' | Paused: '+video.paused+'\nBuffered: '+(buffered.join(', ')||'none')+'\nVideo: '+video.videoWidth+'×'+video.videoHeight+' | Error: '+(video.error?.message||video.error?.code||'none');
},500);
video.addEventListener('playing',()=>{
    clearTimeout(fallbackTimer);
    if(!playItem)return;
    played=true;
    $('playstatus').textContent=transcode?'Plex compatible stream playing':'Original stream playing';
    report('playing');
});
video.addEventListener('pause',()=>report('paused'));
video.addEventListener('ended',()=>{report('stopped');played=false;});
setInterval(()=>{
    if(transcode)api('/hls/'+transcode+'/heartbeat',{method:'POST'}).catch(()=>{});
    if(played)report(video.paused?'paused':'playing');
},15000);
video.addEventListener('error',()=>{
    if(autoFallback&&selected&&!played){start('compatible',resumeAt);return;}
    if(engine!=='none')$('playstatus').textContent='Playback failed. Media error '+(video.error?.code||'unknown')+(hlsInfo?' | '+hlsInfo:'');
});
window.addEventListener('pagehide',close);
async function boot(){
    try{
        const c=await api('/connection');
        $('server-url').value=c.url||'';
        $('connection').open=!c.configured||new URLSearchParams(location.search).has('settings');
        if(!c.configured){status.textContent='Connect a Plex server first.';return;}
        const d=await api('/libraries');
        $('libs').replaceChildren();
        status.textContent=d.libraries.length?'Choose a library.':'No movie or TV libraries available.';
        for(const l of d.libraries){const b=document.createElement('button');b.textContent=l.title;b.onclick=()=>{history=[];open('/libraries/'+l.id,l.title);};$('libs').append(b);}
        const cw=document.createElement('button');cw.textContent='Continue watching';cw.onclick=async()=>{
            close();history=[];const g=++generation;grid.replaceChildren();$('more').hidden=true;$('back').hidden=true;
            try{const d=await api('/continue');if(g!==generation)return;status.textContent='Continue watching · '+d.items.length;
                for(const x of d.items){const b=document.createElement('button');b.textContent=[x.series,x.title].filter(Boolean).join(' · ');b.onclick=()=>detail(x.id);grid.append(b);}
            }catch(e){fail(e);}
        };$('libs').prepend(cw);
        const q=new URLSearchParams(location.search), id=q.get('item'), lib=q.get('library');
        if(id&&/^\d+$/.test(id)){
            if(['show','season'].includes(q.get('type')))open('/items/'+id+'/children',q.get('title')||'TV show');
            else detail(id);
        }else if(lib&&/^\d+$/.test(lib))open('/libraries/'+lib,d.libraries.find(x=>x.id===lib)?.title||'Plex');
    }catch(e){fail(e);}
}
$('connection-form').onsubmit=async event=>{
    event.preventDefault();close();
    $('connection-status').textContent='Testing connection…';
    try{await api('/connection',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:$('server-url').value,token:$('server-token').value})});
        $('server-token').value='';$('connection-status').textContent='Connected';await boot();
    }catch(e){$('connection-status').textContent=e.message;}
};
boot();
})();
