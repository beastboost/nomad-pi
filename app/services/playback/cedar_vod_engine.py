#!/usr/bin/env python3
"""Isolated LAN VOD prototype using the existing Cedar worker; not a production endpoint."""
import argparse
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import secrets
import signal
import shutil
import struct
import subprocess as sp
import sys
import tempfile
import threading
import time


def rebase_fragment(data, number, base, frames_per_segment, rate):
    """Rebase single-track CFR fMP4 to the absolute movie clock.
    Fail closed on unexpected box layouts or timescales.
    """
    data = bytearray(data)
    local = (number-base)*frames_per_segment*rate.denominator
    offset = base*frames_per_segment*rate.denominator
    found = {b'tfdt':0,b'sidx':0,b'mfhd':0}
    def walk(start,end):
        while start < end:
            if end-start < 8:
                raise ValueError('Truncated MP4 box')
            size,typ = struct.unpack_from('>I4s',data,start)
            if size < 8 or start+size > end:
                raise ValueError('Unexpected MP4 box size')
            p = start+8
            if typ in (b'moof',b'traf'):
                walk(p,start+size)
            elif typ in found:
                found[typ]+=1
                if typ == b'mfhd':
                    struct.pack_into('>I',data,p+4,number+1)
                else:
                    if typ == b'sidx':
                        if struct.unpack_from('>I',data,p+8)[0] != rate.numerator:
                            raise ValueError('Unexpected sidx timescale')
                        pos=p+12
                    else:
                        pos=p+4
                    if data[p] != 1:
                        raise ValueError('Expected 64-bit timestamp')
                    old=struct.unpack_from('>Q',data,pos)[0]
                    if old != local:
                        raise ValueError(f'Unexpected local timestamp {old}, expected {local}')
                    struct.pack_into('>Q',data,pos,old+offset)
            start+=size
    walk(0,len(data))
    if found != {b'tfdt':1,b'sidx':1,b'mfhd':1}:
        raise ValueError(f'Unexpected fragment layout {found}')
    return bytes(data)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--source', required=True)
    p.add_argument('--worker', required=True)
    p.add_argument('--encoder', required=True)
    p.add_argument('--lock', required=True)
    p.add_argument('--bind', required=True)
    p.add_argument('--port', type=int, default=8766)
    p.add_argument('--lifetime', type=int, default=600)
    p.add_argument('--batch', type=int, choices=[2,4,8], default=4)
    p.add_argument('--width', type=int, default=1920)
    p.add_argument('--height', type=int, default=1080)
    p.add_argument('--bitrate', type=int, default=4000000)
    p.add_argument('--fmp4', action='store_true', help='Continuous-clock video and separate AAC audio prototype')
    p.add_argument('--decoder', choices=['software','omx','omx-direct'], default='software')
    p.add_argument('--decode-helper', default='')
    p.add_argument('--ready-file',default='')
    a = p.parse_args()
    if a.decoder in ('omx','omx-direct') and (not a.fmp4 or not Path(a.decode_helper).is_file()):
        p.error('OMX preview requires --fmp4 and --decode-helper')
    ext = 'm4s' if a.fmp4 else 'ts'
    source = str(Path(a.source).resolve())
    probe = json.loads(sp.check_output(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=avg_frame_rate:format=duration','-of','json',source], timeout=15))
    rate = min(Fraction(probe['streams'][0]['avg_frame_rate']), Fraction(30))
    duration = Fraction(probe['format']['duration'])
    if not 1 <= rate <= 30 or not 0 < duration <= 12*3600:
        raise ValueError('Unsupported frame rate or duration')
    # Align every boundary to an exact CFR frame, not an arbitrary decimal seek.
    step = Fraction(round(rate)*2, 1) / rate
    count = math.ceil(duration / step)
    prefix = '/' + secrets.token_urlsafe(18) + '/'
    lock = threading.Lock()
    stopping = threading.Event()
    page = rb'''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><body style="background:#111;color:white;font:18px sans-serif"><h3>CedarC buffered VOD</h3><video id="v" controls playsinline preload="metadata" width="100%" src="index.m3u8"></video><pre id="stats" style="white-space:pre-wrap;color:white">Initialising playback diagnostics...</pre><script>
const v=document.getElementById('v');let waits=0,frames=0,last=0;
v.addEventListener('waiting',()=>waits++);
if(v.requestVideoFrameCallback){const frame=()=>{frames++;v.requestVideoFrameCallback(frame)};v.requestVideoFrameCallback(frame)}
setInterval(()=>{let ahead=0;for(let i=0;i<v.buffered.length;i++)if(v.buffered.start(i)<=v.currentTime&&v.buffered.end(i)>=v.currentTime)ahead=v.buffered.end(i)-v.currentTime;const q=v.getVideoPlaybackQuality?.();document.getElementById('stats').textContent='Time: '+v.currentTime.toFixed(2)+' / '+v.duration.toFixed(2)+'\nBuffered ahead: '+ahead.toFixed(2)+' s\nWaiting events: '+waits+'\nDisplayed callbacks/s: '+(frames-last)+'\nDropped / total: '+(q?q.droppedVideoFrames+' / '+q.totalVideoFrames:'unavailable')+'\nReady state: '+v.readyState;last=frames},1000)
</script></body>'''
    lines = ['#EXTM3U','#EXT-X-VERSION:7' if a.fmp4 else '#EXT-X-VERSION:3',f'#EXT-X-TARGETDURATION:{math.ceil(step)}','#EXT-X-MEDIA-SEQUENCE:0','#EXT-X-PLAYLIST-TYPE:VOD','#EXT-X-INDEPENDENT-SEGMENTS']
    if a.fmp4:
        lines.append('#EXT-X-MAP:URI="video-init.mp4"')
        page = page.replace(b'CedarC buffered VOD',b'CedarC continuous-clock fMP4').replace(b'src="index.m3u8"',b'src="master.m3u8"')
    for n in range(count):
        if not a.fmp4 and n and n % a.batch == 0:
            lines.append('#EXT-X-DISCONTINUITY')
        lines.extend([f'#EXTINF:{float(min(step,duration-n*step)):.6f},',f'segment-{n}.{ext}'])
    playlist = ('\n'.join(lines+['#EXT-X-ENDLIST'])+'\n').encode()
    master = ('#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-INDEPENDENT-SEGMENTS\n'
              '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Original AAC",DEFAULT=YES,AUTOSELECT=YES,URI="audio/index.m3u8"\n'
              f'#EXT-X-STREAM-INF:BANDWIDTH={a.bitrate*2+1000000},AUDIO="audio"\nindex.m3u8\n').encode()
    cache_parent = str(Path(a.lock).resolve().parent) if a.fmp4 else None
    if a.fmp4:
        # /tmp may be RAM-backed on this small board. Store the full audio
        # rendition beside the encoder instead, with a conservative space gate.
        if shutil.disk_usage(cache_parent).free < Path(source).stat().st_size + 128*1024*1024:
            raise RuntimeError('Insufficient free disk space for temporary audio rendition')
        audio_probe = json.loads(sp.check_output(['ffprobe','-v','error','-select_streams','a:0','-show_entries','stream=codec_name,profile','-of','json',source],timeout=15))
        audio_stream = audio_probe['streams'][0]
        if audio_stream.get('codec_name') != 'aac' or audio_stream.get('profile') != 'LC':
            raise ValueError('This prototype requires original AAC-LC audio')

    with tempfile.TemporaryDirectory(prefix='cedar-vod-',dir=cache_parent) as tmp:
        root = Path(tmp)
        if a.fmp4:
            audio_dir = root/'audio'
            audio_dir.mkdir()
            print('Preparing original AAC audio once (stream copy only)...',flush=True)
            sp.run(['ffmpeg','-v','error','-nostdin','-y','-i',source,'-map','0:a:0','-c:a','copy','-vn','-sn','-dn','-f','hls','-hls_time','2','-hls_list_size','0','-hls_playlist_type','vod','-hls_segment_type','fmp4','-hls_segment_filename',str(audio_dir/'audio_%05d.m4s'),str(audio_dir/'index.m3u8')],check=True,timeout=300)
            audio_manifest = audio_dir/'index.m3u8'
            audio_manifest.write_text(re.sub(r'#EXT-X-TARGETDURATION:\d+',f'#EXT-X-TARGETDURATION:{math.ceil(step)}',audio_manifest.read_text()))
            print('Audio ready; no per-batch AAC encoder restarts',flush=True)
        video_init = None
        active = None
        last_requested = None
        last_request_time = 0.0
        completed = set()
        # Cache returned rebased fragments independently of a cancelled batch.
        served = root/'served'
        served.mkdir()

        def finish_active(cancel=False):
            nonlocal active
            if active is None:
                return
            proc, directory, started, base = active
            interrupted = cancel and proc.poll() is None
            if interrupted:
                proc.terminate()
            try:
                rc = proc.wait(timeout=25 if interrupted else 45)
            except sp.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=25)
                rc = 1
            active = None
            if rc or interrupted:
                import shutil
                shutil.rmtree(directory, ignore_errors=True)
                completed.discard(base)
                if not cancel:
                    raise RuntimeError(f'Batch {base} failed ({rc})')
            else:
                manifest = (directory/'index.m3u8').read_text()
                expected = min(a.batch,count-base)
                if '#EXT-X-ENDLIST' not in manifest or any(
                    f'segment_{k:05d}.{ext}' not in manifest.splitlines()
                    for k in range(expected)
                ):
                    import shutil
                    shutil.rmtree(directory, ignore_errors=True)
                    raise RuntimeError(f'Batch {base} omitted expected segments')
                completed.add(base)
                print(f'Batch {base}: completed in {time.monotonic()-started:.2f}s',flush=True)

        def launch(base):
            nonlocal active
            assert active is None
            directory = root / f'batch-{base}'
            directory.mkdir(exist_ok=True)
            start = base*step
            length = min(step*a.batch, duration-start)
            cmd = [sys.executable,a.worker,'--source',source,'--output',str(directory),'--encoder',a.encoder,'--lock',a.lock,'--start',str(float(start)),'--duration',str(float(length)),'--hls-time','2','--width',str(a.width),'--height',str(a.height),'--bitrate',str(a.bitrate)]
            if a.fmp4:
                cmd.append('--fmp4-video')
            if a.decoder in ('omx','omx-direct'):
                cmd += ['--decoder',a.decoder,'--decode-helper',a.decode_helper]
            t = time.monotonic()
            with open(directory/'worker.log','w') as log:
                proc = sp.Popen(cmd,stdout=log,stderr=log)
            active = (proc,directory,t,base)
            print(f'Batch {base}: started',flush=True)

        def prefetch():
            while not stopping.wait(.1):
                if not lock.acquire(blocking=False):
                    continue
                try:
                    if active and active[0].poll() is not None:
                        finish_active()
                    if active or last_requested is None or time.monotonic()-last_request_time > 20:
                        continue
                    if a.fmp4:
                        # Find the first hole ahead of the latest requested fragment.
                        # Begin exactly there, not at an earlier batch boundary.
                        for n in range(last_requested, min(count,last_requested+3*a.batch)):
                            if locate(n) is None:
                                launch(n)
                                break
                    else:
                        base = last_requested // a.batch * a.batch
                        for next_base in (base,base+a.batch,base+2*a.batch):
                            if next_base < count and next_base not in completed:
                                launch(next_base)
                                break
                except Exception as exc:
                    print(f'Prefetch: {exc}',flush=True)
                finally:
                    lock.release()

        def locate(n):
            # Called with lock held. Prefer already published fragments.
            if (served/f'{n}.m4s').is_file():
                return served, 0
            for directory in sorted(root.glob('batch-*'),key=lambda d:d.stat().st_mtime,reverse=True):
                base = int(directory.name.split('-')[-1])
                if not base <= n < base+a.batch:
                    continue
                name = f'segment_{n-base:05d}.{ext}'
                try:
                    if (directory/name).is_file() and name in (directory/'index.m3u8').read_text().splitlines():
                        return directory, base
                except OSError:
                    pass
            return None

        def segment(n):
            nonlocal active,last_requested,last_request_time,video_init
            with lock:
                if stopping.is_set():
                    raise RuntimeError('Preview stopping')
                t = time.monotonic()
                last_requested,last_request_time = n,t
                if a.fmp4:
                    cached = served/f'{n}.m4s'
                    if cached.is_file():
                        cached.touch()
                        return cached.read_bytes()
                    found = locate(n)
                    if found:
                        directory,base = found
                    else:
                        base = active[3] if active and active[3] <= n < active[3]+a.batch else n
                        directory = root/f'batch-{base}'
                else:
                    base = n // a.batch * a.batch
                    directory = root / f'batch-{base}'
                name = f'segment_{n-base:05d}.{ext}'
                output = directory / name
                def ready():
                    try:
                        manifest = (directory/'index.m3u8').read_text()
                        return output.is_file() and name in manifest.splitlines()
                    except OSError:
                        return False
                if active and active[0].poll() is not None:
                    finish_active()
                if not ready():
                    if active and active[3] != base:
                        finish_active(cancel=True)
                    if active is None:
                        launch(base)
                    deadline = time.monotonic()+30
                    while not ready():
                        if stopping.is_set():
                            finish_active(cancel=True)
                            raise RuntimeError('Preview stopping')
                        if active[0].poll() is not None:
                            finish_active()
                            if not ready():
                                raise RuntimeError(f'Batch omitted chunk {n}')
                            break
                        if time.monotonic() >= deadline:
                            finish_active(cancel=True)
                            raise RuntimeError('Chunk timed out')
                        time.sleep(.03)
                directory.touch()
                dirs = sorted(root.glob('batch-*'),key=lambda x:x.stat().st_mtime)
                for old in dirs[:-10]:
                    if old != directory and (not active or old != active[1]):
                        import shutil
                        shutil.rmtree(old,ignore_errors=True)
                        completed.discard(int(old.name.split('-')[-1]))
                print(f'Chunk {n}: {float(n*step):.3f}s, request {time.monotonic()-t:.3f}s',flush=True)
                data = output.read_bytes()
                if a.fmp4:
                    init = (directory/'init.mp4').read_bytes()
                    if video_init is None:
                        video_init = init
                    elif video_init != init:
                        raise RuntimeError('Encoder initialization changed between batches')
                    data = rebase_fragment(data,n,base,round(rate)*2,rate)
                    cached = served/f'{n}.m4s'
                    cached.write_bytes(data)
                    for old in sorted(served.glob('*.m4s'),key=lambda x:x.stat().st_mtime)[:-48]:
                        old.unlink()
                return data

        def init_segment():
            if video_init is None:
                segment(0)
            return video_init

        producer = threading.Thread(target=prefetch,daemon=True)
        producer.start()

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self): self.serve(False)
            def do_GET(self): self.serve(True)
            def serve(self, body):
                path = self.path.split('?',1)[0]
                if not path.startswith(prefix):
                    self.send_error(404); return
                name = path[len(prefix):]
                try:
                    if name in ('','index.html'):
                        data, mime = page, 'text/html; charset=utf-8'
                    elif name == 'index.m3u8':
                        data, mime = playlist, 'application/vnd.apple.mpegurl'
                    elif a.fmp4 and name == 'master.m3u8':
                        data, mime = master, 'application/vnd.apple.mpegurl'
                    elif a.fmp4 and name == 'video-init.mp4':
                        data, mime = init_segment(), 'video/mp4'
                    elif a.fmp4 and re.fullmatch(r'audio/(?:index\.m3u8|init\.mp4|audio_\d+\.m4s)',name):
                        file = root/name
                        if not file.is_file():
                            self.send_error(404); return
                        data = file.read_bytes()
                        mime = 'application/vnd.apple.mpegurl' if name.endswith('.m3u8') else 'audio/mp4'
                    else:
                        m = re.fullmatch(r'segment-(\d+)\.'+ext,name)
                        if not m or int(m[1]) >= count:
                            self.send_error(404); return
                        data, mime = segment(int(m[1])), 'video/mp4' if a.fmp4 else 'video/mp2t'
                except Exception as exc:
                    print(str(exc),flush=True)
                    self.send_error(503,'Chunk unavailable'); return
                size = len(data)
                r = self.headers.get('Range')
                if r:
                    m = re.fullmatch(r'bytes=(\d*)-(\d*)',r)
                    if not m or not (m[1] or m[2]):
                        self.send_error(416); return
                    if m[1]:
                        start,end = int(m[1]),min(int(m[2]) if m[2] else size-1,size-1)
                    else:
                        start,end = max(0,size-int(m[2])),size-1
                    if start > end:
                        self.send_error(416); return
                    self.send_response(206)
                    self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
                    data = data[start:end+1]
                else:
                    self.send_response(200)
                self.send_header('Content-Type',mime)
                self.send_header('Content-Length',str(len(data)))
                self.send_header('Accept-Ranges','bytes')
                self.send_header('Cache-Control','no-store')
                self.end_headers()
                if body:
                    try: self.wfile.write(data)
                    except (BrokenPipeError,ConnectionResetError): pass

        class Server(ThreadingHTTPServer):
            daemon_threads = False
            block_on_close = True
        with Server((a.bind,a.port),Handler) as server:
            server.timeout = 1
            signal.signal(signal.SIGINT,lambda *_:stopping.set())
            signal.signal(signal.SIGTERM,lambda *_:stopping.set())
            if a.ready_file:
                ready=Path(a.ready_file)
                temp=ready.with_suffix('.tmp')
                temp.write_text(json.dumps({'port':server.server_port,'prefix':prefix}))
                temp.replace(ready)
            else:
                print(f'Open http://{a.bind}:{server.server_port}{prefix}',flush=True)
            print(f'VOD: {float(duration):.3f}s, {count} chunks, {float(step):.3f}s per full chunk',flush=True)
            deadline = time.monotonic()+a.lifetime
            try:
                while not stopping.is_set() and time.monotonic() < deadline:
                    server.handle_request()
            finally:
                stopping.set()
        producer.join(timeout=30)
        with lock:
            finish_active(cancel=True)


if __name__ == '__main__': main()
