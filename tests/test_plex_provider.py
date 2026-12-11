"""Offline regression tests: no Plex credentials, network or hardware needed."""
import pytest
from fastapi import HTTPException
from xml.etree import ElementTree as ET
from app.routers import plex_provider as p
from app.services import plex_dlna as d

def test_rewrite_hls_stable_and_no_token(monkeypatch):
    monkeypatch.setattr(p,"config",lambda:("http://plex.invalid:32400","private"))
    sid="a"*32
    session={"assets":{},"reverse":{}}
    monkeypatch.setattr(p,"_sessions",{sid:session})
    path=p.PREFIX+"session/"+sid+"/index.m3u8"
    raw=b"#EXTM3U\n#EXTINF:3,\n00001.ts?X-Plex-Token=secret\n"
    out=p._rewrite(raw,path,{},sid,session)
    assert b"secret" not in out and b"/api/plex/hls/" in out and out.endswith(b".ts\n")
    assert p._rewrite(raw,path,{},sid,session)==out
    with pytest.raises(HTTPException):
        p._rewrite(b"#EXTM3U\nhttp://evil.invalid/video.ts\n",path,{},sid,session)
    with pytest.raises(HTTPException):
        p._rewrite(b"#EXTM3U\n../../other.ts\n",path,{},sid,session)

def test_plex_item_rejects_non_video_and_bad_artwork():
    assert p.item({"ratingKey":"1","type":"photo"}) is None
    x=p.item({"ratingKey":"2","type":"movie","thumb":"http://evil.invalid","viewOffset":1200})
    assert x["thumb"]=="" and x["resume"]==1200

def test_unified_root_has_two_sources():
    result=d.browse("0","BrowseDirectChildren",0,10,"http://192.168.1.2:8769","http://127.0.0.1:8200")
    root=ET.fromstring(result["Result"])
    assert [x.get("id") for x in root]==["local:0","plex"]
    assert result["TotalMatches"]=="2"

def test_didl_original_never_contains_plex_token():
    root=ET.Element(d.tag(d.DIDL,"DIDL-Lite"))
    item={"ratingKey":"7","type":"movie","title":"Test & film","duration":12000,
          "Media":[{"container":"mkv","Part":[{"key":"/library/parts/1/2/file.mkv","size":123}]}]}
    assert d.append_item(root,item,"lib:2","http://192.168.1.2:8769")
    res=root.find(".//"+d.tag(d.DIDL,"res"))
    assert res.text=="http://192.168.1.2:8769/media/7/0"
    assert res.get("protocolInfo")=="http-get:*:video/x-matroska:*"
