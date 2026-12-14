"""Supported RGB capture modes. Preview dimensions do not change recorded frames."""
import copy
import hmac
import json
import re
import struct


D435_MODES = {
    '640x480_30': dict(width=640,height=480,fps=30,label='640×480 · 30 FPS · FOV ≈55°×43°'),
    '1280x720_30': dict(width=1280,height=720,fps=30,label='1280×720 · 30 FPS · FOV ≈70°×43°'),
}
MJPEG_MODES = {
    f'{width}x{height}_30': dict(width=width, height=height, fps=30,
                                label=f'{width}×{height} · 30 FPS · MJPEG')
    for width, height in ((1280, 720), (1920, 1080), (1920, 1200))
}
# CLI diagnostics accept the union, then validate against the connected camera family.
MODES = {**MJPEG_MODES, **D435_MODES}
_ROLES = {'cam0': 'wrist', 'cam1': 'top_left', 'cam2': 'top_right'}
_ROTATIONS = (0, 90, 180, 270)


def _registered_views(cameras):
    """Validate the local bindings, returning only the two negotiable fields per view."""
    if not isinstance(cameras, list) or len(cameras) not in (2, 3):
        raise ValueError('需要两台或三台已登记的 DCXIN 相机')
    views = {}
    ports = set()
    for c in cameras:
        if not isinstance(c, dict):
            raise ValueError('相机配置格式错误')
        name, port = c.get('name'), c.get('usb_path')
        rotation = c.get('preview_rotation_cw', 0)
        if (not isinstance(name, str) or name not in _ROLES or name in views
                or c.get('role') != _ROLES[name]):
            raise ValueError('相机视角名称与角色不一致或重复')
        if (not isinstance(port, str) or not re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', port)
                or port in ports or c.get('identity_method') != 'uvc_port'
                or (c.get('usb_vid'), c.get('usb_pid'), c.get('pixel_format')) != ('1bcf', '2d50', 'MJPG')
                or c.get('serial') != 'dcxin-' + port or c.get('factory_serial') != 'dcxin-' + port
                or c.get('rgb_profiles')):
            raise ValueError('DCXIN 设备身份或 USB 端口无效，请核对部署配置')
        if (type(rotation) is not int or rotation not in _ROTATIONS
                or c.get('stored_rotation_cw', 0) != 0):
            raise ValueError('相机预览角度无效，记录画面须保留传感器方向')
        ports.add(port)
        views[name] = dict(usb_path=port, preview_rotation_cw=rotation)
    return views


def remap_views(cameras, views):
    """Keep role IDs, labels and image keys fixed. Only registered ports can move."""
    known = _registered_views(cameras)
    if not isinstance(views, dict) or set(views) != set(known):
        raise ValueError('视角必须与已登记的相机角色完全一致')
    available = {c['usb_path']: c for c in cameras}
    result = copy.deepcopy(cameras)
    for c in result:
        view = views[c['name']]
        if not isinstance(view, dict) or set(view) != {'usb_path', 'preview_rotation_cw'}:
            raise ValueError('视角设置仅允许指定 USB 端口和预览旋转')
        port, rotation = view['usb_path'], view['preview_rotation_cw']
        if not isinstance(port, str) or port not in available:
            raise ValueError('每个视角必须选择不同的已登记 USB 端口')
        if type(rotation) is not int or rotation not in _ROTATIONS:
            raise ValueError('预览旋转只能是 0、90、180、270 度')
        device = available.pop(port)
        for field in ('usb_path', 'serial', 'factory_serial'):
            c[field] = device[field]
        c['preview_rotation_cw'] = rotation
    return result


def modes_for(cfg):
    cameras = cfg.get('cameras', [])
    if any(c.get('identity_method') == 'uvc_port' or c.get('pixel_format') == 'MJPG' for c in cameras):
        if not all(c.get('identity_method') == 'uvc_port' and c.get('pixel_format') == 'MJPG'
                   for c in cameras):
            raise ValueError('混用不同采集格式的相机或相机配置不完整')
        return MJPEG_MODES
    return D435_MODES


def selected_mode(cfg):
    for name, mode in modes_for(cfg).items():
        if all(cfg[k] == mode[k] for k in ('width', 'height', 'fps')):
            return name
    raise ValueError('当前相机不支持所选的分辨率或帧率')


def mode_request(cfg,key,nonce):
    request = {'mode': selected_mode(cfg), 'protocol': 2}
    if modes_for(cfg) is MJPEG_MODES:
        request['pixel_format'] = 'MJPG'
        request['views'] = _registered_views(cfg['cameras'])
    body=json.dumps(request,separators=(',',':')).encode()
    if len(body) > 1024:
        raise ValueError('相机协商内容超过长度限制')
    return struct.pack('!I',len(body))+body+hmac.digest(key,b'video-mode'+nonce+body,'sha256')


def _unique_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('相机协商内容存在重复字段')
    return data


def verify_mode(body,signature,key,nonce,cfg=None):
    if not hmac.compare_digest(signature,hmac.digest(key,b'video-mode'+nonce+body,'sha256')):
        raise ValueError('相机模式请求校验失败')
    if not 1 <= len(body) <= 1024:
        raise ValueError('相机协商内容长度无效')
    data=json.loads(body, object_pairs_hook=_unique_keys)
    if not isinstance(data, dict) or set(data) - {'mode', 'protocol', 'pixel_format', 'views'}:
        raise ValueError('相机协商内容无效')
    fmt = data.get('pixel_format', 'YUYV')
    modes = MJPEG_MODES if fmt == 'MJPG' else D435_MODES
    if (data.get('protocol') != 2 or fmt not in ('MJPG', 'YUYV')
            or (cfg is not None and modes is not modes_for(cfg))
            or not isinstance(data.get('mode'), str) or data['mode'] not in modes):
        raise ValueError('不支持的相机模式或两端采集格式不一致')
    result = {k:v for k,v in modes[data['mode']].items() if k!='label'}
    # Older clients omit views and use the configuration registered on Cat.
    if 'views' in data:
        if modes is not MJPEG_MODES or cfg is None:
            raise ValueError('仅允许调整已登记的 DCXIN 相机视角')
        mapped = remap_views(cfg['cameras'], data['views'])
        if any(a['usb_path'] != b['usb_path'] or
               a['preview_rotation_cw'] != b.get('preview_rotation_cw', 0)
               for a, b in zip(mapped, cfg['cameras'])):
            result['cameras'] = mapped
    return result
