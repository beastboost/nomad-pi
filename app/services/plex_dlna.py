"""Experimental LAN-only UPnP AV gateway for Plex movies/shows.

Run independently of Nomad: python -m app.services.plex_dlna --bind IP --network CIDR.
No account login exists in UPnP AV: every device in the chosen subnet can browse
the configured Plex account's movie/TV libraries. Explicit opt-in only.
"""
import argparse
import json
from pathlib import Path
import ipaddress
import logging
import re
import socket
import struct
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, urlunsplit
import urllib.request
import urllib.error
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
from app.routers import plex_provider as plex

DEVICE="urn:schemas-upnp-org:device:MediaServer:1"
CD="urn:schemas-upnp-org:service:ContentDirectory:1"
CM="urn:schemas-upnp-org:service:ConnectionManager:1"
SOAP="http://schemas.xmlsoap.org/soap/envelope/"
DIDL="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"
DC="http://purl.org/dc/elements/1.1/"
UPNP="urn:schemas-upnp-org:metadata-1-0/upnp/"
GROUP="239.255.255.250"
MIMES={"mkv":"video/x-matroska","mp4":"video/mp4","mov":"video/quicktime","avi":"video/x-msvideo","mpegts":"video/mp2t","ts":"video/mp2t","webm":"video/webm","mpeg":"video/mpeg"}
PROTOCOLS=",".join("http-get:*:"+v+":*" for v in sorted(set(MIMES.values())|{"audio/mpeg","audio/flac","audio/mp4","audio/wav","audio/x-wav","audio/ogg","image/jpeg","image/png"}))
LOG=logging.getLogger(__name__)
ET.register_namespace("",DIDL)
ET.register_namespace("dc",DC)
ET.register_namespace("upnp",UPNP)
ET.register_namespace("s",SOAP)

def tag(ns,name): return "{"+ns+"}"+name
def element(parent,ns,name,value):
    ET.SubElement(parent,tag(ns,name)).text=str(value)
def xml(root): return ET.tostring(root,encoding="utf-8",xml_declaration=True)
def section_list():
    return [x for x in plex.catalog("/library/sections").get("Directory",[]) if str(x.get("key","")).isdigit() and x.get("type") in ("movie","show")]
def metadata(key):
    m=plex.catalog("/library/metadata/"+str(int(key))).get("Metadata",[])
    if not m or m[0].get("type") not in ("movie","show","season","episode"):
        raise ValueError("Unknown item")
    return m[0]
def media_part(m,version=None):
    for index,v in enumerate(m.get("Media",[])):
        if version is not None and index!=version: continue
        parts=v.get("Part",[])
        if len(parts)!=1: continue
        key=parts[0].get("key","")
        if isinstance(key,str) and re.fullmatch(r"/library/parts/\d+/\d+/file(?:\.[A-Za-z0-9]+)?",key):
            mime=MIMES.get(v.get("container"),"application/octet-stream")
            return index,v,parts[0],mime
    return None
def duration(ms):
    seconds=max(0,int(ms or 0))//1000
    return f"{seconds//3600}:{seconds//60%60:02d}:{seconds%60:02d}"

def append_item(root,m,parent,base):
    key=str(m.get("ratingKey",""))
    if not key.isdigit(): return False
    kind=m.get("type")
    container=kind in ("show","season")
    part=None if container else media_part(m)
    if not container and (kind not in ("movie","episode") or part is None): return False
    x=ET.SubElement(root,tag(DIDL,"container" if container else "item"),
        {"id":"item:"+key,"parentID":parent,"restricted":"1",**({"searchable":"0"} if container else {})})
    title=m.get("title","Untitled")
    if kind=="episode" and m.get("index") is not None: title=f"{m['index']}. {title}"
    element(x,DC,"title",title)
    element(x,UPNP,"class","object.container.storageFolder" if container else "object.item.videoItem")
    if part:
        index,v,p,mime=part
        attrs={"protocolInfo":"http-get:*:"+mime+":*","duration":duration(m.get("duration"))}
        if str(p.get("size","")).isdigit(): attrs["size"]=str(p["size"])
        if v.get("width") and v.get("height"): attrs["resolution"]=f"{v['width']}x{v['height']}"
        ET.SubElement(x,tag(DIDL,"res"),attrs).text=f"{base}/media/{key}/{index}"
    return True

