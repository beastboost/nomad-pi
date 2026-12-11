/* Provider-labelled Plex shelves; never masquerade as local file paths. */
(()=>{
    async function call(path){return api('/plex'+path);}
    function tile(x){
        const a=document.createElement('a');a.className='grid-item';a.style.textDecoration='none';a.style.color='inherit';
        a.href='/plex.html?'+new URLSearchParams({item:x.id,type:x.type,title:x.title});
        const art=document.createElement('div');art.className='art';
        if(x.thumb){const parts=x.thumb.split('/');const img=document.createElement('img');img.loading='lazy';img.alt='';img.src='/api/plex/art/'+parts[3]+(parts[5]?'?v='+parts[5]:'');art.append(img);}
        const title=document.createElement('div');title.className='tile-title';title.textContent=x.series?x.series+' · '+x.title:x.title;
        const sub=document.createElement('div');sub.className='tile-meta';sub.textContent='Plex'+(x.year?' · '+x.year:'')+(x.resume>0?' · '+Math.floor(x.resume/60000)+'m':'');
        a.append(art,title,sub);return a;
    }
    function shelf(parent,label){
        const section=document.createElement('section');section.style.margin='20px 0';
        const head=document.createElement('h3');head.textContent=label;section.append(head);
        const grid=document.createElement('div');grid.className='grid';section.append(grid);parent.append(section);return {section,grid};
    }
    let epoch=0;
    async function addPlex(){
        const g=++epoch,category=S.lib;
        const body=document.getElementById('lib-body');
        body.querySelector('#plex-library-shelves')?.remove();
        if(!['movies','shows'].includes(category))return;
        const root=document.createElement('div');root.id='plex-library-shelves';body.append(root);
        try{
            const d=await call('/libraries');
            if(g!==epoch||S.lib!==category||!root.isConnected)return;
            for(const l of d.libraries.filter(x=>x.type===(category==='movies'?'movie':'show'))){
                const {section,grid}=shelf(root,l.title+' · Plex');
                let start=0;
                const more=document.createElement('button');more.className='btn';more.textContent='Load more Plex titles';section.append(more);
                async function load(){
                    more.disabled=true;
                    try{
                        const d=await call('/libraries/'+l.id+'?start='+start+'&size=48');
                        if(g!==epoch||!section.isConnected)return;
                        for(const x of d.items)grid.append(tile(x));
                        start=d.next;more.hidden=!(d.items.length&&start<d.total);
                    }catch(e){more.textContent='Retry Plex library';}finally{more.disabled=false;}
                }
                more.onclick=load;await load();
            }
        }catch(e){root.remove();}
    }
    let loading=0;
    const oldLoad=loadLibrary;
    loadLibrary=async function(...args){
        loading++;
        try{const result=await oldLoad.apply(this,args);if(S.screen==='library')await addPlex();return result;}
        finally{loading--;}
    };
    const oldRender=renderLibItems;
    renderLibItems=function(...args){const result=oldRender.apply(this,args);if(!loading&&S.screen==='library')addPlex();return result;};
    const oldHome=loadHome;
    loadHome=async function(...args){
        const result=await oldHome.apply(this,args);
        const parent=document.querySelector('#screen-home .screen-scroll');
        parent?.querySelector('#plex-continue-shelf')?.remove();
        if(!parent||S.screen!=='home')return result;
        try{
            const d=await call('/continue');
            if(!d.items.length||S.screen!=='home')return result;
            const {section,grid}=shelf(parent,'Continue watching · Plex');
            section.id='plex-continue-shelf';
            grid.className='rail';for(const x of d.items.slice(0,12)){const a=tile(x);a.style.minWidth='116px';a.style.maxWidth='116px';grid.append(a);}
        }catch{}
        return result;
    };
})();
