"""Plex media provider: catalog, streaming, account progress and connection settings."""
import json
import os
import tempfile
from typing import Literal
import logging
import secrets
import threading
import time
from pathlib import Path
import re
import urllib.request
import urllib.error
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from fastapi.responses import Response, StreamingResponse
from app.routers.auth import get_current_admin
from app.services.profile_policy import profile_policy_guard

router=APIRouter(prefix="/api/plex",tags=["plex-preview"])
CONFIG=Path.home()/".config/nomad-pi/plex.json"

def permitted(admin=Depends(get_current_admin), policy=Depends(profile_policy_guard)):
    if policy and policy.get("enabled"):
        raise HTTPException(403,"Plex preview is unavailable on restricted profiles")
    return admin

def config():
    try:
        d=json.loads(CONFIG.read_text())
        url=d["url"].rstrip("/")
        p=urllib.parse.urlsplit(url)
        if p.scheme not in ("http","https") or not p.hostname or p.username or p.password or p.path or p.query or p.fragment:
            raise ValueError("invalid server URL")
        if not isinstance(d["token"],str) or not d["token"]:
            raise ValueError("missing token")
        return url,d["token"]
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        raise HTTPException(503,"Plex preview is not configured on this Nomad server")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        return None

def upstream(path,params=None,range_header=None,method="GET",accept="application/json",client_id="nomad-pi-plex-preview"):
    base,token=config()
    url=base+path+("?" + urllib.parse.urlencode(params) if params else "")
    req=urllib.request.Request(url,method=method,headers={
        "Accept":accept,"X-Plex-Product":"Nomad Pi","X-Plex-Client-Identifier":client_id,
        "Accept-Encoding":"identity"})
    req.add_unredirected_header("X-Plex-Token",token)
    if range_header:
        req.add_header("Range",range_header)
    try:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(req,timeout=30)
    except urllib.error.HTTPError as exc:
        code=exc.code
        if code==416:
            return exc
        exc.close()
        raise HTTPException(502,f"Plex upstream returned HTTP {code}") from None
    except (OSError,urllib.error.URLError):
        raise HTTPException(502,"Unable to reach Plex from Nomad") from None

def catalog(path,params=None):
    try:
        with upstream(path,params) as r:
            raw=r.read(8*1024*1024+1)
            if len(raw)>8*1024*1024:
                raise ValueError("response too large")
            return json.loads(raw)["MediaContainer"]
    except (ValueError,KeyError,TypeError, OSError):
        raise HTTPException(502,"Unexpected Plex catalog response") from None

def item(x):
    key=str(x.get("ratingKey",""))
    if not key.isdigit() or x.get("type") not in ("movie","show","season","episode"):
        return None
    thumb=x.get("thumb") or ""
    thumb=thumb if isinstance(thumb,str) and re.fullmatch(r"/library/metadata/\d+/thumb(?:/\d+)?",thumb) else ""
    return {"id":key,"title":x.get("title","Untitled"),"type":x.get("type",""),
            "year":x.get("year"),"duration":x.get("duration",0),"summary":x.get("summary",""),
            "index":x.get("index"),"thumb":thumb,
            "resume":x.get("viewOffset",0),"watched":bool(x.get("viewCount",0)),
            "series":x.get("grandparentTitle"),"season":x.get("parentIndex")}

def page(path,start,size):
    d=catalog(path,{"X-Plex-Container-Start":start,"X-Plex-Container-Size":size})
    items=[y for x in d.get("Metadata",[]) if (y:=item(x))]
    return {"items":items,"next":start+len(d.get("Metadata",[])),
            "total":d.get("totalSize",start+len(d.get("Metadata",[])))}

@router.get("/libraries")
def libraries(_=Depends(permitted)):
    d=catalog("/library/sections")
    return {"libraries":[{"id":str(x["key"]),"title":x["title"],"type":x.get("type")}
        for x in d.get("Directory",[]) if str(x.get("key","")).isdigit() and x.get("type") in ("movie","show")]}

@router.get("/libraries/{sid}")
def library(sid:int,start:int=Query(0,ge=0),size:int=Query(48,ge=1,le=100),_=Depends(permitted)):
    return page(f"/library/sections/{sid}/all",start,size)

@router.get("/items/{sid}/children")
def children(sid:int,start:int=Query(0,ge=0),size:int=Query(48,ge=1,le=100),_=Depends(permitted)):
    return page(f"/library/metadata/{sid}/children",start,size)

