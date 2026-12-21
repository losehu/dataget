"""Desktop connection picker. Runs under the shared launcher lock, before teleop.py."""
import json
from pathlib import Path
import subprocess
import threading

from transport_profiles import arm_network, current_profile, PROFILES
from transport_switch import atomic_network, mount_profile
from wired_common import config, assert_wired

ROOT = Path(__file__).resolve().parent


def select_wifi_channel():
    path = Path.home()/'.cache/piper-live-archive/status.json'
    if path.exists():
        info = json.loads(path.read_text())
        if info.get('recording') or info.get('current'):
            raise RuntimeError('正在录制或归档，请完成后重试。')
    with (ROOT/'logs/channel.log').open('a') as log:
        result = subprocess.run(['sudo', '-n', '/usr/local/libexec/piper-app-channel'],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        raise RuntimeError('WiFi 信道应用或采集板重连失败，请重试或选择网线。')


def prepare(cfg, name, progress):
    from hardware import arm_locks
    old = config()
    target = arm_network(old, name)
    cfg = dict(cfg, connection_profile=name)
    with arm_locks(cfg):
        if name == 'wifi':
            progress('正在扫描信道、应用 WiFi 配置并等待 LubanCat 重连…')
            select_wifi_channel()
        progress('正在检查%s连接和采集目录…' % PROFILES[name]['label'])
        assert_wired(target)
        if old == target:
            from storage import require_storage
            try:
                require_storage(cfg)
                Path(cfg['data_root']).stat()
                return
            except (RuntimeError, OSError):
                pass
        atomic_network(target)
        try:
            mount_profile(name, cfg)
        except Exception:
            atomic_network(old)
            if current_profile(old) != name:
                mount_profile(current_profile(old), dict(cfg,connection_profile=current_profile(old)))
            raise


def main():
    import tkinter as tk
    from tkinter import ttk
    from queue import Queue, Empty
    cfg = json.loads((ROOT/'config.json').read_text())
    network = config()
    names = [n for n in PROFILES if n in network.get('paired_profiles', list(PROFILES))]
    win = tk.Tk()
    win.title('智能回零 · 选择连接')
    win.resizable(False,False)
    box = ttk.Frame(win,padding=22)
    box.pack()
    ttk.Label(box,text='选择与 LubanCat 的连接方式',font=('Sans',13,'bold')).pack(anchor='w')
    options = ttk.Frame(box)
    options.pack(fill='x',pady=14)
    choice = tk.StringVar(value=current_profile(network))
    status = tk.StringVar(value='WiFi 将先自动选频并重连，网线连接跳过选频。')
    buttons = []
    for name in names:
        rb = ttk.Radiobutton(options,text=PROFILES[name]['label'],variable=choice,value=name)
        rb.pack(side='left',padx=(0,32))
        buttons.append(rb)
    ttk.Label(box,textvariable=status,width=56,wraplength=455,justify='left').pack(anchor='w',pady=6)
    queue = Queue()
    busy = done = False

    def poll():
        nonlocal busy,done
        try:
            kind,msg = queue.get_nowait()
        except Empty:
            win.after(80,poll)
            return
        if kind == 'ok':
            done = True
            win.destroy()
            return
        status.set(msg)
        if kind == 'error':
            busy = False
            for button in buttons:
                button.configure(state='normal')
        else:
            win.after(50,poll)

    def connect():
        nonlocal busy
        if busy:
            return
        name = choice.get()
        busy = True
        for button in buttons:
            button.configure(state='disabled')

        def run():
            try:
                prepare(cfg,name,lambda msg:queue.put(('status',msg)))
            except Exception as exc:
                print('连接失败',name,str(exc),flush=True)
                queue.put(('error',str(exc)[:125]))
            else:
                queue.put(('ok',name))

        threading.Thread(target=run,daemon=True).start()
        win.after(50,poll)

    start = ttk.Button(box,text='连接并打开采集窗口',command=connect)
    start.pack(anchor='e',pady=(10,0))
    buttons.append(start)
    win.protocol('WM_DELETE_WINDOW',lambda: None if busy else win.destroy())
    win.mainloop()
    return 0 if done else 1


if __name__ == '__main__':
    raise SystemExit(main())
