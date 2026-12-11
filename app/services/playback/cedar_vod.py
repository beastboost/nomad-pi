"""Opt-in, ticket-proxied finite VOD backend; never bind publicly."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
from .cedar_a733 import cedar_paths
from .hls import HLSJobError

ASSET = re.compile(r'(?:master\.m3u8|index\.m3u8|video-init\.mp4|segment-\d+\.m4s|audio/(?:index\.m3u8|init\.mp4|audio_\d+\.m4s))')

def enabled():
    return (Path.home()/'nomad-cedar'/'.vod-preview-enabled').is_file()

@dataclass
class Job:
    process: object
    directory: object
    url: str = ""

class CedarVOD:
    def __init__(self):
        self.lock=threading.RLock()
        self.jobs={}

    def ids(self):
        with self.lock:
            return list(self.jobs)

    def start(self,sid,source,caps):
        with self.lock:
            if self.jobs:
                raise HLSJobError('Finite video converter busy; close the other player')
            encoder,_,device_lock=cedar_paths()
            directory=tempfile.TemporaryDirectory(prefix='nomad-vod-control-',dir=str(encoder.parent))
            ready=Path(directory.name)/'ready.json'
            cmd=[sys.executable,str(Path(__file__).with_name('cedar_vod_engine.py')),
                 '--source',source,'--worker',str(Path(__file__).with_name('cedar_vod_worker.py')),
                 '--encoder',str(encoder),'--lock',str(device_lock),
                 '--bind','127.0.0.1','--port','0','--lifetime','43200','--batch','4','--fmp4',
                 '--ready-file',str(ready),
                 '--width',str(min(1920,caps.get('max_width') or 1920)),
                 '--height',str(min(1080,caps.get('max_height') or 1080)),
                 '--bitrate',str(min(4000000,caps.get('max_bitrate') or 4000000))]
            try:
                with open(Path(directory.name)/'engine.log','w') as log:
                    proc=subprocess.Popen(cmd,stdout=log,stderr=log,start_new_session=True)
            except Exception:
                directory.cleanup()
                raise
            job=Job(proc,directory)
            self.jobs[sid]=job
        try:
            deadline=time.monotonic()+60
            while time.monotonic()<deadline:
                with self.lock:
                    if self.jobs.get(sid) is not job:
                        raise HLSJobError('Finite playback was closed')
                    if proc.poll() is not None:
                        raise HLSJobError('Finite playback preparation failed: '+(Path(directory.name)/'engine.log').read_text()[-1500:])
                    if ready.is_file():
                        info=json.loads(ready.read_text())
                        if not (1<=int(info['port'])<=65535 and re.fullmatch(r'/[A-Za-z0-9_-]+/',info['prefix'])):
                            raise HLSJobError('Invalid local worker handshake')
                        job.url=f"http://127.0.0.1:{info['port']}{info['prefix']}"
                        return
                time.sleep(.1)
            raise HLSJobError('Finite playback preparation timed out')
        except Exception:
            self.stop(sid)
            raise

    def stop(self,sid):
        with self.lock:
            job=self.jobs.get(sid)
            if not job:
                return
            proc=job.process
            try:
                if proc.poll() is None:
                    # During audio preparation the child has not installed the
                    # graceful signal handler. Terminate the entire group then.
                    if job.url:
                        proc.terminate()
                    else:
                        os.killpg(proc.pid,signal.SIGTERM)
                    try:
                        proc.wait(timeout=35)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid,signal.SIGTERM)
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            os.killpg(proc.pid,signal.SIGKILL)
                            proc.wait(timeout=5)
                # Clean descendants if the leader unexpectedly exited.
                try: os.killpg(proc.pid,signal.SIGTERM)
                except ProcessLookupError: pass
            finally:
                self.jobs.pop(sid,None)
                job.directory.cleanup()

    def status(self,sid):
        with self.lock:
            job=self.jobs.get(sid)
            return {'running':bool(job and job.process.poll() is None),
                    'playlist_ready':bool(job and job.url),
                    'encoder':'cedar:h264','finite':True,'hardware_accelerated':True}

    def read(self,sid,name):
        if not ASSET.fullmatch(name):
            raise FileNotFoundError(name)
        with self.lock:
            job=self.jobs.get(sid)
            if not job or not job.url or job.process.poll() is not None:
                raise HLSJobError('Finite playback ended; reopen the player')
            url=job.url+name
        try:
            # Never pass client URLs or headers to the local worker.
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url,timeout=55) as res:
                data=res.read(16*1024*1024+1)
                if len(data)>16*1024*1024:
                    raise HLSJobError('Finite playback asset too large')
                return data,res.headers.get_content_type()
        except urllib.error.HTTPError as exc:
            if exc.code==404:
                raise FileNotFoundError(name) from exc
            raise HLSJobError('Finite worker could not supply segment') from exc
        except (OSError,urllib.error.URLError) as exc:
            raise HLSJobError('Finite worker unavailable') from exc

vod_manager=CedarVOD()