def folder(root,key,parent,title):
    x=ET.SubElement(root,tag(DIDL,"container"),{"id":key,"parentID":parent,"restricted":"1","searchable":"0"})
    element(x,DC,"title",title)
    element(x,UPNP,"class","object.container.storageFolder")

def local_browse(object_id,flag,start,requested,local_base,public_base=None):
    # Reuse MiniDLNA's index and HTTP delivery. Only SOAP Browse is relayed.
    envelope=ET.Element(tag(SOAP,"Envelope"))
    body=ET.SubElement(envelope,tag(SOAP,"Body"))
    action=ET.SubElement(body,tag(CD,"Browse"))
    for k,v in {"ObjectID":object_id,"BrowseFlag":flag,"Filter":"*","StartingIndex":start,
                "RequestedCount":requested,"SortCriteria":""}.items():
        ET.SubElement(action,k).text=str(v)
    req=urllib.request.Request(local_base+"/ctl/ContentDir",data=xml(envelope),
        headers={"Content-Type":'text/xml; charset="utf-8"',"SOAPAction":'"'+CD+'#Browse"'},method="POST")
    with urllib.request.build_opener(urllib.request.ProxyHandler({}),plex.NoRedirect()).open(req,timeout=15) as response:
        raw=response.read(8*1024*1024+1)
    if len(raw)>8*1024*1024 or b"<!DOCTYPE" in raw.upper():raise ValueError("Invalid MiniDLNA response")
    values={x.tag.rsplit("}",1)[-1]:x.text or "" for x in ET.fromstring(raw).find(".//"+tag(CD,"BrowseResponse"))}
    didl=ET.fromstring(values["Result"])
    origin=urlsplit(local_base)
    for x in didl:
        if x.get("id") is not None:x.set("id","local:"+x.get("id"))
        parent=x.get("parentID")
        if parent is not None:x.set("parentID","0" if parent=="-1" else "local:"+parent)
        if x.get("refID") is not None:x.set("refID","local:"+x.get("refID"))
        for child in x:
            if child.tag in (tag(DIDL,"res"),tag(UPNP,"albumArtURI")) and child.text:
                uri=urlsplit(child.text)
                # MiniDLNA may use its own interface address in generated URLs.
                # Keep its resource path, but advertise the known LAN origin.
                if uri.scheme=="http" and uri.path.startswith(("/MediaItems/","/AlbumArt/","/Resized/","/Thumbnails/","/Captions/")):
                    if public_base:
                        child.text=public_base+"/local-resource"+uri.path+("?" + uri.query if uri.query else "")
                    else:
                        child.text=urlunsplit((origin.scheme,origin.netloc,uri.path,uri.query,""))
    values["Result"]=ET.tostring(didl,encoding="unicode")
    return values

