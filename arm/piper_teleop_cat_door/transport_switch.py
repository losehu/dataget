"""Idle-only transaction for CAN, camera stream and LubanCat disk, with rollback."""
import json
from pathlib import Path
import subprocess
import time

from transport_profiles import ROOT, PROFILES, arm_network, current_profile, label


def atomic_network(cfg):
    from collector_support import write_config
    write_config(ROOT/'network.json', cfg)


def mount_profile(name, cfg):
    from storage import require_storage
    subprocess.run(['sudo','-n','/usr/local/sbin/piper-cat-storage-transport',name],
                   capture_output=True,text=True,check=True,timeout=18)
    deadline=time.monotonic()+8
    while True:
        try:
            require_storage(cfg)
            # Also catch an SSHFS mount with a dead connection.
            Path(cfg['data_root']).stat()
            return
        except (RuntimeError,OSError):
            if time.monotonic()>deadline:
                raise
            time.sleep(.1)


def wait_cameras(cameras, cancelled):
    from camera_usb import require_usb3
    deadline=time.monotonic()+12
    while True:
        if cancelled():
            raise RuntimeError('连接切换已取消')
        try:
            frames=cameras.latest()
            require_usb3(frames,cameras.cfg)
            cameras.require_capture_ready()
            return
        except RuntimeError:
            if cameras.errors or time.monotonic()>deadline:
                raise
            time.sleep(.05)


def reopen(cfg, cancelled):
    from hardware import CanReader, Cameras, check_interfaces
    from library import Library
    from wired_client import reset_link
    follower=cameras=library=None
    try:
        check_interfaces(cfg)  # Identity/health only, never firmware/motion commands.
        if cancelled():
            raise RuntimeError('连接切换已取消')
        follower=CanReader(cfg['follower'])
        cameras=Cameras(cfg)
        wait_cameras(cameras,cancelled)
        if cfg.get('record_on_nvidia'):
            from board_catalog import BoardCatalog
            library=BoardCatalog(cfg['data_root'],lambda: cameras)
            library.rpc('summary',pending=True)
        else:
            library=Library(cfg['data_root'], write_behind=True)
        return dict(follower=follower,cameras=cameras,library=library)
    except Exception:
        for resource in (cameras,follower,library):
            if resource is not None:
                resource.close()
        reset_link()
        raise


def switch_idle(app, requested):
    from hardware import arm_locks
    from wired_common import assert_wired, config
    from wired_client import reset_link
    old=config()
    previous=current_profile(old)
    target=arm_network(old,requested)
    # Check physical identity, USB/ethernet negotiated speed and direct route
    # before interrupting a working preview or data mount.
    assert_wired(target)
    with arm_locks(app.cfg):
        if app.setup_cancelled.is_set():
            raise RuntimeError('连接切换已取消')
        for name in ('cameras','follower','library'):
            resource=getattr(app,name,None)
            if resource is not None:
                try:resource.close()
                except OSError:pass  # Stale SSHFS descriptors still need detaching.
                finally:setattr(app,name,None)
        reset_link()
        try:
            atomic_network(target)
            mount_profile(requested,app.cfg)
            resources=reopen(app.cfg,app.setup_cancelled.is_set)
            return dict(profile=requested,resources=resources,error=None)
        except Exception as failure:
            reset_link()
            atomic_network(old)
            try:
                mount_profile(previous,app.cfg)
                resources=reopen(app.cfg,lambda:False)
                return dict(profile=previous,resources=resources,error=str(failure))
            except Exception as rollback:
                raise RuntimeError('切换失败：%s；原连接恢复失败：%s。保持停止，请重新选择连接。' % (failure,rollback)) from failure


def ensure_startup_connection(cfg, force_dialog=False):
    """If the saved cable is absent, allow choosing the other link before App."""
    from wired_common import config, assert_wired
    from storage import require_storage
    try:
        assert_wired(config())
        require_storage(cfg)
        Path(cfg['data_root']).stat()
        from wired_client import get_link
        get_link().require_ready(4 if cfg.get('use_motion_process') is True else 1)
        if not force_dialog:
            return
    except (OSError,RuntimeError):
        from wired_client import reset_link
        reset_link()
    import tkinter as tk
    from tkinter import ttk
    window=tk.Tk();window.title('选择采集连接');window.geometry('520x200')
    choice=tk.StringVar(value=label())
    status=tk.StringVar(value='选择 ARM 与 LubanCat 的连接方式；打开后保持未跟随。')
    tk.Label(window,textvariable=status,wraplength=480,justify='left').pack(padx=20,pady=14)
    selector=ttk.Combobox(window,textvariable=choice,state='readonly',values=[p['label'] for p in PROFILES.values()],width=28)
    selector.pack(padx=20,pady=5)
    result={'ok':False,'busy':False}
    window.protocol('WM_DELETE_WINDOW',lambda: status.set('正在检查，请等待完成后关闭。') if result['busy'] else window.destroy())
    def connect():
        import threading
        name=next(n for n,p in PROFILES.items() if p['label']==choice.get())
        result['busy']=True
        selector.configure(state='disabled');button.configure(state='disabled')
        status.set('正在检查连接并挂载 LubanCat 保存目录…')
        def worker():
            error=None;old=config()
            try:
                from hardware import arm_locks
                with arm_locks(cfg):
                    target=arm_network(old,name);assert_wired(target)
                    atomic_network(target)
                    try:
                        mount_profile(name,cfg)
                        from hardware import check_interfaces
                        from wired_client import reset_link
                        reset_link();check_interfaces(cfg)
                    except Exception:
                        from wired_client import reset_link
                        reset_link()
                        atomic_network(old)
                        mount_profile(current_profile(old),cfg)
                        raise
            except Exception as caught:error=str(caught)
            def complete():
                result['busy']=False
                if error:
                    status.set(error);selector.configure(state='readonly');button.configure(state='normal')
                else:result['ok']=True;window.destroy()
            window.after(0,complete)
        threading.Thread(target=worker,daemon=True).start()
    button=ttk.Button(window,text='连接并打开采集窗口',command=connect);button.pack(pady=12)
    window.mainloop()
    if not result['ok']:
        raise RuntimeError('未选择可用连接，采集未启动')
