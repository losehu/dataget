"""Copy into the OpenPI/Kai0 training environment for a custom 7D Piper config.

The recorder stores absolute joint targets (radians), plus gripper width (meters).
Use ModelTransformFactory to resize images to 224x224 and pad state/actions.
Do not apply ALOHA-specific motor, gripper or 14D transforms to these 7D data.
"""
import dataclasses
import numpy as np
from openpi import transforms


def rgb(image):
    value = np.asarray(image)
    if value.ndim != 3:
        raise ValueError('Expected an HWC or CHW RGB image')
    if value.shape[0] == 3:
        value = value.transpose(1, 2, 0)
    if np.issubdtype(value.dtype, np.floating):
        value = np.rint(np.clip(value, 0, 1) * 255).astype(np.uint8)
    return value


@dataclasses.dataclass(frozen=True)
class PiperInputs(transforms.DataTransformFn):
    def __call__(self, data):
        wrist, top_left = rgb(data['cam0']), rgb(data['cam1'])
        top_right = rgb(data['cam2']) if 'cam2' in data else np.zeros_like(top_left)
        output = {'state': data['state'],
                  'image': {'base_0_rgb': top_left, 'left_wrist_0_rgb': wrist, 'right_wrist_0_rgb': top_right},
                  'image_mask': {'base_0_rgb': np.True_, 'left_wrist_0_rgb': np.True_, 'right_wrist_0_rgb': np.bool_('cam2' in data)}}
        for key in ('actions', 'prompt'):
            if key in data:
                output[key] = data[key]
        return output


@dataclasses.dataclass(frozen=True)
class PiperOutputs(transforms.DataTransformFn):
    def __call__(self, data):
        return {'actions': np.asarray(data['actions'])[..., :7]}