@router.get("/items/{sid}")
def detail(sid:int,_=Depends(permitted)):
    items=catalog(f"/library/metadata/{sid}").get("Metadata",[])
    if not items:
        raise HTTPException(404,"Plex item not found")
    x=items[0]
    result=item(x)
    if not result:
        raise HTTPException(502,"Unexpected Plex item")
    result["versions"]=[]
    for i,media in enumerate(x.get("Media",[])):
        parts=media.get("Part",[])
        if len(parts)!=1:
            continue
        key=parts[0].get("key","")
        if not isinstance(key,str) or not re.fullmatch(r"/library/parts/\d+/\d+/file(?:\.[A-Za-z0-9]+)?",key):
            continue
        result["versions"].append({"index":i,"container":media.get("container"),
            "video":media.get("videoCodec"),"audio":media.get("audioCodec"),
            "resolution":media.get("videoResolution"),"bitrate":media.get("bitrate"),
            "width":media.get("width"),"height":media.get("height")})
    return result

@router.get("/art/{sid}")
def art(sid:int,v:int|None=None,_=Depends(permitted)):
    path=f"/library/metadata/{sid}/thumb"+(f"/{v}" if v is not None else "")
    with upstream(path,accept="image/*") as r:
        data=r.read(4*1024*1024+1)
        mime=r.headers.get_content_type()
        if len(data)>4*1024*1024 or mime not in ("image/jpeg","image/png","image/webp"):
            raise HTTPException(502,"Invalid Plex artwork")
    return Response(data,media_type=mime,headers={"Cache-Control":"private, max-age=3600"})

@router.api_route("/stream/{sid}/{version}",methods=["GET","HEAD"])
def stream(sid:int,version:int,request:Request,_=Depends(permitted)):
    items=catalog(f"/library/metadata/{sid}").get("Metadata",[])
    if not items:
        raise HTTPException(404,"Plex item not found")
    if items[0].get("type") not in ("movie","episode"):
        raise HTTPException(404,"Not a playable Plex video")
    media=items[0].get("Media",[])
    if version<0 or version>=len(media):
        raise HTTPException(404,"Plex version not found")
    parts=media[version].get("Part",[])
    key=parts[0].get("key","") if len(parts)==1 else ""
    if not isinstance(key,str) or not re.fullmatch(r"/library/parts/\d+/\d+/file(?:\.[A-Za-z0-9]+)?",key):
        raise HTTPException(422,"Unsupported Plex part")
    r=upstream(key,range_header=request.headers.get("range"),method=request.method,accept="*/*")
    headers={"Cache-Control":"private, no-store","Content-Encoding":"identity"}
    for name in ("Content-Length","Content-Range","Accept-Ranges"):
        if r.headers.get(name):
            headers[name]=r.headers[name]
    status=r.code
    mime=r.headers.get_content_type()
    if mime=="application/octet-stream":
        mime={"mp4":"video/mp4","mov":"video/quicktime","mkv":"video/x-matroska"}.get(media[version].get("container"),mime)
    if request.method=="HEAD" or status==416:
        r.close()
        return Response(status_code=status,headers=headers,media_type=mime)
    def chunks():
        try:
            while block:=r.read(256*1024):
                yield block
        finally:
            r.close()
    return StreamingResponse(chunks(),status_code=status,headers=headers,media_type=mime)


# Each browser transcode is isolated, and only URLs emitted by Plex may be
# relayed. Never accept a client-supplied upstream path or URL.
PREFIX="/video/:/transcode/universal/"
_sessions={}
_guard=threading.RLock()

class StartTranscode(BaseModel):
    version:int=0
    quality:int=4000

def _stop_remote(sid):
    try:
        with upstream(PREFIX+"stop",{"session":sid},client_id=sid) as r:
            r.read(4096)
    except HTTPException:
        pass

def _prune():
    with _guard:
        now=time.monotonic()
        expired=[s for s,v in _sessions.items() if now-v["seen"]>300]
        for s in expired:
            _sessions.pop(s,None)
    for s in expired:
        _stop_remote(s)

def _session(sid,admin):
    with _guard:
        s=_sessions.get(sid)
        if s is None or s["uid"]!=admin["id"]:
            raise HTTPException(404,"Plex playback session not found")
        s["seen"]=time.monotonic()
        return s