def browse(object_id,flag,start,requested,base,local_base=None):
    root=ET.Element(tag(DIDL,"DIDL-Lite"))
    if flag not in ("BrowseMetadata","BrowseDirectChildren"): raise ValueError("Invalid BrowseFlag")
    if not re.fullmatch(r"0|plex|(?:lib|item):\d+|local:[A-Za-z0-9_$.-]{1,512}",object_id): raise ValueError("Invalid ObjectID")
    count=min(requested or 100,100)
    if start<0 or requested<0: raise ValueError("Invalid index")
    if object_id.startswith("local:"):
        if not local_base: raise ValueError("Local backend unavailable")
        local_id=object_id.split(":",1)[1]
        if local_id=="0" and flag=="BrowseMetadata":
            folder(root,"local:0","0","Local media");total=1
        else:return local_browse(local_id,flag,start,count,local_base,base)
    elif object_id=="0":
        if flag=="BrowseMetadata": folder(root,"0","-1","Nomad Pi");total=1
        else:
            folders=([("local:0","Local media")] if local_base else [])+[("plex","Plex")]
            total=len(folders)
            for key,title in folders[start:start+count]:folder(root,key,"0",title)
    elif object_id=="plex":
        if flag=="BrowseMetadata":folder(root,"plex","0","Plex");total=1
        else:
            libs=section_list();total=len(libs)
            for l in libs[start:start+count]:folder(root,"lib:"+str(l["key"]),"plex",l["title"])
    elif object_id.startswith("lib:"):
        key=object_id.split(":")[1]
        lib=next((l for l in section_list() if str(l["key"])==key),None)
        if lib is None: raise ValueError("Unknown library")
        if flag=="BrowseMetadata": folder(root,object_id,"plex",lib["title"]);total=1
        else:
            d=plex.catalog("/library/sections/"+key+"/all",{"X-Plex-Container-Start":start,"X-Plex-Container-Size":count})
            entries=d.get("Metadata",[]);total=int(d.get("totalSize",start+len(entries)))
            for x in entries: append_item(root,x,object_id,base)
    else:
        key=object_id.split(":")[1];m=metadata(key)
        if flag=="BrowseMetadata":
            parent="item:"+str(m["parentRatingKey"]) if m.get("parentRatingKey") else "lib:"+str(m.get("librarySectionID","0"))
            if not append_item(root,m,parent,base): raise ValueError("Not playable")
            total=1
        elif m.get("type") in ("show","season"):
            d=plex.catalog("/library/metadata/"+key+"/children",{"X-Plex-Container-Start":start,"X-Plex-Container-Size":count})
            entries=d.get("Metadata",[]);total=int(d.get("totalSize",start+len(entries)))
            for x in entries: append_item(root,x,object_id,base)
        else: total=0
    return {"Result":ET.tostring(root,encoding="unicode"),"NumberReturned":str(len(root)),"TotalMatches":str(total),"UpdateID":"1"}

# Minimal UPnP service descriptions, advertising only implemented actions.
CD_ACTIONS={
"Browse":[("ObjectID","in","A_ARG_TYPE_ObjectID"),("BrowseFlag","in","A_ARG_TYPE_BrowseFlag"),("Filter","in","A_ARG_TYPE_Filter"),("StartingIndex","in","A_ARG_TYPE_Index"),("RequestedCount","in","A_ARG_TYPE_Count"),("SortCriteria","in","A_ARG_TYPE_SortCriteria"),("Result","out","A_ARG_TYPE_Result"),("NumberReturned","out","A_ARG_TYPE_Count"),("TotalMatches","out","A_ARG_TYPE_Count"),("UpdateID","out","A_ARG_TYPE_UpdateID")],
"GetSearchCapabilities":[("SearchCaps","out","SearchCapabilities")],
"GetSortCapabilities":[("SortCaps","out","SortCapabilities")],
"GetSystemUpdateID":[("Id","out","SystemUpdateID")]}
CM_ACTIONS={
"GetProtocolInfo":[("Source","out","SourceProtocolInfo"),("Sink","out","SinkProtocolInfo")],
"GetCurrentConnectionIDs":[("ConnectionIDs","out","CurrentConnectionIDs")],
"GetCurrentConnectionInfo":[("ConnectionID","in","A_ARG_TYPE_ConnectionID"),("RcsID","out","A_ARG_TYPE_RcsID"),("AVTransportID","out","A_ARG_TYPE_AVTransportID"),("ProtocolInfo","out","A_ARG_TYPE_ProtocolInfo"),("PeerConnectionManager","out","A_ARG_TYPE_ConnectionManager"),("PeerConnectionID","out","A_ARG_TYPE_ConnectionID"),("Direction","out","A_ARG_TYPE_Direction"),("Status","out","A_ARG_TYPE_ConnectionStatus")]}
def scpd(actions):
    states={v for args in actions.values() for _,_,v in args}
    act="".join("<action><name>"+name+"</name><argumentList>"+"".join("<argument><name>"+n+"</name><direction>"+d+"</direction><relatedStateVariable>"+v+"</relatedStateVariable></argument>" for n,d,v in args)+"</argumentList></action>" for name,args in actions.items())
    table=""
    for v in sorted(states):
        dt="ui4" if v in ("A_ARG_TYPE_Index","A_ARG_TYPE_Count","A_ARG_TYPE_UpdateID","SystemUpdateID") else "i4" if v in ("A_ARG_TYPE_ConnectionID","A_ARG_TYPE_RcsID","A_ARG_TYPE_AVTransportID") else "string"
        allowed="<allowedValueList><allowedValue>BrowseMetadata</allowedValue><allowedValue>BrowseDirectChildren</allowedValue></allowedValueList>" if v=="A_ARG_TYPE_BrowseFlag" else ""
        table+=f'<stateVariable sendEvents="no"><name>{v}</name><dataType>{dt}</dataType>{allowed}</stateVariable>'
    return ('<?xml version="1.0"?><scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major><minor>0</minor></specVersion><actionList>'+act+'</actionList><serviceStateTable>'+table+'</serviceStateTable></scpd>').encode()
