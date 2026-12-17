#!/usr/bin/env python3
"""Measure concurrent DCXIN USB payload, using the actual Cat capture binary.
Run as cat, with the collection window closed. No output frames are saved.
E.g. timeout -k 4 100 python3 ghn_usb_meter.py 60 /dev/video0 /dev/video2 /dev/video4
"""
import argparse, ctypes, json, os, pathlib, queue, re, shutil, signal, subprocess as sp
import sys, tempfile, threading, time

P = pathlib.Path
clock = time.monotonic
RUN_ENV = dict(os.environ, LC_ALL="C", LANGUAGE="C")
PROBE = r"""
#include <stdio.h>
#include <stdlib.h>
#include <setjmp.h>
#include <jpeglib.h>
struct err { struct jpeg_error_mgr j; jmp_buf b; };
static void fatal(j_common_ptr c) { longjmp(((struct err*)c->err)->b,1); }
static void silent(j_common_ptr c) { (void)c; }
int valid(const unsigned char *p, unsigned long n) {
    struct jpeg_decompress_struct c={0};
    struct err e;
    unsigned char row[1280*3]; JSAMPROW rows[1]={row};
    if(n<4||p[0]!=255||p[1]!=216||p[n-2]!=255||p[n-1]!=217) return 0;
    c.err=jpeg_std_error(&e.j); e.j.error_exit=fatal; e.j.output_message=silent;
    if(setjmp(e.b)) { jpeg_destroy_decompress(&c); return 0; }
    jpeg_create_decompress(&c);
    jpeg_mem_src(&c,p,n);
    int ok=jpeg_read_header(&c,TRUE)==JPEG_HEADER_OK &&
           c.image_width==1280 && c.image_height==720;
    if(ok) {
        c.out_color_space=JCS_RGB;
        ok=jpeg_start_decompress(&c) && c.output_components==3;
    }
    while(ok && c.output_scanline<c.output_height)
        ok=jpeg_read_scanlines(&c,rows,1)==1;
    if(ok) ok=jpeg_finish_decompress(&c) && !e.j.num_warnings;
    jpeg_destroy_decompress(&c);
    return ok;
}
"""

def decoder(folder):
    lib = str(P(folder)/"check.so")
    sp.run(["cc","-O2","-shared","-fPIC","-x","c","-","-ljpeg","-o",lib],
           input=PROBE, text=True, check=True, timeout=12)
    f = ctypes.CDLL(lib).valid
    f.argtypes=[ctypes.c_char_p,ctypes.c_ulong]
    f.restype=ctypes.c_int
    return f

def identity(device):
    if not re.fullmatch('/dev/video[0-9]+', device):
        raise ValueError("Expected /dev/videoN")
    interface = (P('/sys/class/video4linux')/P(device).name/'device').resolve(strict=True)
    usb = next(p for p in interface.parents if (p/'idVendor').is_file())
    code = ':'.join((usb/f).read_text().strip() for f in ['idVendor','idProduct'])
    if code.lower()!='1bcf:2d50':
        raise ValueError(f'{device} is not DCXIN 1bcf:2d50')
    return dict(device=device, port=usb.name, usb_mbps=(usb/'speed').read_text().strip(),
                usb_devnum=int((usb/'devnum').read_text()), rdev=os.stat(device).st_rdev)

def ctl(dev,*args):
    p=sp.run(['v4l2-ctl','-d',dev,*args],env=RUN_ENV,text=True,stdout=sp.PIPE,
             stderr=sp.STDOUT,timeout=3)
    if p.returncode:
        raise RuntimeError(p.stdout.strip()[:220] or 'v4l2-ctl failed')
    return p.stdout

def getmode(dev):
    text=ctl(dev,'--get-fmt-video','--get-parm')
    size=re.search(r'Width/Height\s*:\s*(\d+)/(\d+)',text)
    fmt=re.search(r"Pixel Format\s*:\s*'([^']{4})'",text)
    fps=re.search(r'Frames per second:\s*([\d.]+)\s*\((\d+)/(\d+)\)',text)
    if not size or not fmt or not fps:
        raise RuntimeError(f'Cannot read original mode for {dev}: {text[:320]}')
    return dict(width=int(size[1]),height=int(size[2]),fmt=fmt[1],fps=float(fps[1]),
                numerator=int(fps[2]),denominator=int(fps[3]))

