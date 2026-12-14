"""Negotiated link speed, independent of USB socket colour or capability."""
from pathlib import Path
import math
import re


def dcxin_port(camera):
    """DCXIN cameras share a USB serial. A fixed hub port identifies the view."""
    path = camera.get('usb_path')
    if not isinstance(path, str) or not re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', path):
        raise ValueError('DCXIN 缺少有效的 USB 物理端口')
    identity = 'dcxin-' + path
    if (camera.get('identity_method') != 'uvc_port' or
            (camera.get('usb_vid'), camera.get('usb_pid')) != ('1bcf', '2d50') or
            camera.get('pixel_format') != 'MJPG' or camera.get('serial') != identity or
            camera.get('factory_serial') != identity):
        raise ValueError('DCXIN 型号、端口标识或格式不一致，请重新登记相机')
    return path


def usb_status(device, sys_root='/sys', *, camera=None):
    path = (Path(sys_root)/'class/video4linux'/Path(device).name/'device').resolve()
    for parent in (path, *path.parents):
        if (parent/'speed').is_file() and (parent/'idVendor').is_file():
            if camera is not None and camera.get('identity_method') == 'uvc_port':
                if (parent.name != dcxin_port(camera)
                        or (parent/'idVendor').read_text().strip().lower() != camera['usb_vid']
                        or (parent/'idProduct').read_text().strip().lower() != camera['usb_pid']
                        or (path/'driver').resolve().name != 'uvcvideo'):
                    raise RuntimeError('DCXIN 设备或端口已变化，请重新确认相机视角')
            serial = parent/'serial'
            return {'usb_speed_mbps': float((parent/'speed').read_text().strip()),
                    'usb_path': parent.name,
                    'usb_serial': serial.read_text().strip() if serial.exists() else ''}
    raise RuntimeError('无法读取相机实际 USB 连接速度: '+device)


def usb_title(speed):
    if speed is None:
        return 'USB 待检测', '#ff6666'
    if speed < 5000:
        return 'USB 2.0 · %g Mbps' % speed, '#ff4444'
    return 'USB 3 · %g Gbps' % (speed/1000), '#8af0ba'


def require_usb3(frames, cfg):
    if not cfg.get('require_usb3', False):
        return
    invalid=[]
    for camera in cfg['cameras']:
        speed=frames.get(camera['name'], {}).get('usb_speed_mbps')
        if speed is None or not math.isfinite(speed) or speed < 5000:
            invalid.append('%s (%s): %s' % (camera.get('label', camera['name']),
                            camera['name'], usb_title(speed)[0]))
    if invalid:
        raise RuntimeError('禁止采集：每台相机必须为 USB 3（至少 5 Gbps）。'+ '；'.join(invalid))
