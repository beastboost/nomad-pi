#!/usr/bin/env python3
"""CFR H.264 HLS worker: bounded FFmpeg decode -> native CedarC encode -> mux."""
import argparse
import fcntl
from fractions import Fraction
import json
from pathlib import Path
import signal
import subprocess as sp
import time


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--source', required=True)
    p.add_argument('--output', required=True)
    p.add_argument('--encoder', required=True)
    p.add_argument('--lock', required=True)
    p.add_argument('--start', type=float, default=0)
    p.add_argument('--width', type=int, default=1920)
    p.add_argument('--height', type=int, default=1080)
    p.add_argument('--bitrate', type=int, default=4000000)
    p.add_argument('--duration', type=float, default=0)
    p.add_argument('--hls-time', type=float, default=2)
    p.add_argument('--fmp4-video', action='store_true')
    p.add_argument('--decoder', choices=['software','omx','omx-direct'], default='software')
    p.add_argument('--decode-helper', default='')
    a = p.parse_args()
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with open(a.lock, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        probe = json.loads(sp.check_output(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=width,height,avg_frame_rate,codec_name,pix_fmt,color_range','-of','json',a.source],timeout=15))['streams'][0]
        rate = Fraction(probe['avg_frame_rate'])
        if not 1 <= rate <= 60:
            raise ValueError('Unsupported frame rate')
        rate = min(rate, Fraction(30))
        fps = max(1, round(rate))
        w0,h0 = int(probe['width']),int(probe['height'])
        scale = min(1,a.width/w0,a.height/h0)
        w,h = max(2,int(w0*scale)//2*2),max(2,int(h0*scale)//2*2)
        w = min(a.width//16*16, (w+15)//16*16)
        h = min(a.height//2*2, (h+15)//16*16)
        if w < 16 or h < 16:
            raise ValueError('Unsupported output dimensions')
        vf = f'scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={rate},format=nv12'
        output = Path(a.output).resolve()
        output.mkdir(parents=True,exist_ok=True)
        common = ['ffmpeg','-hide_banner','-loglevel','warning','-nostdin','-y']
        limit = ['-t',str(a.duration)] if a.duration > 0 else []
        decode = common + ['-threads','3','-ss',str(max(0,a.start)),'-i',a.source,'-map','0:v:0','-an','-sn','-dn','-filter_threads','1','-vf',vf] + limit + ['-c:v','rawvideo','-threads','1','-f','rawvideo','pipe:1']
        hardware_decode = None
        if a.decoder in ('omx','omx-direct'):
            if not a.fmp4_video or a.duration <= 0 or probe.get('pix_fmt') != 'yuv420p':
                raise ValueError('OMX preview requires bounded 8-bit fMP4 video')
            if not Path(a.decode_helper).is_file():
                raise ValueError('Missing OMX decode helper')
            frames = round(a.duration*rate)
            hardware_decode = ['/usr/bin/python3',a.decode_helper,
                '--source',a.source,'--codec',probe['codec_name'],
                '--start',str(a.start),'--frames',str(frames),'--rate',str(rate),
                '--width',str(w0),'--height',str(h0)]
            decode = common + ['-f','rawvideo','-pixel_format','nv12',
                '-video_size',f'{w0}x{h0}','-framerate',str(rate),'-i','pipe:0',
                '-filter_threads','1','-vf',vf,'-c:v','rawvideo','-threads','1',
                '-f','rawvideo','pipe:1']
            if a.decoder == 'omx-direct':
                # Preserve the source pixels when only height alignment is needed.
                # Full-range sources and actual resizing use the tested converter.
                if w==w0 and h0%2==0 and 0<=h-h0<=15 and probe.get('color_range')!='pc':
                    hardware_decode += ['--pad-height',str(h)]
                    decode = None
                    print(f'OMX direct NV12: {w0}x{h0} -> {w}x{h}; no FFmpeg raw-video conversion',flush=True)
                else:
                    print('OMX direct unavailable for this geometry/range; using raw converter',flush=True)
        encode = [a.encoder,'--width',str(w),'--height',str(h),'--fps',str(fps),'--bitrate',str(a.bitrate),'--gop',str(2*fps),'--level','41','--frames','0']
        ts = f'setts=pts=N*{rate.denominator}/({rate.numerator}*TB):dts=N*{rate.denominator}/({rate.numerator}*TB):duration={rate.denominator}/({rate.numerator}*TB)'
        mux = common + ['-fflags','+genpts','-thread_queue_size','8','-probesize','32768','-analyzeduration','0','-f','h264','-framerate',str(rate),'-i','pipe:0','-ss',str(max(0,a.start)),'-i',a.source,'-map','0:v:0','-map','1:a:0?','-c:v','copy','-bsf:v',ts,'-c:a','aac','-ac','2','-ar','48000','-b:a','192k'] + limit + ['-avoid_negative_ts','make_zero','-f','hls','-hls_time',str(a.hls_time),'-hls_list_size','0','-hls_playlist_type','event','-hls_segment_type','mpegts','-hls_flags','independent_segments+temp_file','-hls_segment_filename',str(output/'segment_%05d.ts'),str(output/'index.m3u8')]
        if a.fmp4_video:
            mux = common + ['-fflags','+genpts','-thread_queue_size','8','-probesize','32768','-analyzeduration','0','-f','h264','-framerate',str(rate),'-i','pipe:0','-map','0:v:0','-an','-c:v','copy','-bsf:v',ts] + limit + ['-f','hls','-hls_time',str(a.hls_time),'-hls_list_size','0','-hls_playlist_type','event','-hls_segment_type','fmp4','-hls_segment_options',f'video_track_timescale={rate.numerator}','-hls_fmp4_init_filename','init.mp4','-hls_flags','independent_segments+temp_file','-hls_segment_filename',str(output/'segment_%05d.m4s'),str(output/'index.m3u8')]
        print(f'Cedar live: {w}x{h} {rate} fps, start={a.start}, bitrate={a.bitrate}',flush=True)
        children = []
        def finish(proc, timeout):
            try: return proc.wait(timeout=timeout)
            except sp.TimeoutExpired:
                proc.terminate()
                try: return proc.wait(timeout=2)
                except sp.TimeoutExpired:
                    proc.kill(); return proc.wait()
        try:
            if stopping:
                return 0
            upstream = None
            if hardware_decode:
                upstream = sp.Popen(hardware_decode,stdout=sp.PIPE)
                children.append(upstream)
            if decode is None:
                d = upstream
            else:
                d = sp.Popen(decode,stdin=upstream.stdout if upstream else None,stdout=sp.PIPE)
                children.append(d)
                if upstream:
                    upstream.stdout.close()
            e = sp.Popen(encode,stdin=d.stdout,stdout=sp.PIPE); children.append(e); d.stdout.close()
            m = sp.Popen(mux,stdin=e.stdout); children.append(m); e.stdout.close()
            while not stopping:
                if all(c.poll() is not None for c in children):
                    return 0 if all(c.returncode == 0 for c in children) else 1
                if any(c.poll() not in (None,0) for c in children):
                    break
                if m.poll() is not None and e.poll() is None:
                    break
                time.sleep(.1)
            return 0 if stopping else 1
        finally:
            # Stop input first, let the native encoder drain EOF, then stop mux.
            if children:
                if children[0].poll() is None: children[0].terminate()
                finish(children[0],2)
            # Drain the remaining stages in pipe order, including the optional
            # raw-frame conversion stage. Do not kill a healthy encoder first.
            for child in children[1:]:
                finish(child,5)


if __name__ == '__main__':
    raise SystemExit(main())