def expected(m):
    return (m['width'],m['height'],m['fmt'])==(1280,720,'MJPG') and m['numerator']==m['denominator']*30

def unused(dev):
    if shutil.which('fuser'):
        p=sp.run(['fuser',dev],stdout=sp.PIPE,stderr=sp.PIPE,timeout=3,env=RUN_ENV)
        if p.returncode==0:
            raise RuntimeError(f'{dev} is in use; no owner stopped')

def restore(ch):
    dev=ch['device']
    if identity(dev)!=ch['identity']:
        raise RuntimeError('device changed; no attempt to reconfigure')
    before=ch['before']
    now=getmode(dev)
    if now!=before:
        unused(dev)
        ctl(dev,'--set-fmt-video=width={width},height={height},pixelformat={fmt}'.format(**before),
            '--set-parm='+str(before['numerator']/before['denominator']))
    ch['restored']=getmode(dev)==before
    if not ch['restored']:
        raise RuntimeError(f'{dev}: failed to restore original format/rate')

def frames(proc,i,events,check):
    try:
        while True:
            line=proc.stdout.readline(160)
            if not line:
                events.put(('end',i,clock(),'capture process ended'));return
            n,stamp,seq,flags=line.split()
            n=int(n)
            if not 0<n<=1280*720*4:
                raise ValueError('invalid length')
            raw=proc.stdout.read(n)
            if len(raw)!=n:
                raise EOFError('truncated pipe frame')
            arrival=clock()
            good=bool(check(raw,n))
            events.put(('frame',i,arrival,(float(stamp),int(seq),n,good)))
    except Exception as exc:
        events.put(('end',i,clock(),str(exc)))

def diagnostics(proc,ch):
    for line in proc.stderr:
        s=line.decode(errors='replace').strip()
        if 'Rejected ' in s:
            ch['capture_rejected']+=1
        if 'capture discontinuity' in s:
            ch['capture_discontinuities']+=1
        if len(ch['log'])<5:
            ch['log'].append(s)
        else:
            ch['latest_log']=s

def stats(ch,bins):
    prev=ch.get('_prev')
    stamp,seq,n,good,arrival=ch['_prev']=ch.pop('_row')
    ch['frames']+=1
    ch['jpeg_bad']+=int(not good)
    ch['jpeg_bytes']+=n
    if prev:
        gap=(seq-prev[1])%2**32
        if 0<gap<2**31:ch['seq_missing']+=gap-1
        else:ch['seq_backwards']+=1
        capture_ms=(stamp-prev[0])*1000
        arrival_ms=(arrival-prev[-1])*1000
        ch['gaps_over_60ms']+=int(capture_ms>60)
        ch['max_capture_ms']=max(ch['max_capture_ms'],round(capture_ms,3))
        ch['max_arrival_ms']=max(ch['max_arrival_ms'],round(arrival_ms,3))
    else:
        ch['_first']=stamp
    bins[int(arrival-ch['_start'])]+=n

def measure(channels,seconds,procs,check):
    events=queue.SimpleQueue()
    threads=[]
    for i,(p,ch) in enumerate(zip(procs,channels)):
        for func,args in [(diagnostics,(p,ch)),(frames,(p,i,events,check))]:
            t=threading.Thread(target=func,args=args,daemon=True);t.start();threads.append(t)
    bins=[0]*seconds
    started=clock()
    last=[None]*len(channels)
    start=None
    end=started+7
    try:
        # Warm up each stream before starting the shared wall-clock window.
        while clock()<end:
            now=clock()
            for i,t in enumerate(last):
                if t is None and now-started>5.5 or t is not None and now-t>1.6:
                    raise TimeoutError(f"{channels[i]['device']} no frame within startup/streaming limit")
            try:kind,i,at,payload=events.get(timeout=.075)
            except queue.Empty:continue
            if kind=='end':
                raise RuntimeError(f"{channels[i]['device']}: {payload}")
            ch=channels[i]
            last[i]=at
            if start is None and all(last):
                start=max(last)+1.0
                end=start+seconds
                for c in channels:c['_start']=start
            if start is not None and start<=at<end:
                ch['_row']=(*payload,at)
                stats(ch,bins)
            else:
                ch['warmup_frames']+=1
                ch['warmup_bad']+=int(not payload[-1])
        if start is None or any(t is None or end-t>.2 for t in last):
            raise TimeoutError('no common stream or camera stalled at end')
        return bins
    finally:
        for p in procs:
            if p.poll() is None:p.terminate()
        for t in threads:t.join(.5)

