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
import subprocess as sp
import sys
import tempfile
import threading
import time


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--source', required=True)
    p.add_argument('--worker', required=True)
    p.add_argument('--encoder', required=True)
    p.add_argument('--lock', required=True)
    p.add_argument('--bind', required=True)
    p.add_argument('--port', type=int, default=8766)
    p.add_argument('--lifetime', type=int, default=600)
    a = p.parse_args()
    source = str(Path(a.source).resolve())
    probe = json.loads(sp.check_output(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=avg_frame_rate:format=duration','-of','json',source], timeout=15))
    rate = min(Fraction(probe['streams'][0]['avg_frame_rate']), Fraction(30))
    duration = Fraction(probe['format']['duration'])
    if not 1 <= rate <= 30 or not 0 < duration <= 12*3600:
        raise ValueError('Unsupported frame rate or duration')
    # Align every boundary to an exact CFR frame, not an arbitrary decimal seek.
    step = Fraction(round(rate)*8, 1) / rate
    count = math.ceil(duration / step)
    prefix = '/' + secrets.token_urlsafe(18) + '/'
    lock = threading.Lock()
    stopping = threading.Event()
    page = b'''<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><body style="background:#111;color:white;font:18px sans-serif"><h3>CedarC on-demand VOD</h3><video controls playsinline preload="metadata" width="100%" src="index.m3u8"></video><p>Fixed movie timeline. Try Play, then seek anywhere.</p></body>'''
    lines = ['#EXTM3U','#EXT-X-VERSION:3',f'#EXT-X-TARGETDURATION:{math.ceil(step)}','#EXT-X-MEDIA-SEQUENCE:0','#EXT-X-PLAYLIST-TYPE:VOD','#EXT-X-INDEPENDENT-SEGMENTS']
    for n in range(count):
        if n:
            lines.append('#EXT-X-DISCONTINUITY')
        lines.extend([f'#EXTINF:{float(min(step,duration-n*step)):.6f},',f'segment-{n}.ts'])
    playlist = ('\n'.join(lines+['#EXT-X-ENDLIST'])+'\n').encode()

    with tempfile.TemporaryDirectory(prefix='cedar-vod-') as tmp:
        root = Path(tmp)
        def segment(n):
            with lock:
                if stopping.is_set():
                    raise RuntimeError('Preview stopping')
                output = root / f'{n}.ts'
                if not output.is_file():
                    start = n*step
                    length = min(step, duration-start)
                    with tempfile.TemporaryDirectory(dir=root) as work:
                        cmd = [sys.executable,a.worker,'--source',source,'--output',work,'--encoder',a.encoder,'--lock',a.lock,'--start',str(float(start)),'--duration',str(float(length))]
                        t = time.monotonic()
                        with open(Path(work)/'worker.log','w+') as log:
                            proc = sp.Popen(cmd,stdout=log,stderr=log)
                            try:
                                rc = proc.wait(timeout=45)
                            except sp.TimeoutExpired:
                                proc.terminate()
                                proc.wait(timeout=25)
                                raise RuntimeError('Chunk timed out')
                            if rc:
                                log.seek(0)
                                raise RuntimeError(log.read()[-2000:])
                        target = Path(work)/'section.ts'
                        sp.run(['ffmpeg','-v','error','-y','-i',str(Path(work)/'index.m3u8'),'-map','0:v:0','-map','0:a:0?','-c','copy','-mpegts_flags','+resend_headers+initial_discontinuity','-f','mpegts',str(target)],check=True,timeout=15)
                        target.replace(output)
                        print(f'Chunk {n}: {float(start):.3f}s + {float(length):.3f}s in {time.monotonic()-t:.2f}s',flush=True)
                    files = sorted(root.glob('*.ts'),key=lambda x:x.stat().st_mtime)
                    for old in files[:-16]:
                        if old != output:
                            old.unlink()
                output.touch()
                return output.read_bytes()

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
                    else:
                        m = re.fullmatch(r'segment-(\d+)\.ts',name)
                        if not m or int(m[1]) >= count:
                            self.send_error(404); return
                        data, mime = segment(int(m[1])), 'video/mp2t'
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
            print(f'Open http://{a.bind}:{server.server_port}{prefix}',flush=True)
            print(f'VOD: {float(duration):.3f}s, {count} chunks, {float(step):.3f}s per full chunk',flush=True)
            deadline = time.monotonic()+a.lifetime
            try:
                while not stopping.is_set() and time.monotonic() < deadline:
                    server.handle_request()
            finally:
                stopping.set()


if __name__ == '__main__': main()