def _rewrite(data,path,params,sid,session):
    base,_=config()
    origin=urllib.parse.urlsplit(base)
    full=base+path+("?" + urllib.parse.urlencode(params) if params else "")
    def uri(value):
        parsed=urllib.parse.urlsplit(urllib.parse.urljoin(full,value))
        if (parsed.scheme,parsed.netloc)!=(origin.scheme,origin.netloc):
            raise HTTPException(502,"Unexpected external Plex playlist URI")
        if not parsed.path.startswith(PREFIX+"session/"+sid+"/"):
            raise HTTPException(502,"Unexpected Plex transcode playlist path")
        if ".." in urllib.parse.unquote(parsed.path).split("/"):
            raise HTTPException(502,"Invalid Plex transcode path")
        query={k:v for k,v in urllib.parse.parse_qsl(parsed.query) if k.lower()!="x-plex-token"}
        key=parsed.path+"?"+urllib.parse.urlencode(query)
        with _guard:
            if _sessions.get(sid) is not session:
                raise HTTPException(410,"Plex playback closed")
            assets=session["assets"]
            # Stable route IDs for repeatedly refreshed playlists.
            asset=session["reverse"].get(key)
            if asset is None:
                if len(assets)>=50000:
                    raise HTTPException(502,"Plex playlist exceeds relay limit")
                asset=secrets.token_urlsafe(12)
                assets[asset]=(parsed.path,query)
                session["reverse"][key]=asset
        suffix=".m3u8" if parsed.path.endswith(".m3u8") else ".ts"
        return "/api/plex/hls/"+sid+"/"+asset+suffix
    lines=[]
    for line in data.decode("utf-8-sig").splitlines():
        if line and not line.startswith("#"):
            lines.append(uri(line.strip()))
        elif 'URI="' in line:
            lines.append(re.sub(r'URI="([^"]+)"',lambda m:'URI="'+uri(m[1])+'"',line))
        else:
            lines.append(line)
    return ("\n".join(lines)+"\n").encode()

@router.post("/items/{item_id}/transcode")
def start_transcode(item_id:int,body:StartTranscode,admin=Depends(permitted)):
    _prune()
    metadata=detail(item_id,admin)
    if body.version not in [v["index"] for v in metadata["versions"]]:
        raise HTTPException(404,"Plex version not found")
    if body.quality not in (2000,4000,8000,12000):
        raise HTTPException(400,"Unsupported playback quality")
    sid=secrets.token_hex(16)
    params={"path":f"/library/metadata/{item_id}","mediaIndex":body.version,"partIndex":0,
            "protocol":"hls","session":sid,"X-Plex-Session-Identifier":sid,
            "X-Plex-Client-Profile-Name":"Generic","X-Plex-Platform":"Generic",
            "X-Plex-Client-Profile-Extra":"add-transcode-target(type=videoProfile&context=streaming&protocol=hls&container=mpegts&videoCodec=h264&audioCodec=aac)",
            "directPlay":0,"directStream":0,"directStreamAudio":0,"hasMDE":1,
            "location":"lan","offset":0,"fastSeek":1,"videoQuality":100,
            "videoResolution":"1280x720" if body.quality<=4000 else "1920x1080",
            "maxVideoBitrate":body.quality,"autoAdjustQuality":0,
            "subtitles":"none","subtitleStreamID":0,"audioBoost":100}
    with _guard:
        if len(_sessions)>=4:
            raise HTTPException(503,"Too many Plex transcode sessions")
        _sessions[sid]={"uid":admin["id"],"seen":time.monotonic(),"assets":{"start":(PREFIX+"start.m3u8",params)},"reverse":{}}
    return {"id":sid,"url":f"/api/plex/hls/{sid}/start.m3u8"}

@router.api_route("/hls/{sid}/{asset}",methods=["GET","HEAD"])
def transcode_asset(sid:str,asset:str,request:Request,admin=Depends(permitted)):
    session=_session(sid,admin)
    with _guard:
        target=session["assets"].get(asset.removesuffix(".m3u8").removesuffix(".ts"))
    if target is None:
        raise HTTPException(404,"Unknown Plex playback asset")
    path,params=target
    # Fetch whole, bounded TS segments and serve byte ranges locally. This
    # avoids chunked/gzip media responses and inconsistent upstream ranges.
    r=upstream(path,params,accept="*/*",client_id=sid)
    headers={"Cache-Control":"private, no-store","Content-Encoding":"identity"}
    if path.endswith(".m3u8"):
        with r:
            data=r.read(4*1024*1024+1)
        if len(data)>4*1024*1024 or not data.lstrip().startswith(b"#EXTM3U"):
            raise HTTPException(502,"Plex did not return an HLS playlist")
        data=_rewrite(data,path,params,sid,session)
        headers["Content-Length"]=str(len(data))
        logging.getLogger(__name__).info("Plex HLS playlist %s: %s bytes",asset,len(data))
        return Response(data if request.method=="GET" else b"",media_type="application/vnd.apple.mpegurl",headers=headers)
    with r:
        data=r.read(16*1024*1024+1)
    if not data or len(data)>16*1024*1024 or data[0]!=0x47 or len(data)%188:
        raise HTTPException(502,"Plex did not return a valid-sized MPEG-TS segment")
    from app.routers.playback_core import parse_byte_range
    size=len(data)
    headers["Accept-Ranges"]="bytes"
    status=200
    try:
        bounds=parse_byte_range(request.headers.get("range"),size)
    except ValueError:
        return Response(status_code=416,headers={"Content-Range":f"bytes */{size}"})
    if bounds is not None:
        start,end=bounds
        data=data[start:end+1]
        headers["Content-Range"]=f"bytes {start}-{end}/{size}"
        status=206
    headers["Content-Length"]=str(len(data))
    logging.getLogger(__name__).info("Plex HLS TS %s: %s bytes; range=%s",asset,len(data),request.headers.get("range"))
    return Response(data if request.method=="GET" else b"",status_code=status,media_type="video/mp2t",headers=headers)