def description(name,udn):
    services=""
    for service,short in ((CD,"ContentDirectory"),(CM,"ConnectionManager")):
        services+=f"<service><serviceType>{service}</serviceType><serviceId>urn:upnp-org:serviceId:{short}</serviceId><SCPDURL>/{short}.xml</SCPDURL><controlURL>/{short}/control</controlURL><eventSubURL>/{short}/event</eventSubURL></service>"
    return ('<?xml version="1.0"?><root xmlns="urn:schemas-upnp-org:device-1-0"><specVersion><major>1</major><minor>0</minor></specVersion><device><deviceType>'+DEVICE+'</deviceType><friendlyName>'+escape(name)+'</friendlyName><manufacturer>Nomad Pi</manufacturer><modelName>Plex gateway</modelName><UDN>'+udn+'</UDN><serviceList>'+services+'</serviceList></device></root>').encode()
def soap_response(service,action,values):
    env=ET.Element(tag(SOAP,"Envelope"))
    body=ET.SubElement(env,tag(SOAP,"Body"))
    response=ET.SubElement(body,tag(service,action+"Response"))
    for k,v in values.items(): ET.SubElement(response,k).text=str(v)
    return xml(env)
def soap_fault(code=701):
    env=ET.Element(tag(SOAP,"Envelope"));body=ET.SubElement(env,tag(SOAP,"Body"))
    fault=ET.SubElement(body,tag(SOAP,"Fault"))
    ET.SubElement(fault,"faultcode").text="s:Client";ET.SubElement(fault,"faultstring").text="UPnPError"
    detail=ET.SubElement(fault,"detail");err=ET.SubElement(detail,"UPnPError",{"xmlns":"urn:schemas-upnp-org:control-1-0"})
    ET.SubElement(err,"errorCode").text=str(code);ET.SubElement(err,"errorDescription").text="Action failed"
    return xml(env)

