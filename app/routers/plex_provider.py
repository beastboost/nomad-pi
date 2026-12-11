"""Read-only Plex library preview. Media remains upstream; no local media cache."""
import json
from pathlib import Path
import re
import urllib.request
import urllib.error
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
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

def upstream(path,params=None,range_header=None,method="GET",accept="application/json"):
    base,token=config()
    url=base+path+("?" + urllib.parse.urlencode(params) if params else "")
    req=urllib.request.Request(url,method=method,headers={
        "Accept":accept,"X-Plex-Product":"Nomad Pi","X-Plex-Client-Identifier":"nomad-pi-plex-preview",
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
    except (ValueError,KeyError,TypeError):
        raise HTTPException(502,"Unexpected Plex catalog response") from None

def item(x):
    key=str(x.get("ratingKey",""))
    if not key.isdigit():
        return None
    thumb=x.get("thumb") or ""
    thumb=thumb if isinstance(thumb,str) and re.fullmatch(r"/library/metadata/\d+/thumb(?:/\d+)?",thumb) else ""
    return {"id":key,"title":x.get("title","Untitled"),"type":x.get("type",""),
            "year":x.get("year"),"duration":x.get("duration",0),"summary":x.get("summary",""),
            "index":x.get("index"),"thumb":thumb,
            "resume":x.get("viewOffset",0)}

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
            "resolution":media.get("videoResolution"),"bitrate":media.get("bitrate")})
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
    media=items[0].get("Media",[])
    if version<0 or version>=len(media):
        raise HTTPException(404,"Plex version not found")
    parts=media[version].get("Part",[])
    key=parts[0].get("key","") if len(parts)==1 else ""
    if not isinstance(key,str) or not re.fullmatch(r"/library/parts/\d+/\d+/file(?:\.[A-Za-z0-9]+)?",key):
        raise HTTPException(422,"Unsupported Plex part")
    r=upstream(key,range_header=request.headers.get("range"),method=request.method,accept="*/*")
    headers={"Cache-Control":"private, no-store"}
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