@router.post("/hls/{sid}/stop")
def stop_transcode(sid:str,admin=Depends(permitted)):
    with _guard:
        s=_sessions.get(sid)
        if s is None:
            return {"stopped":True}
        if s["uid"]!=admin["id"]:
            raise HTTPException(404,"Plex playback session not found")
        _sessions.pop(sid)
    _stop_remote(sid)
    return {"stopped":True}


class Connection(BaseModel):
    url:str
    token:str=""

@router.get("/connection")
def connection(_=Depends(permitted)):
    try:
        url,_token=config()
        return {"configured":True,"url":url}
    except HTTPException:
        return {"configured":False,"url":""}

@router.put("/connection")
def set_connection(body:Connection,_=Depends(permitted)):
    url=body.url.strip().rstrip("/")
    try:
        parsed=urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http","https") or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            raise ValueError()
        if parsed.port is not None and not 1<=parsed.port<=65535:
            raise ValueError()
    except ValueError:
        raise HTTPException(400,"Enter an HTTP(S) Plex server origin, including port if needed")
    token=body.token.strip()
    if not token:
        try:
            old,token=config()
        except HTTPException:
            raise HTTPException(400,"Plex token required")
        if old!=url:
            raise HTTPException(400,"Enter the token again when changing server address")
    # Validate the candidate before writing the existing working configuration.
    req=urllib.request.Request(url+"/library/sections",headers={"Accept":"application/json","X-Plex-Token":token})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(req,timeout=12) as response:
            raw=response.read(4*1024*1024+1)
            if len(raw)>4*1024*1024 or "MediaContainer" not in json.loads(raw):
                raise ValueError()
    except (OSError,ValueError):
        raise HTTPException(502,"Cannot authenticate to that Plex server; existing connection retained") from None
    with _guard:
        if _sessions:
            raise HTTPException(409,"Close active Plex streams before changing connection")
        CONFIG.parent.mkdir(parents=True,exist_ok=True)
        fd,tmp=tempfile.mkstemp(prefix=".plex-",dir=CONFIG.parent)
        try:
            with os.fdopen(fd,"w") as file:
                json.dump({"url":url,"token":token},file)
            os.replace(tmp,CONFIG)
        finally:
            Path(tmp).unlink(missing_ok=True)
    return {"configured":True,"url":url}

@router.get("/continue")
def continue_watching(_=Depends(permitted)):
    try:
        d=catalog("/hubs/continueWatching/items",{"X-Plex-Container-Start":0,"X-Plex-Container-Size":24})
    except HTTPException:
        d=catalog("/library/onDeck",{"X-Plex-Container-Start":0,"X-Plex-Container-Size":24})
    entries=d.get("Metadata",[])
    if not entries:
        entries=[x for hub in d.get("Hub",[]) for x in hub.get("Metadata",[])]
    return {"items":[y for x in entries if x.get("type") in ("movie","episode") and (y:=item(x))][:24]}

class Progress(BaseModel):
    time:int
    state:Literal["playing","paused","stopped"]
    client:str

@router.post("/items/{sid}/progress")
def progress(sid:int,body:Progress,admin=Depends(permitted)):
    if not re.fullmatch(r"[a-f0-9]{32}",body.client):
        raise HTTPException(400,"Invalid playback client")
    d=detail(sid,admin)
    if d["type"] not in ("movie","episode"):
        raise HTTPException(404,"Not a playable Plex video")
    duration=int(d.get("duration") or 0)
    if duration<=0 or not 0<=body.time<=duration+5000:
        raise HTTPException(400,"Invalid playback position")
    position=min(body.time,duration)
    params={"ratingKey":sid,"key":f"/library/metadata/{sid}","identifier":"com.plexapp.plugins.library",
            "time":position,"duration":duration,"state":body.state}
    with upstream("/:/timeline",params,client_id=body.client) as r:
        r.read(8192)
    return {"saved":True}

@router.post("/hls/{sid}/heartbeat")
def transcode_heartbeat(sid:str,admin=Depends(permitted)):
    _session(sid,admin)
    return {"active":True}

def shutdown_transcodes():
    with _guard:
        ids=list(_sessions)
        _sessions.clear()
    for sid in ids:
        _stop_remote(sid)
