#!/usr/bin/env python3
"""Opt-in A733 OMX raw NV12 decoder. System Python with vendor GI required."""
import argparse
import os
from fractions import Fraction
from pathlib import Path
import signal
import sys
import time

# Vendor shared libraries can write directly to fd 1. Reserve a private
# binary descriptor before importing or initializing GStreamer.
RAW = os.fdopen(os.dup(1), 'wb', buffering=1024*1024)
os.dup2(2, 1)

import gi
gi.require_version('Gst','1.0')
gi.require_version('GstVideo','1.0')
from gi.repository import Gst, GstVideo


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--source',required=True)
    p.add_argument('--codec',choices=['h264','hevc'],required=True)
    p.add_argument('--start',type=float,required=True)
    p.add_argument('--frames',type=int,required=True)
    p.add_argument('--rate',required=True)
    p.add_argument('--width',type=int,required=True)
    p.add_argument('--height',type=int,required=True)
    p.add_argument('--inspect',action='store_true',help='Report native timestamps without feeding the encoder')
    p.add_argument('--pad-height',type=int,default=0,help='Add limited-range black rows to packed NV12')
    a=p.parse_args()
    rate=Fraction(a.rate)
    w,h=a.width,a.height
    if w%2 or h%2 or a.frames<1 or not 1<=rate<=30:
        raise ValueError('Unsupported decode request')
    out_h=a.pad_height or h
    if out_h<h or out_h-h>15 or out_h%2:
        raise ValueError('Unsupported direct padding')
    top=((out_h-h)//2)//2*2
    bottom=out_h-h-top
    y_top=bytes([16])*(w*top)
    y_bottom=bytes([16])*(w*bottom)
    uv_top=bytes([128])*(w*(top//2))
    uv_bottom=bytes([128])*(w*(bottom//2))
    Gst.init(None)
    demux='matroskademux' if Path(a.source).suffix.lower() in ('.mkv','.webm') else 'qtdemux'
    parser,decoder,caps=('h264parse','omxh264dec','video/x-h264') if a.codec=='h264' else ('h265parse','omxhevcvideodec','video/x-h265')
    pipe=Gst.parse_launch(
        f'filesrc name=source ! {demux} name=demux '
        f'demux. ! {caps} ! queue max-size-buffers=8 max-size-bytes=0 max-size-time=0 ! '
        f'{parser} ! {decoder} ! '
        'video/x-raw ! '
        'appsink name=out sync=false max-buffers=2 drop=false')
    pipe.get_by_name('source').set_property('location',str(Path(a.source).resolve()))
    sink=pipe.get_by_name('out')
    bus=pipe.get_bus()
    stopping=False
    def stop(*_):
        nonlocal stopping
        stopping=True
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    def check_error():
        msg=bus.pop_filtered(Gst.MessageType.ERROR)
        if msg:
            err,debug=msg.parse_error()
            raise RuntimeError(f'{err}: {debug}')
    count=0
    try:
        pipe.set_state(Gst.State.PAUSED)
        state,_,_=pipe.get_state(10*Gst.SECOND)
        check_error()
        if state not in (Gst.StateChangeReturn.SUCCESS,Gst.StateChangeReturn.NO_PREROLL):
            raise RuntimeError(f'OMX preroll failed: {state}')
        start=round(a.start*Gst.SECOND)
        if start and not pipe.seek_simple(Gst.Format.TIME,Gst.SeekFlags.FLUSH|Gst.SeekFlags.ACCURATE,start):
            raise RuntimeError('Accurate OMX seek rejected')
        pipe.set_state(Gst.State.PLAYING)
        deadline=time.monotonic()+10
        first=None
        previous=None
        logged_caps=False
        while count<a.frames and not stopping:
            sample=sink.emit('try-pull-sample',200*Gst.MSECOND)
            check_error()
            if sample is None:
                if sink.get_property('eos') or time.monotonic()>deadline:
                    raise RuntimeError(f'OMX stopped after {count}/{a.frames} frames')
                continue
            deadline=time.monotonic()+10
            buf=sample.get_buffer()
            segment=sample.get_segment()
            pts=segment.to_stream_time(Gst.Format.TIME,buf.pts)
            if a.inspect:
                delta = None if previous is None else pts-previous
                print(f'OMX-TIMING frame={count} raw_pts={buf.pts} stream_pts={pts} delta_ns={delta} duration={buf.duration} segment_start={segment.start} segment_time={segment.time} flags={int(buf.get_flags())}',file=sys.stderr,flush=True)
            if not a.inspect and pts==Gst.CLOCK_TIME_NONE:
                raise RuntimeError('Missing decoded timestamp')
            # An accurate seek may clip the first sample to the segment start.
            # A sub-half-frame remainder belongs to the preceding CFR picture.
            # Skip only that initial remainder, never conceal later timing errors.
            period = Gst.SECOND/float(rate)
            if (not a.inspect and first is None and start > 0
                    and pts != Gst.CLOCK_TIME_NONE
                    and abs(pts-start) < 2_000_000
                    and 0 < buf.duration < period/2):
                print(f'Skipping clipped initial frame: pts={pts}, duration={buf.duration}',file=sys.stderr,flush=True)
                continue
            if first is None:
                first=pts
                if not a.inspect and abs(first-start)>1.5*Gst.SECOND/float(rate):
                    raise RuntimeError(f'Unexpected seek timestamp {first/Gst.SECOND} vs {a.start}')
            if not a.inspect and previous is not None and abs((pts-previous)-Gst.SECOND/float(rate))>2_000_000:
                raise RuntimeError(f'Non-CFR OMX output at frame {count}: previous={previous}, current={pts}, delta={pts-previous}')
            previous=pts
            caps=sample.get_caps()
            info=GstVideo.VideoInfo.new_from_caps(caps)
            fmt=info.finfo.name
            meta=GstVideo.buffer_get_video_meta(buf)
            offsets=meta.offset if meta else info.offset
            strides=meta.stride if meta else info.stride
            data=buf.extract_dup(0,buf.get_size())
            if not logged_caps:
                print(f'OMX negotiated {caps.to_string()}, strides={list(strides)}, offsets={list(offsets)}, bytes={len(data)}',file=sys.stderr,flush=True)
                logged_caps=True
            # Vendor OMX can expose macroblock-aligned storage instead of
            # the visible frame dimensions. Never force those dimensions in caps.
            if not (w<=info.width<=w+31 and h<=info.height<=h+31):
                raise RuntimeError(f'Unexpected OMX dimensions {info.width}x{info.height} vs {w}x{h}')
            if fmt not in ('NV12','I420','YV12'):
                raise RuntimeError(f'Unsupported OMX raw format: {fmt}')
            def plane_bytes(plane, cols, rows):
                offset,stride=int(offsets[plane]),int(strides[plane])
                if offset<0 or stride<cols or offset+(rows-1)*stride+cols>len(data):
                    raise RuntimeError('Invalid decoded plane layout')
                if stride==cols:
                    return data[offset:offset+cols*rows]
                return b''.join(data[offset+r*stride:offset+r*stride+cols] for r in range(rows))
            y=plane_bytes(0,w,h)
            if fmt=='NV12':
                uv=plane_bytes(1,w,h//2)
            else:
                u,v=(1,2) if fmt=='I420' else (2,1)
                uv=bytearray(w*h//2)
                uv[0::2]=plane_bytes(u,w//2,h//2)
                uv[1::2]=plane_bytes(v,w//2,h//2)
            if a.inspect:
                import zlib
                print(f'OMX-PICTURE frame={count} crc={zlib.crc32(y):08x}',file=sys.stderr,flush=True)
            else:
                if top: RAW.write(y_top)
                RAW.write(y)
                if bottom: RAW.write(y_bottom)
                if top: RAW.write(uv_top)
                RAW.write(uv)
                if bottom: RAW.write(uv_bottom)
            count+=1
        RAW.flush()
        print(f'{decoder}: {count} frames, first={first}, last={previous}',file=sys.stderr,flush=True)
        return 0 if count==a.frames or stopping else 1
    except BrokenPipeError:
        return 0 if stopping else 1
    finally:
        pipe.set_state(Gst.State.NULL)
        RAW.close()

if __name__=='__main__':
    raise SystemExit(main())
