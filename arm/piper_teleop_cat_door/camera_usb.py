"""Negotiated link speed, independent of USB socket colour or capability."""
from pathlib import Path


def usb_status(device, sys_root='/sys'):
    path = (Path(sys_root)/'class/video4linux'/Path(device).name/'device').resolve()
    for parent in (path, *path.parents):
        if (parent/'speed').is_file() and (parent/'idVendor').is_file():
            serial = parent/'serial'
            return {'usb_speed_mbps': float((parent/'speed').read_text().strip()),
                    'usb_path': parent.name,
                    'usb_serial': serial.read_text().strip() if serial.exists() else ''}
    raise RuntimeError('无法读取相机实际 USB 连接速度: '+device)


def usb_title(speed, *, expected_mbps=None):
    if speed is None:
        return 'USB 待检测', '#ff6666'
    if expected_mbps == 480:
        if speed == 480:
            return 'USB 2.0 · 480 Mbps', '#8af0ba'
        return '需要 USB 2.0 · 实际 %g Mbps' % speed, '#ff4444'
    if speed < 5000:
        return 'USB 2.0 · %g Mbps' % speed, '#ff4444'
    return 'USB 3 · %g Gbps' % (speed/1000), '#8af0ba'


def require_usb3(frames, cfg):
    if cfg.get('camera_usb_mbps') == 480:
        if (cfg.get('width'), cfg.get('height'), cfg.get('fps')) != (1280, 720, 30):
            raise RuntimeError('此 USB 2.0 配置仅验证了 1280×720 MJPEG 30 fps')
        for camera in cfg['cameras']:
            frame = frames.get(camera['name'], {})
            if (frame.get('usb_speed_mbps') != 480 or camera.get('pixel_format') != 'MJPG'
                    or frame.get('factory_serial') != camera.get('factory_serial')):
                raise RuntimeError('相机未以 USB 2.0 连接或身份不符：' + camera['name'])
        return
    if not cfg.get('require_usb3', False):
        return
    invalid=[]
    for camera in cfg['cameras']:
        speed=frames.get(camera['name'], {}).get('usb_speed_mbps')
        if speed is None or speed < 5000:
            invalid.append('%s (%s): %s' % (camera.get('label', camera['name']),
                            camera['name'], usb_title(speed)[0]))
    if invalid:
        raise RuntimeError('禁止采集：每台相机必须为 USB 3（至少 5 Gbps）。'+ '；'.join(invalid))
