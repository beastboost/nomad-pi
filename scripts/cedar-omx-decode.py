#!/usr/bin/env python3
"""Opt-in A733 OMX raw NV12 decoder. System Python with vendor GI required."""
import argparse
from fractions import Fraction
from pathlib import Path
import signal
import sys
import time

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
    a=p.parse_args()
    rate=Fraction(a.rate)
    w,h=a.width,a.height
    if w%2 or h%2 or a.frames<1 or not 1<=rate<=30:
        raise ValueError('Unsupported decode request')
    Gst.init(None)
    demux='matroskademux' if Path(a.source).suffix.lower() in ('.mkv','.webm') else 'qtdemux'
    parser,decoder,caps=('h264parse','omxh264dec','video/x-h264') if a.codec=='h264' else ('h265parse','omxhevcvideodec','video/x-h265')
    pipe=Gst.parse_launch(
        f'filesrc name=source ! {demux} name=demux '
        f'demux. ! {caps} ! queue max-size-buffers=8 max-size-bytes=0 max-size-time=0 ! '
        f'{parser} ! {decoder} ! videoconvert ! videorate ! '
        f'video/x-raw,format=NV12,width={w},height={h},framerate={rate.numerator}/{rate.denominator} ! '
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
            if pts==Gst.CLOCK_TIME_NONE:
                raise RuntimeError('Missing decoded timestamp')
            if first is None:
                first=pts
                if abs(first-start)>1.5*Gst.SECOND/float(rate):
                    raise RuntimeError(f'Unexpected seek timestamp {first/Gst.SECOND} vs {a.start}')
            if previous is not None and abs((pts-previous)-Gst.SECOND/float(rate))>2_000_000:
                raise RuntimeError('Non-CFR OMX output')
            previous=pts
            info=GstVideo.VideoInfo.new_from_caps(sample.get_caps())
            meta=GstVideo.buffer_get_video_meta(buf)
            offsets=meta.offset if meta else info.offset
            strides=meta.stride if meta else info.stride
            data=buf.extract_dup(0,buf.get_size())
            for plane,rows in ((0,h),(1,h//2)):
                offset,stride=int(offsets[plane]),int(strides[plane])
                if stride<w or offset+(rows-1)*stride+w>len(data):
                    raise RuntimeError('Invalid decoded plane layout')
                if stride==w:
                    sys.stdout.buffer.write(data[offset:offset+w*rows])
                else:
                    for row in range(rows):
                        pos=offset+row*stride
                        sys.stdout.buffer.write(data[pos:pos+w])
            count+=1
        sys.stdout.buffer.flush()
        print(f'{decoder}: {count} frames, first={first}, last={previous}',file=sys.stderr,flush=True)
        return 0 if count==a.frames or stopping else 1
    except BrokenPipeError:
        return 0 if stopping else 1
    finally:
        pipe.set_state(Gst.State.NULL)

if __name__=='__main__':
    raise SystemExit(main())