class Server(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=True
    def get_request(self):
        conn,addr=super().get_request()
        conn.settimeout(30)
        return conn,addr
    streams=threading.BoundedSemaphore(4)
class Handler(BaseHTTPRequestHandler):
    server_version="NomadUPnP/0.1"
    def allowed(self):
        if ipaddress.ip_address(self.client_address[0]) not in self.server.network:
            self.send_error(403);return False
        return True
    def respond(self,data,mime="text/xml; charset=utf-8",status=200):
        self.send_response(status);self.send_header("Content-Type",mime);self.send_header("Content-Length",str(len(data)));self.end_headers()
        if self.command!="HEAD": self.wfile.write(data)
    def do_HEAD(self): self.do_GET()
    def do_GET(self):
        if not self.allowed():return
        path=urlsplit(self.path).path
        try:
            if path=="/device.xml": self.respond(description(self.server.name,self.server.udn));return
            if path=="/ContentDirectory.xml": self.respond(scpd(CD_ACTIONS));return
            if path=="/ConnectionManager.xml": self.respond(scpd(CM_ACTIONS));return
            if path.startswith("/local-resource/"):
                if not self.server.local_base:self.send_error(404);return
                resource=path.removeprefix("/local-resource")
                if not re.fullmatch(r"/(?:MediaItems|AlbumArt|Resized|Thumbnails|Captions)/[A-Za-z0-9_./-]{1,512}",resource) or ".." in resource.split("/"):
                    self.send_error(404);return
                if not self.server.streams.acquire(blocking=False):self.send_error(503);return
                try:
                    query=urlsplit(self.path).query
                    if len(query)>1024:self.send_error(400);return
                    headers={k:self.headers[k] for k in ("Range","getcontentFeatures.dlna.org","transferMode.dlna.org") if self.headers.get(k)}
                    request=urllib.request.Request(self.server.local_base+resource+("?" + query if query else ""),headers=headers,method=self.command)
                    try:r=urllib.request.build_opener(urllib.request.ProxyHandler({}),plex.NoRedirect()).open(request,timeout=30)
                    except urllib.error.HTTPError as exc:r=exc
                    with r:
                        self.send_response(r.code)
                        for key in ("Content-Type","Content-Length","Content-Range","Accept-Ranges","contentFeatures.dlna.org","transferMode.dlna.org"):
                            if r.headers.get(key):self.send_header(key,r.headers[key])
                        self.send_header("Connection","close");self.end_headers()
                        if self.command=="GET":
                            while block:=r.read(256*1024):self.wfile.write(block)
                finally:self.server.streams.release()
                return
            match=re.fullmatch(r"/media/(\d+)/(\d+)",path)
            if not match:self.send_error(404);return
            if not self.server.streams.acquire(blocking=False):self.send_error(503);return
            try:
                m=metadata(match[1]);part=media_part(m,int(match[2]))
                if not part or m.get("type") not in ("movie","episode"):self.send_error(404);return
                _,v,p,mime=part
                with plex.upstream(p["key"],range_header=self.headers.get("Range"),method=self.command,accept="*/*") as r:
                    self.send_response(r.code)
                    self.send_header("Content-Type",mime)
                    for header in ("Content-Length","Content-Range","Accept-Ranges"):
                        if r.headers.get(header):self.send_header(header,r.headers[header])
                    self.send_header("transferMode.dlna.org","Streaming")
                    self.send_header("Connection","close")
                    self.end_headers()
                    if self.command=="GET" and r.code!=416:
                        while block:=r.read(256*1024):self.wfile.write(block)
            finally:self.server.streams.release()
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception:
            LOG.exception("UPnP media request failed");self.close_connection=True
    def do_POST(self):
        if not self.allowed():return
        try:
            length=int(self.headers.get("Content-Length","0"))
            if not 0<length<=65536: self.send_error(400);return
            raw=self.rfile.read(length)
            if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():raise ValueError("DTD rejected")
            action=ET.fromstring(raw).find(tag(SOAP,"Body"))[0]
            ns,name=action.tag[1:].split("}",1)
            args={x.tag.rsplit("}",1)[-1]:x.text or "" for x in action}
            if ns==CD and self.path=="/ContentDirectory/control":
                if name=="Browse": values=browse(args["ObjectID"],args["BrowseFlag"],int(args.get("StartingIndex",0)),int(args.get("RequestedCount",0)),self.server.base,self.server.local_base)
                elif name=="GetSearchCapabilities":values={"SearchCaps":""}
                elif name=="GetSortCapabilities":values={"SortCaps":""}
                elif name=="GetSystemUpdateID":values={"Id":"1"}
                else:self.respond(soap_fault(401),status=500);return
            elif ns==CM and self.path=="/ConnectionManager/control":
                if name=="GetProtocolInfo":values={"Source":PROTOCOLS,"Sink":""}
                elif name=="GetCurrentConnectionIDs":values={"ConnectionIDs":"0"}
                elif name=="GetCurrentConnectionInfo":values={"RcsID":"-1","AVTransportID":"-1","ProtocolInfo":"","PeerConnectionManager":"","PeerConnectionID":"-1","Direction":"Output","Status":"OK"}
                else:self.respond(soap_fault(401),status=500);return
            else:self.respond(soap_fault(401),status=500);return
            self.respond(soap_response(ns,name,values))
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception:
            LOG.exception("UPnP SOAP request failed");self.respond(soap_fault(),status=500)

def ssdp(bind,network,base,udn,stop,ready=None):
    identities=["upnp:rootdevice",udn,DEVICE,CD,CM]
    def usn(st):return udn if st==udn else udn+"::"+st
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM,socket.IPPROTO_UDP) as sock:
        sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        sock.bind(("",1900))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_ADD_MEMBERSHIP,socket.inet_aton(GROUP)+socket.inet_aton(bind))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_IF,socket.inet_aton(bind))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_TTL,1)
        sock.settimeout(1)
        if ready is not None:ready.set()
        def notify(alive):
            for st in identities:
                lines=["NOTIFY * HTTP/1.1",f"HOST: {GROUP}:1900",f"NT: {st}",f"NTS: ssdp:{'alive' if alive else 'byebye'}",f"USN: {usn(st)}"]
                if alive:lines+=["CACHE-CONTROL: max-age=180",f"LOCATION: {base}/device.xml","SERVER: Linux UPnP/1.0 Nomad/0.1"]
                sock.sendto(("\r\n".join(lines)+"\r\n\r\n").encode(),(GROUP,1900))
        next_announce=0
        try:
            while not stop.is_set():
                if time.monotonic()>=next_announce:
                    notify(True);next_announce=time.monotonic()+60
                try: data,addr=sock.recvfrom(8192)
                except socket.timeout:continue
                if ipaddress.ip_address(addr[0]) not in network:continue
                lines=data.decode("latin1").splitlines()
                if not lines or not lines[0].upper().startswith("M-SEARCH "):continue
                fields={k.strip().lower():v.strip() for line in lines[1:] if ":" in line for k,v in [line.split(":",1)]}
                if fields.get("man","").strip('"').lower()!="ssdp:discover":continue
                st=fields.get("st","");matches=identities if st=="ssdp:all" else [st] if st in identities else []
                for found in matches:
                    reply=["HTTP/1.1 200 OK","CACHE-CONTROL: max-age=180","EXT:",f"LOCATION: {base}/device.xml","SERVER: Linux UPnP/1.0 Nomad/0.1",f"ST: {found}",f"USN: {usn(found)}"]
                    sock.sendto(("\r\n".join(reply)+"\r\n\r\n").encode(),addr)
        finally:notify(False)

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bind",required=True);ap.add_argument("--network",required=True);ap.add_argument("--port",type=int,default=8769)
    ap.add_argument("--name",default="Nomad Pi · Unified");ap.add_argument("--local-port",type=int,default=8200);ap.add_argument("--plex-only",action="store_true");args=ap.parse_args()
    ip=ipaddress.IPv4Address(args.bind);net=ipaddress.IPv4Network(args.network,strict=True)
    if not ip.is_private or ip.is_loopback or ip not in net or net.prefixlen<16:ap.error("Use an explicit private LAN interface and subnet (/16 or narrower)")
    plex.config()
    logging.basicConfig(level=logging.INFO)
    stop=threading.Event();udn="uuid:"+str(uuid.uuid5(uuid.NAMESPACE_DNS,socket.gethostname()+":"+str(args.port)+":nomad-plex"))
    with Server((args.bind,args.port),Handler) as server:
        server.base=f"http://{args.bind}:{server.server_port}";server.network=net;server.udn=udn;server.name=args.name
        server.local_base=None if args.plex_only else f"http://{args.bind}:{args.local_port}"
        def discovery():
            try:ssdp(args.bind,net,server.base,udn,stop)
            except OSError:LOG.exception("SSDP failed; check UDP 1900 and multicast interface")
        t=threading.Thread(target=discovery,daemon=True);t.start()
        print(f"UPnP gateway: {server.base}/device.xml; accessible without login from {net}",flush=True)
        try:server.serve_forever(poll_interval=.5)
        except KeyboardInterrupt:pass
        finally:stop.set();t.join(timeout=3)

