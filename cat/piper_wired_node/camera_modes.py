"""The user's two selected sensor modes; preview size never changes these."""
import hmac
import json
import struct

MODES = {
    '640x480_30': dict(width=640,height=480,fps=30,label='640×480 · 30 FPS · FOV ≈55°×43°'),
    '1280x720_30': dict(width=1280,height=720,fps=30,label='1280×720 · 30 FPS · FOV ≈70°×43°'),
}


def selected_mode(cfg):
    for name,mode in MODES.items():
        if all(cfg[k]==mode[k] for k in ('width','height','fps')):
            return name
    raise ValueError('相机模式不属于已选的两档')


def mode_request(cfg,key,nonce):
    body=json.dumps({'mode':selected_mode(cfg),'protocol':2},separators=(',',':')).encode()
    return struct.pack('!I',len(body))+body+hmac.digest(key,b'video-mode'+nonce+body,'sha256')


def verify_mode(body,signature,key,nonce):
    if not hmac.compare_digest(signature,hmac.digest(key,b'video-mode'+nonce+body,'sha256')):
        raise ValueError('相机模式请求校验失败')
    data=json.loads(body)
    if data.get('protocol')!=2 or data.get('mode') not in MODES:
        raise ValueError('不支持的相机模式')
    return {k:v for k,v in MODES[data['mode']].items() if k!='label'}
