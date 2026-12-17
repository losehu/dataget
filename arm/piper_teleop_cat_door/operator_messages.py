"""Translate device errors at the display boundary. Preserve raw evidence in logs."""
import re


ROLES = {'wrist': '腕部相机', 'top_left': '左上相机', 'top_right': '右上相机'}
ARMS = {'can0': '主臂', 'netcan0': '从臂', 'can1': '从臂'}
ARM_ID = re.compile(r'(?<![a-zA-Z0-9_])(netcan0|can0|can1)(?![a-zA-Z0-9_])')


def camera_label(camera):
    return ROLES.get(camera.get('role')) or camera.get('label') or camera['name']


def device_names(text, cfg):
    text = ARM_ID.sub(lambda m: ARMS[m[1]], text)
    cameras = {c['name']: camera_label(c) for c in cfg.get('cameras', ())}
    for name, label in cameras.items():
        text = text.replace(f'{label}（{name}，USB ', f'{label}（USB ')
    return re.sub(r'(?<![a-zA-Z0-9_])cam[0-9]+(?![a-zA-Z0-9_])',
                  lambda m: cameras.get(m[0], m[0]), text)


def _missing(ids):
    groups = []
    if 0x2A1 in ids:
        groups.append('整臂状态')
    joints = [i - 0x260 for i in sorted(ids) if 0x261 <= i <= 0x266]
    if joints:
        groups.append('全部关节驱动状态' if len(joints) == 6 else
                      '第' + '、'.join(map(str, joints)) + '关节驱动状态')
    if ids.intersection((0x2A5, 0x2A6, 0x2A7)):
        groups.append('关节角度')
    if 0x2A8 in ids:
        groups.append('夹爪状态')
    return '、'.join(groups) or '机械臂反馈'


def explain(error, cfg):
    text = str(error).strip() or type(error).__name__
    for prefix in ('LubanCat 相机采集端异常：', 'LubanCat 本地相机异常：'):
        text = text.removeprefix(prefix)
    if '相机（cam' in text and '，USB ' in text:
        return device_names(text, cfg)
    arm = ARM_ID.search(text)
    if arm:
        label = ARMS[arm[1]]
        if '报文缺失/超时' in text:
            ids = {int(x, 16) for x in re.findall(r'0x[0-9a-fA-F]+', text)}
            return f'{label}反馈超时，未及时收到{_missing(ids)}。请检查{label}供电和通信线。'
        if '启动反馈 2 秒内未连续稳定' in text:
            return f'{label}回位时，2 秒内未收到连续稳定的关节角度。请检查{label}连接。'
        if '发送无应答' in text or '未回复固件' in text:
            return f'{label}没有回应。请检查{label}供电、通信线和 USB 转接器。'
        if 'CAN 错误帧' in text or 'CAN 总线处于异常' in text:
            return f'{label}通信异常。请检查{label}的通信线和供电。'
        if '保护/故障' in text:
            return f'{label}报告保护或故障，请先检查{label}和夹爪。' + text.split('保护/故障', 1)[1].lstrip(': ')
    cameras = cfg.get('cameras', ())
    named = [c for c in cameras if re.search(r'(?<![a-zA-Z0-9_])' + re.escape(c['name']) + r'(?!\d)', text)]
    if named:
        labels = '、'.join(camera_label(c) for c in named)
        if 'before the next frame' in text or 'Capture process exited' in text:
            return labels + '的采集进程已退出，请检查相机和 USB 线。'
        if '未及时刷新' in text or '采集心跳超时' in text:
            readings = text.split('：')[-1]
            return '画面更新超时，' + device_names(readings, cfg) + '。请检查相机连接。'
    if '视频连接断开' in text or '记录控制连接尚未就绪' in text:
        return '主机与采集板之间的视频连接已断开，尚未确定是哪台相机或网络出了问题。'
    if '本地采集状态未就绪' in text:
        return '采集板还没有返回相机状态，请等画面和通信恢复。'
    if '本地相机尚未就绪或采集超时' in text:
        return '相机画面未及时更新，请检查相机连接。'
    return device_names(text, cfg)
