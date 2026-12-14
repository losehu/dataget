"""Explicit camera identity independent of UI position and list ordering."""
import copy
import json
from pathlib import Path

ROLE_DEFAULTS = {
    'cam0': {'role': 'wrist', 'label': '腕部相机', 'display_order': 1,
             'preview_rotation_cw': 0},
    'cam1': {'role': 'top_left', 'label': 'top left', 'display_order': 0,
             'preview_rotation_cw': 0},
    'cam2': {'role': 'top_right', 'label': 'top right', 'display_order': 2,
             'preview_rotation_cw': 90},
}


def assign_requested_roles(cfg):
    """Used only for the explicit configuration migration requested by the user."""
    result = copy.deepcopy(cfg)
    for camera in result['cameras']:
        camera.update(ROLE_DEFAULTS[camera['name']])
        camera['stored_rotation_cw'] = 0
    return result


def camera_manifest(cfg):
    identities = {}
    roles = set()
    bound_ports = set()
    for index, camera in enumerate(cfg['cameras']):
        name = camera['name']
        if name in identities:
            raise ValueError('Duplicate camera ID: '+name)
        role = camera.get('role', 'unspecified')
        if role != 'unspecified' and role in roles:
            raise ValueError('Duplicate camera role: '+role)
        roles.add(role)
        preview = int(camera.get('preview_rotation_cw', 0))
        if preview not in (0, 90, 180, 270):
            raise ValueError('Camera preview rotation must be a multiple of 90 degrees')
        if int(camera.get('stored_rotation_cw', 0)) != 0:
            raise ValueError('This recorder stores sensor-native images')
        identities[name] = {'camera_id': name, 'role': role,
            'label': camera.get('label', name), 'serial': camera['serial'],
            'usb_path': camera.get('usb_path', ''),
            'identity_method': camera.get('identity_method', 'device_serial'),
            'display_order': int(camera.get('display_order', index)),
            'preview_rotation_cw': preview, 'stored_rotation_cw': 0,
            'stored_orientation': 'sensor_native',
            'hdf5_key': 'observations/images/'+name,
            'lerobot_key': 'observation.images.'+name}
        if camera.get('identity_method') == 'uvc_port':
            port = camera.get('usb_path')
            if not port or port in bound_ports:
                raise ValueError('Missing or duplicate camera port: ' + str(port))
            bound_ports.add(port)
            # The firmware reports the same descriptor serial on every module.
            # The synthetic ID is a port binding, never an optical calibration.
            if camera.get('pixel_format') != 'MJPG' or camera.get('rgb_profiles'):
                raise ValueError('Invalid MJPEG camera format or stale RGB calibration')
            identities[name].update(usb_vid=camera['usb_vid'], usb_pid=camera['usb_pid'],
                                    pixel_format='MJPG')
        elif camera.get('factory_serial'):
            identities[name]['factory_serial']=camera['factory_serial']
        if camera.get('rgb_profiles'):
            identities[name]['rgb_profiles_json']=json.dumps(camera['rgb_profiles'],sort_keys=True)
    return {'schema': 'piper_camera_roles_v1', 'cameras': identities,
            'display_order': sorted(identities, key=lambda name: identities[name]['display_order'])}


def display_cameras(cfg):
    manifest = camera_manifest(cfg)
    by_id = {camera['name']: camera for camera in cfg['cameras']}
    return [by_id[name] for name in manifest['display_order']]


def stored_image_attributes(camera):
    manifest = camera_manifest({'cameras': [camera]})
    return {key: value for key, value in manifest['cameras'][camera['name']].items()
            if key not in ('hdf5_key', 'lerobot_key', 'display_order')}


def write_export_camera_manifest(meta_folder, cfg):
    manifest=camera_manifest(cfg)
    path=Path(meta_folder)/'camera_roles.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    return manifest


def validate_recorded_camera_manifest(recording, cfg):
    expected=camera_manifest(cfg)
    encoded=recording.attrs.get('camera_roles_json')
    if encoded is None:
        return expected  # Legacy recordings retain their unspecified roles.
    if json.loads(encoded)!=expected:
        raise ValueError('Recorded camera identities/roles disagree with recording configuration')
    for camera in cfg['cameras']:
        dataset=recording['observations/images/'+camera['name']]
        for key,value in stored_image_attributes(camera).items():
            if key not in dataset.attrs or dataset.attrs[key]!=value:
                raise ValueError('Recorded camera role/identity mismatch: '+camera['name']+'/'+key)
    return expected