# Managed by the Nomad process, not a second systemd application service.
MANAGED_CONFIG=Path.home()/".config/nomad-pi/upnp.json"
class ManagedGateway:
    def __init__(self):
        self.lock=threading.RLock()
        self.server=None;self.stop_event=None;self.http_thread=None;self.ssdp_thread=None
        self.last_error=""
    def status(self):
        with self.lock:
            running=bool(self.server and self.http_thread and self.http_thread.is_alive() and self.ssdp_thread and self.ssdp_thread.is_alive())
            return {"configured":MANAGED_CONFIG.is_file(),"enabled":running,"service":"Nomad UPnP","friendly_name":"Nomad Pi",
                "port":self.server.server_port if self.server else 8769,
                "url":self.server.base+"/device.xml" if self.server else "",
                "message":"Unified local and Plex library" if running else self.last_error or "Unified UPnP disabled"}
    def ensure(self):
        with self.lock:
            if not MANAGED_CONFIG.is_file():
                if self.server:self.stop()
                return
            if self.status()["enabled"]:return
            self.stop()
            try:
                config=json.loads(MANAGED_CONFIG.read_text())
                bind=str(ipaddress.IPv4Address(config["bind"]))
                net=ipaddress.IPv4Network(config["network"],strict=True)
                if not ipaddress.IPv4Address(bind).is_private or ipaddress.IPv4Address(bind).is_loopback or ipaddress.IPv4Address(bind) not in net or net.prefixlen<16:
                    raise ValueError("Invalid private LAN configuration")
                port=int(config.get("port",8769))
                if not 1024<=port<=65535:raise ValueError("Invalid UPnP port")
                local_base="http://127.0.0.1:8200"
                local_browse("0","BrowseDirectChildren",0,1,local_base)
                server=Server((bind,port),Handler)
                self.server=server
                server.base=f"http://{bind}:{server.server_port}";server.network=net;server.name="Nomad Pi"
                server.local_base=local_base
                server.udn="uuid:"+str(uuid.uuid5(uuid.NAMESPACE_DNS,socket.gethostname()+":"+str(port)+":nomad-plex"))
                self.stop_event=threading.Event();ready=threading.Event()
                stop_event=self.stop_event
                def discovery():
                    try:ssdp(bind,net,server.base,server.udn,stop_event,ready)
                    except OSError:LOG.exception("Managed UPnP SSDP failed")
                self.http_thread=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.25},daemon=True)
                self.ssdp_thread=threading.Thread(target=discovery,daemon=True)
                self.http_thread.start();self.ssdp_thread.start()
                if not ready.wait(3):raise RuntimeError("SSDP listener did not initialise")
                self.last_error=""
                LOG.info("Nomad unified UPnP listening at %s",server.base)
            except Exception as exc:
                self.last_error=str(exc);LOG.warning("Unified UPnP not started: %s",exc)
                self.stop()
    def stop(self):
        with self.lock:
            if self.stop_event:self.stop_event.set()
            if self.server:
                if self.http_thread and self.http_thread.is_alive():self.server.shutdown()
                self.server.server_close()
            if self.http_thread:self.http_thread.join(timeout=2)
            if self.ssdp_thread:self.ssdp_thread.join(timeout=3)
            self.server=None;self.stop_event=None;self.http_thread=None;self.ssdp_thread=None

managed=ManagedGateway()

if __name__=="__main__":main()