def run(a,check):
    result=dict(seconds=a.seconds,cameras=[],stream_ok=False,clean=False)
    chs=result['cameras']
    procs=[]
    try:
        for dev in a.devices:
            ident=identity(dev)
            if any(ident['port']==c['identity']['port'] for c in chs):raise ValueError('duplicate camera')
            unused(dev)
            if 'MJPG' not in ctl(dev,'--list-formats'):raise ValueError(f'{dev} does not advertise MJPG')
            chs.append(dict(device=dev,identity=ident,before=getmode(dev),capture_rejected=0,
                       capture_discontinuities=0,log=[],frames=0,seq_missing=0,seq_backwards=0,
                       jpeg_bad=0,jpeg_bytes=0,max_capture_ms=0,max_arrival_ms=0,gaps_over_60ms=0,
                       warmup_frames=0,warmup_bad=0))
        for ch in chs:
            if ch['identity']!=identity(ch['device']):raise RuntimeError('device changed at startup')
            procs.append(sp.Popen([a.binary,ch['device'],'1280','720','30','--mjpeg'],
                         stdin=sp.DEVNULL,stderr=sp.PIPE,stdout=sp.PIPE,env=RUN_ENV))
        time.sleep(.18)
        for ch in chs:
            try:ch['negotiated']=getmode(ch['device'])
            except Exception as exc:ch['mode_read_warning']=str(exc)
        bins=measure(chs,a.seconds,procs,check)
        result.update(stream_ok=True,total_MBps=round(sum(bins)/1e6/a.seconds,3),
                      peak_1s_MBps=round(max(bins)/1e6,3),
                      total_Mbps=round(sum(bins)*8e-6/a.seconds,3),
                      peak_1s_Mbps=round(max(bins)*8e-6,3))
    except (KeyboardInterrupt,Exception) as e:
        result['error']=repr(e)
    finally:
        for p in procs:
            if p.poll() is None:p.terminate()
        for p,ch in zip(procs,chs):
            try:p.wait(timeout=1.)
            except sp.TimeoutExpired:
                p.kill()
                try:p.wait(timeout=1.)
                except sp.TimeoutExpired:ch['cleanup_error']='driver wedged';continue
            ch['capture_exit']=p.returncode
            try:
                ch['after_capture']=getmode(ch['device'])
                restore(ch)
            except Exception as exc:ch['cleanup_error']=str(exc)
        for ch in chs:
            if result['stream_ok']:
                ch['fps_wall']=round(ch['frames']/a.seconds,3)
                if ch['frames']>1 and ch['_prev'][0]>ch['_first']:
                    ch['fps_sensor']=round((ch['frames']-1)/(ch['_prev'][0]-ch['_first']),3)
                ch['jpeg_MBps']=round(ch['jpeg_bytes']/a.seconds/1e6,3)
            for k in list(ch):
                if k.startswith('_'):del ch[k]
        result['clean']=result['stream_ok'] and all(
            c.get('restored') and expected(c.get('negotiated') or c['after_capture'])
            and c['frames']>=a.seconds*30-2 and c.get('fps_sensor',0)>=29.8
            and not any(c[k] for k in ('jpeg_bad','seq_missing','seq_backwards',
                'capture_rejected','gaps_over_60ms')) for c in chs)
    return result

if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('seconds',type=int)
    ap.add_argument('devices',nargs='+')
    ap.add_argument('--binary',default=str(P.home()/'piper_wired_node/v4l2_capture'))
    a=ap.parse_args()
    if not (1<=len(a.devices)<=3 and 2<=a.seconds<=300):ap.error('1 to 3 devices, 2 to 300 seconds')
    def interrupt(*args):raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM,interrupt)
    with tempfile.TemporaryDirectory(prefix='ghn-jpg-') as folder:
        result=run(a,decoder(folder))
    print(json.dumps(result,ensure_ascii=False),flush=True)
    sys.exit(0 if result['clean'] else 1)
