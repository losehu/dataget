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


CAMERA_FAULT = re.compile(r'相机采集端异常|相机状态未及时刷新|LubanCat 本地相机|相机（cam\d')


def camera_fault(reason):
    """A dropped camera says nothing about the leader arm. Lock reports from the
    board repeat the same camera text; anything naming the leader is excluded."""
    text = str(reason or '')
    return bool(CAMERA_FAULT.search(text)) and 'can0' not in text and '主臂' not in text


def operator_choice(reason):
    text = str(reason or '')
    return text == '操作员停止' or text.startswith('操作员取消')


# First match wins. (pattern, title, what to check); {arm} is the arm named in the reason.
GUIDES = (
    (r'^操作员停止$', '已按 Esc 停止', None),
    (r'^操作员取消', '已取消回位', None),
    (r'规划失败', '从臂找不到安全的回位路线', '把从臂手动抬离地面、车体和篮子'),
    (r'规划超时|规划进程', '回位路线没算出来', '把从臂手动抬到空旷位置'),
    (r'确认超时，从臂|确认超时，机械臂|轨迹确认超时', '回位路线没有及时确认', '不用检查设备，弹出确认窗口后尽快点绿色按钮'),
    (r'偏离确认起点|确认期间一直被移动', '从臂在确认时被移动了', '托稳从臂，确认前后不要晃动'),
    (r'USB|序列号|身份不匹配|no interface|必须已启用|接收线程已退出|接收接口', '{arm}的 USB 转接器没接好', '拔插{arm}的 USB 转接器，确认没有接错口'),
    (r'CAN 错误帧|CAN 总线|发送无应答|未回复固件|在线查询|通信检查失败|报文缺失|报文持续缺失|CAN 仍不稳定',
     '{arm}通信断了', '查{arm}的 CAN 线两头和供电，插紧后别让线受力'),
    (r'末段 MOVE J|轨迹结束后未满足', '从臂没有准确到位', '看从臂手腕和夹爪有没有夹着东西、碰到东西或被线拽住'),
    (r'轨迹跟踪异常|指令范围|目标明显超前|无进展|已回位后位置偏离|超过 90 秒', '{arm}可能碰到东西或被卡住', '清开{arm}周围，看关节和线有没有被挡住'),
    (r'驱动仍使能|准备 3 秒超时|设置安装方向后|在回位前仍使能|意外使能', '机械臂还没准备好', '托稳两臂等几秒，这次通常不用检查设备'),
    (r'恢复拖动|切换后|示教模式|接管|当前姿态', '主臂没有切换成功', '查主臂供电和 CAN 线，切换时不要用力拽主臂'),
    (r'夹爪', '主夹爪读数异常', '把主夹爪完全闭合再松开，查夹爪的线'),
    (r'保护/故障|使能丢失|模式改变|模式意外改变|未确认使能', '{arm}报告故障', '看{arm}有没有卡住或过热；反复出现就托住它，断电重启这只臂'),
    (r'急停指令', '收到急停信号', '确认现场安全，并查是谁发出的急停'),
    (r'已有校准|已有控制指令', '机械臂正被别的程序占用', '关掉正在使用机械臂的其他程序'),
    (r'看门狗：(父进程|控制循环|采集界面)|控制循环延迟|未及时处理|未及时读取|采集窗口进程', '电脑卡顿，已保护停止', '关掉占用电脑的其他程序；反复出现就重启采集程序'),
    (r'控制进程', '采集程序需要重开', '关闭采集窗口，再从桌面图标打开'),
    (r'WiFi|链路|连接|校时|时钟|采集状态|心跳|LubanCat 未|网络|超时', '采集板连接断了', '查采集板电源和网络；用 WiFi 时靠近一点，或改接网线'),
    (r'保存|记录失败|存储|空间', '录像没有正常保存', '点右下角“详情”看剩余空间，再点“待审”核对这一条'),
)
ACTIVE_ARM = re.compile(r'(?<![a-zA-Z0-9_])(netcan0|can0|can1)(?![a-zA-Z0-9_])|(主臂)|(从臂)')


def stop_guide(error, cfg, leader_resting=False, blocker=None, restored=False):
    """What the banner says: title, what to check, next step, original detail.

    blocker: what still keeps the start button off. restored: the devices came back.
    """
    raw = str(error or '').strip()
    found = ACTIVE_ARM.search(raw)
    arm = '机械臂' if not found else ARMS[found[1]] if found[1] else found[0]
    if arm == '机械臂' and 'CAN 总线错误帧' in raw:
        arm = '从臂'   # the board only watches the follower bus
    choice = operator_choice(raw)
    if camera_fault(raw):
        shown = explain(raw, cfg)
        labels = [label for label in ROLES.values() if label in shown]
        name = '、'.join(labels) or '相机'
        title, check = name + '掉线', '重新插紧%s的 USB 线两头，确认手臂转动时不会扯到线' % name
    else:
        title, check = next(((t, c) for pattern, t, c in GUIDES if re.search(pattern, raw)),
                            ('已保护停止', '点右下角“详情”看完整原因，查两臂供电和连接线'))
        title = title.format(arm=arm)
        check = check and check.format(arm=arm)
    support = ('主臂没有断电，仍可拖动。托住从臂，' if leader_resting else '托住两臂（主臂会先短暂失力），')
    ready = '等三路画面恢复（会自动重连）。' if camera_fault(raw) else ''
    if choice:
        check = ('从臂已急停，会缓慢下沉，请托住' if leader_resting else '两臂已急停，会缓慢下沉，请托住')
    check = check if choice else '先做：' + check
    step = '下一步：' + ready + support + '再点左下角绿色启动按钮'
    restored = bool(restored and not blocker)
    if blocker:
        step = '现在还不能回位：' + blocker
    elif restored:
        if not choice:
            title, check = '设备已重新连上，可以回位', '上次停止：' + title
        step = '下一步：' + support + '再点左下角绿色启动按钮'
    return dict(title=title, check=check, operator=choice, restored=restored, next=step,
                detail='' if choice else '原始原因：' + device_names(raw, cfg))
