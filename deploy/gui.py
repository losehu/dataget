"""ARM desktop wizard. Tk owns all widgets; SSH, compiling and probing run on workers."""
import argparse
import base64
import io
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from PIL import Image, ImageTk

from . import cameras, devices, session, joystick, layout, preempt

BG, PANEL, FIELD = '#0d1726', '#182739', '#24384d'
TEXT, SUB, GOOD, BLUE = '#f1f6fa', '#abc0d4', '#60e6be', '#3065dc'
FONT = 'Noto Sans CJK SC'
MODES = ('完整安装', '仅补齐手柄、实时内核和对时', '仅重新分配相机', '仅升级采集并添加链路')
AP80 = '主机开热点 · 5 GHz / 80 MHz'
WIRELESS = {'不添加 WiFi':'', '使用主机当前 WiFi':'lan', AP80:'ap',
            '主机开热点 · 2.4 GHz 兼容（易受干扰）':'ap',
            '主机开热点 · 同卡并发（不建议长时间采集）':'concurrent'}
LINKS = {'USB RNDIS':'usb_rndis', '千兆网线':'ethernet'}
VIEWS = ('腕部相机','左上视角','右上视角')
UNUSED_VIEW = '不使用此视角'
RESAMPLE = getattr(Image,'Resampling', Image).LANCZOS


def label(parent, text='', size=10, color=TEXT, bold=False, **kwargs):
    return tk.Label(parent,text=text,fg=color,bg=parent.cget('bg'),anchor='w',
                    font=(FONT,size,'bold' if bold else 'normal'),**kwargs)


def button(parent, text, command, primary=False):
    return tk.Button(parent,text=text,command=command,fg='white',bg=BLUE if primary else FIELD,
                     font=(FONT,10,'bold'),relief='flat',bd=0,cursor='hand2',padx=16,pady=9,
                     disabledforeground='#8090a3',activebackground='#4474c0',activeforeground='white')


def choice(parent, var, options, width=22):
    return ttk.Combobox(parent,textvariable=var,values=options,state='readonly',width=width,
                        font=(FONT,10))


def options_for(rows, kind):
    return {f"{d['name']}   ·   {d['serial']}":d['serial'] for d in rows if d.get('serial')}


def saved_choice(mapping, serial):
    if serial:
        return next((k for k,v in mapping.items() if v==serial),'')
    return next(iter(mapping)) if len(mapping)==1 else ''


class Wizard:
    def __init__(self, root, options):
        self.root = root
        root.title('PiPER  ·  双端部署助手')
        root.configure(bg=BG)
        w, h = min(1120,root.winfo_screenwidth()-30), min(822,root.winfo_screenheight()-75)
        root.geometry(f'{w}x{h}+{(root.winfo_screenwidth()-w)//2}+28')
        root.minsize(min(w,900),min(h,610))
        self.events = queue.Queue()
        self.busy = False
        self.job = None
        self.frames = {}
        self.choices = {}
        self.view_cards = []
        self.previous = session.previous()
        self.link=tk.StringVar(value='千兆网线' if self.previous.get('connection_profile')=='ethernet' else 'USB RNDIS')
        self.lan_host=tk.StringVar(value=devices.LAN_IP['cat'])
        self.wifi_mode=tk.StringVar(value=next(iter(WIRELESS)))
        self.wifi_fields={k:tk.StringVar() for k in ('wifi_arm','wifi_cat','wifi_ssid','wifi_password')}
        self.wifi_reuse=tk.BooleanVar(value=False)
        self.add_usb=tk.BooleanVar(value=False)
        self.vars = {k:tk.StringVar(value=v) for k,v in dict(
            host=session.USB,direct='',cat_user='cat',cat_password='',arm_password='',cat_sudo='',
            ethernet_interface=self.previous.get('ethernet_interface') or '',
            vendor=options.vendor,offline_dir=options.offline_dir,usb='').items()}
        self.rebind=tk.BooleanVar(value=options.rebind)
        self.base=tk.BooleanVar(value=self.previous['base'])
        self.mode=tk.StringVar(value=MODES[2] if options.rebind else MODES[int(bool(getattr(options,'supplement',False)))])
        home=Path.home()
        self.has_feed=any(p.is_file() for p in (home/joystick.MANAGED/'ssh_config',home/'.ssh/config-x1w-base'))
        self.pair=tk.BooleanVar(value=not self.has_feed)
        self.pair_confirmed=False
        stored=layout.json_at(home/joystick.MANAGED/'connection.json')
        for name,value in [('ipc_host',joystick.DEFAULT_HOST),('ipc_user','galileo'),
                           ('ipc_cidr',joystick.DEFAULT_CIDR),('ipc_interface',''),('ipc_password','')]:
            self.vars[name]=tk.StringVar(value=stored.get(name,value) if name!='ipc_password' else '')
        self.status=tk.StringVar(value='等待连接')
        self.log_text=tk.StringVar(value='接好采集链路、两端的 USB-CAN 和两至三台 DCXIN 或三台 D435i。')
        self.top=tk.Frame(root,bg=BG)
        self.top.pack(fill='x',padx=24,pady=(13,8))
        label(self.top,'PiPER',19,GOOD,True).pack(side='left')
        label(self.top,'双端部署助手',15,TEXT,True).pack(side='left',padx=16)
        self.step_label=label(self.top,'',10,SUB)
        self.step_label.pack(side='right')
        footer=tk.Frame(root,bg=BG)
        footer.pack(side='bottom',fill='x',padx=24,pady=(5,16))
        self.action=button(footer,'',self.advance,True)
        self.action.pack(side='right')
        self.back=button(footer,'',self.reset)
        self.back.pack(side='right',padx=10)
        label(footer,textvariable=self.status,color=GOOD,bold=True).pack(side='left')
        self.bar=ttk.Progressbar(footer,mode='indeterminate',length=110)
        self.output=label(root,textvariable=self.log_text,size=9,color=SUB,justify='left',height=2)
        self.output.pack(side='bottom',fill='x',padx=24)
        self.output.bind('<Configure>',lambda e:self.output.configure(wraplength=e.width-4))
        self.body=tk.Frame(root,bg=PANEL)
        self.body.pack(expand=True,fill='both',padx=24,pady=6)
        self.show_login()
        root.after(1200,self.watch_links)
        root.protocol('WM_DELETE_WINDOW',self.quit)
        root.after(50,self.pump)

    def page(self,n,title,next_text,back_text):
        self.step=n
        self.view_cards=[]
        self.step_label.config(text='   /   '.join(
            ('● ' if n==i else '')+t for i,t in enumerate(('设备连接','识别与预览','安装完成'))))
        for widget in self.body.winfo_children():
            widget.destroy()
        self.action.config(text=next_text)
        self.back.config(text=back_text)
        label(self.body,title,14,TEXT,True).pack(fill='x',padx=20,pady=(14,8))

    def row(self):
        row=tk.Frame(self.body,bg=PANEL)
        row.pack(fill='x',padx=20,pady=4)
        return row

    def field(self,row,name,key,password=False):
        label(row,name,10,SUB,width=15).pack(side='left')
        entry=tk.Entry(row,textvariable=self.vars[key],font=(FONT,10),show='●' if password else '',
                       fg=TEXT,bg=FIELD,insertbackground=TEXT,relief='flat',width=17)
        entry.pack(side='left',expand=True,fill='x',ipady=5,padx=(0,12))
        return entry

    def check(self,row,text,var):
        tk.Checkbutton(row,text=text,variable=var,fg=TEXT,bg=PANEL,selectcolor=FIELD,
                       activebackground=PANEL,activeforeground=TEXT,font=(FONT,10)).pack(side='left',padx=(0,12))

    def browse(self,key):
        selected=filedialog.askdirectory(parent=self.root)
        if selected:
            self.vars[key].set(selected)

    def show_login(self):
        self.page(0,'01    连接 ARM 与 LubanCat','连接并准备环境','回退上次部署')
        self.status.set('尚未更改配置')
        row=self.row()
        label(row,'初始有线连接',10,SUB,width=15).pack(side='left')
        self.link_box=choice(row,self.link,list(LINKS),16)
        self.link_box.pack(side='left')
        self.link_box.bind('<<ComboboxSelected>>',lambda e:self.set_link())
        self.extra_button=button(row,'添加 WiFi / USB',self.link_settings)
        self.extra_button.pack(side='right',padx=4)
        self.link_hint=label(row,'',9,SUB)
        self.link_hint.pack(side='left',padx=12)
        for a,b in [(('Cat 地址','host'), ('Cat 用户','cat_user')),
                    (('Cat 登录密码','cat_password',True),('Cat sudo 密码','cat_sudo',True))]:
            row=self.row()
            entry=self.field(row,*a)
            if a[1]=='host':
                self.host_entry=entry
            self.field(row,*b)
        row=self.row()
        self.field(row,'ARM sudo 密码','arm_password',True)
        self.lan_label=label(row,'临时管理网口',10,SUB,width=15)
        self.lan_label.pack(side='left')
        self.lan_box=choice(row,self.vars['direct'],[''],18)
        self.lan_box.pack(side='left')
        self.lan_box.bind('<<ComboboxSelected>>',lambda e:self.show_lan_rate())
        self.lan_rate=label(row,'',10,SUB,True,width=18)
        self.lan_rate.pack(side='left',padx=8)
        row=self.row()
        label(row,'USB 网口',10,SUB,width=15).pack(side='left')
        self.usb_box=choice(row,self.vars['usb'],[],36)
        self.usb_box.pack(side='left',expand=True,fill='x',padx=(0,10))
        self.usb_rate=label(row,'',10,SUB,True,width=19)
        self.usb_rate.pack(side='left')
        self.usb_box.bind('<<ComboboxSelected>>',lambda e:self.show_rate())
        self.refresh=button(row,'重新搜索',self.probe)
        self.refresh.pack(side='right')
        for title,key in [('离线包目录','offline_dir'),('厂商 deb 目录','vendor')]:
            row=self.row()
            self.field(row,title,key)
            button(row,'选择目录',lambda k=key:self.browse(k)).pack(side='right')
        label(self.body,'离线包留空时由 ARM 联网下载，Cat 无需公网。首次部署会安装软件包并编译驱动。',
              9,SUB).pack(fill='x',padx=20,pady=5)
        row=self.row()
        label(row,'部署内容',10,SUB,width=15).pack(side='left')
        mode=choice(row,self.mode,MODES,26)
        mode.pack(side='left',padx=(0,10))
        mode.bind('<<ComboboxSelected>>',lambda e:self.set_mode())
        self.check(row,'采集底盘手柄指令',self.base)
        button(row,'工控机设置',self.ipc_settings).pack(side='right')
        self.set_mode()
        row=self.row()
        button(row,'查看部署日志',self.display_log).pack(side='left')
        button(row,'制作离线包',self.bundle).pack(side='left',padx=8)
        button(row,'实时内核状态',self.kernel_info).pack(side='left')
        self.set_link()

    def set_link(self):
        lan=LINKS[self.link.get()]=='ethernet'
        self.link_hint.config(text='使用直连 Cat 的专用千兆网口，可另配无线和 USB。' if lan else
                              'RNDIS 需要 USB 3，可另配无线。')
        self.host_entry.config(state='disabled' if lan else 'normal',disabledbackground=BG,
                               disabledforeground=SUB,textvariable=self.lan_host if lan else self.vars['host'])
        self.lan_label.config(text='采集网口' if lan else '临时管理网口')
        self.lan_box.config(textvariable=self.vars['ethernet_interface' if lan else 'direct'])
        self.usb_box.config(state='disabled' if lan else 'readonly')
        self.probe()

    def set_mode(self):
        self.rebind.set(self.mode.get()==MODES[2])
        if self.step==0:
            self.action.configure(text=('连接并准备环境','应用增补配置','连接并预览','升级并配对链路')[MODES.index(self.mode.get())])
            self.extra_button.configure(state='normal' if self.mode.get() in (MODES[0],MODES[3]) else 'disabled')

    def link_settings(self):
        if self.busy:
            return
        box=tk.Toplevel(self.root,bg=PANEL)
        box.title('采集链路 · 保留初始有线连接')
        box.transient(self.root)
        box.grab_set()
        def row():
            r=tk.Frame(box,bg=PANEL)
            r.pack(fill='x',padx=20,pady=6)
            return r
        label(row(),'WiFi 与 USB RNDIS',14,GOOD,True).pack(side='left')
        mode=tk.StringVar(value=self.wifi_mode.get())
        use=tk.BooleanVar(value=self.wifi_reuse.get())
        add=tk.BooleanVar(value=self.add_usb.get())
        values={k:tk.StringVar(value=v.get()) for k,v in self.wifi_fields.items()}
        r=row()
        label(r,'无线方式',color=SUB,width=18).pack(side='left')
        dropdown=choice(r,mode,list(WIRELESS),32)
        dropdown.pack(side='left')
        label(row(),'独立热点使用空闲网卡。80 MHz 使用 149 信道，归档上限 5 MB/s。\n长时间采集请用独立 5 GHz 网卡；2.4 GHz 拥挤易丢包，同卡并发在主机扫描/漫游时会周期性卡顿。\n留空时自动选唯一网卡，按主机生成固定热点名，随机生成热点密码。',
              9,SUB,justify='left').pack(anchor='w')
        entries={}
        for k,title in [('wifi_arm','主机无线网卡'),('wifi_cat','Cat 无线网卡'),('wifi_ssid','自建热点名称'),('wifi_password','WiFi 密码')]:
            r=row()
            label(r,title,color=SUB,width=18).pack(side='left')
            entry=tk.Entry(r,textvariable=values[k],width=32,font=(FONT,10),relief='flat',
                           fg=TEXT,bg=FIELD,insertbackground=TEXT,show='●' if k=='wifi_password' else '')
            entry.pack(side='left',ipady=4)
            entries[k]=entry
        self.check(row(),'允许将主机当前 WiFi 的配对信息用于这台 Cat',use)
        if LINKS[self.link.get()]=='ethernet':
            self.check(row(),'同时配对已插入的 USB 3 RNDIS 数据线',add)
        def refresh(*args):
            radio=WIRELESS[mode.get()]
            for k,entry in entries.items():
                enable=radio and (k!='wifi_ssid' or radio in ('ap','concurrent')) and not (k=='wifi_password' and radio=='lan' and use.get())
                entry.config(state='normal' if enable else 'disabled')
        def save():
            radio=WIRELESS[mode.get()]
            if radio=='lan' and not use.get() and not values['wifi_password'].get():
                messagebox.showwarning('无线配对','请输入密码，或勾选复用当前网络。',parent=box)
                return
            self.wifi_mode.set(mode.get())
            self.wifi_reuse.set(use.get() and radio=='lan')
            self.add_usb.set(add.get() and LINKS[self.link.get()]=='ethernet')
            for k,v in values.items():
                self.wifi_fields[k].set(v.get() if entries[k].cget('state')=='normal' else '')
            extras=(['WiFi'] if radio else [])+(['USB'] if self.add_usb.get() else [])
            self.extra_button.config(text='已选 '+' + '.join(extras) if extras else '添加 WiFi / USB')
            box.destroy()
        dropdown.bind('<<ComboboxSelected>>',refresh)
        use.trace_add('write',refresh)
        refresh()
        button(row(),'保存链路设置',save,True).pack(side='right')
        box.protocol('WM_DELETE_WINDOW',box.destroy)
        self.root.wait_window(box)

    def kernel_info(self):
        info=preempt.verify()
        secure={True:'已开',False:'已关',None:'当前用户无法读取'}[info['secure_boot']]
        messagebox.showinfo('当前 ARM 内核','Secure Boot '+secure+'    lockdown '+info['lockdown']+
                            '\n\n'+info['message'],parent=self.root)

    def ipc_settings(self):
        if self.busy:
            return False
        dialog=tk.Toplevel(self.root)
        dialog.title('底盘手柄 · 工控机设置')
        dialog.configure(bg=PANEL)
        dialog.transient(self.root)
        dialog.resizable(False,False)
        label(dialog,'ARM  →  LubanCat 有线口  →  X1W 工控机',13,TEXT,True).pack(anchor='w',padx=18,pady=12)
        fields={}
        for title,key in [('工控机地址','ipc_host'),('工控机用户','ipc_user'),('工控机 SSH 密码','ipc_password'),
                          ('Cat 有线地址 / 前缀','ipc_cidr'),('Cat 网口（可留空）','ipc_interface')]:
            row=tk.Frame(dialog,bg=PANEL)
            row.pack(fill='x',padx=18,pady=3)
            fields[key]=tk.StringVar(value=self.vars[key].get())
            label(row,title,10,SUB,width=20).pack(side='left')
            tk.Entry(row,textvariable=fields[key],font=(FONT,10),fg=TEXT,bg=FIELD,width=29,
                     insertbackground=TEXT,relief='flat',show='●' if key=='ipc_password' else '').pack(
                         side='left',ipady=5)
        label(dialog,'支持普通 SSH 用户或密钥。密码仅用于本次安装或回退。\n只订阅手柄话题，底盘实测速度不在此数据流中。',
              9,SUB,justify='left').pack(anchor='w',padx=18,pady=8)
        pair=tk.BooleanVar(value=self.pair.get())
        if self.has_feed:
            row=tk.Frame(dialog,bg=PANEL)
            row.pack(fill='x',padx=18,pady=4)
            self.check(row,'重新部署工控机手柄源（取消勾选则沿用现有配对）',pair)
        saved=[]
        def save():
            try:
                if pair.get():
                    opts={k:v.get() for k,v in fields.items()}
                    opts['connection_profile']=LINKS[self.link.get()]
                    joystick.target(opts)
            except ValueError as e:
                messagebox.showwarning('手柄设置',str(e),parent=dialog)
                return
            for key,value in fields.items():
                self.vars[key].set(value.get())
            self.pair.set(pair.get())
            self.pair_confirmed=True
            self.base.set(True)
            saved.append(True)
            dialog.destroy()
        row=tk.Frame(dialog,bg=PANEL)
        row.pack(fill='x',padx=18,pady=12)
        button(row,'确认手柄设置',save,True).pack(side='right')
        button(row,'取消',dialog.destroy).pack(side='right',padx=8)
        dialog.grab_set()
        self.root.wait_window(dialog)
        return bool(saved)

    def show_rate(self):
        if LINKS[self.link.get()]=='ethernet':
            self.usb_rate.config(text='不用于采集',fg=SUB)
            return
        serial = self.usbs.get(self.vars['usb'].get())
        speed = self.usb_speeds.get(serial, 0)
        if serial:
            self.usb_hint = serial
        if not self.usbs:
            text = '未连接 RNDIS'
        elif not serial:
            text = '请选择 RNDIS'
        elif not speed:
            text = '速率未知'
        else:
            text = f'{speed} Mbps' + (' · 达标' if speed >= 5000 else ' · 过低')
        self.usb_rate.config(text=text,fg=GOOD if speed >= 5000 else '#ffbb75')

    def show_lan_rate(self):
        if LINKS[self.link.get()]!='ethernet':
            self.lan_rate.config(text='')
            return
        dev=self.vars['ethernet_interface'].get()
        port=self.ports.get(dev,{})
        speed=port.get('speed_mbps',0)
        if not dev:
            text='请选择网口'
        elif not port:
            text='未发现该网口'
        elif not port.get('carrier'):
            text='网线未接通'
        elif not speed:
            text='速率未知'
        else:
            text=f'{speed} Mbps' + (' · 达标' if speed==1000 else ' · 不符')
        self.lan_rate.config(text=text,fg=GOOD if port.get('carrier') and speed==1000 else '#ffbb75')

    def watch_links(self):
        try:
            if self.step == 0 and not self.busy:
                self.probe(automatic=True)
        finally:
            self.root.after(1200,self.watch_links)

    def probe(self, *, automatic=False):
        try:
            # Only sysfs reads during hotplug. CAN discovery calls udevadm.
            found=devices.scan(include_can=False)
            rows=found['rndis']
            ports={p['name']:dict(p) for p in found.get('ethernet',[])}
            if automatic and (rows,ports) == getattr(self,'last_scan',None):
                return
            self.last_scan=(rows,ports)
            self.ports=ports
            lan=LINKS[self.link.get()]=='ethernet'
            self.lan_box.config(values=['',*(name for name,p in ports.items() if lan or p['carrier'])])
            self.show_lan_rate()
            self.usbs=options_for(rows,'USB')
            self.usb_speeds={r['serial']:r.get('speed_mbps',0) for r in rows}
            self.usb_box.config(values=list(self.usbs))
            preferred=getattr(self,'usb_hint',self.previous.get('rndis_serial'))
            self.vars['usb'].set(saved_choice(self.usbs,preferred))
            self.show_rate()
            if automatic:
                return
            if lan:
                self.log('已发现 %d 个以太网口。网线须直连 Cat，协商速率应为 1000 Mbps。'%len(ports))
                return
            self.log('识别到 %d 个 RNDIS 接口。'%len(rows) if rows else
                     '尚未发现 USB。首次开通可选择直连 Cat 的空闲管理网口，或填写已有管理地址。')
        except Exception as error:
            self.usbs={}
            self.usb_speeds={}
            self.ports={}
            self.last_scan=None
            self.lan_box.config(values=[''])
            self.usb_box.config(values=[])
            self.show_lan_rate()
            self.show_rate()
            self.log(str(error))

    def connection_options(self):
        """Use exactly one selected transport for all actions on the connection page."""
        opts={k:v.get() for k,v in self.vars.items()}
        opts['connection_profile']=LINKS[self.link.get()]
        if opts['connection_profile']=='ethernet':
            self.probe(automatic=True)
            dev=opts['ethernet_interface']
            try:
                if not dev or dev not in self.ports:
                    raise ValueError('请选择当前可见、直连 Cat 的专用采集网口')
                devices.lan_binding({'ethernet':{'arm':self.ports[dev]}},'arm')
            except ValueError as exc:
                messagebox.showwarning('请核对采集网口',str(exc),parent=self.root)
                return None
            opts.update(host='',direct='',usb='')
        else:
            opts.update(ethernet_interface='',usb=self.usbs.get(opts['usb'],''))
            if opts['direct']:
                opts['host']=''
        return opts

    def log(self,s):
        self.events.put(('log',str(s)))

    def display_log(self):
        top=tk.Toplevel(self.root)
        top.title('本次部署记录')
        output=tk.Text(top,bg=BG,fg=TEXT,width=95,height=28,wrap='word')
        output.pack(fill='both',expand=True)
        output.insert('end','\n'.join(getattr(self,'messages',[])))
        output.see('end')
        output.config(state='disabled')

    def confirm(self, name, value):
        done=threading.Event()
        result=[]
        self.events.put(('confirm',(name,value,done,result)))
        done.wait()
        return bool(result and result[0])

    def frame(self,row):
        self.frames[row['factory_serial']]=(time.monotonic(),row['jpeg'])

    def pump(self):
        try:
            for _ in range(45):
                if self.events.empty():
                    break
                kind,value=self.events.get()
                if kind=='log':
                    self.messages=(getattr(self,'messages',[])+[value])[-300:]
                    self.log_text.set(value.replace('\n',' ')[:175])
                elif kind=='confirm':
                    name,fingerprint,done,result=value
                    try:
                        result.append(messagebox.askyesno('确认目标',name+'\n\n'+fingerprint+
                            ('\n\n请核对目标机器的 SSH 主机指纹后再继续。' if fingerprint.startswith('SHA256:') else ''),
                            parent=self.root))
                    finally:
                        done.set()
                elif kind=='complete':
                    self.unlock()
                    callback,result=value
                    callback(result)
                elif kind=='restart':
                    self.show_login()
                elif kind=='fail':
                    self.unlock()
                    self.status.set('部署未完成')
                    self.log(value)
                    messagebox.showerror('部署未完成',value,parent=self.root)
                elif kind=='preview-fail':
                    self.log('预览已停止，请检查设备后重新搜索。'+value)
            if self.step==1:
                for card in self.view_cards:
                    self.draw(card)
        finally:
            try:
                self.root.after(75,self.pump)
            except tk.TclError:
                pass  # A completion callback has closed the last window.

    def unlock(self):
        self.busy=False
        self.bar.stop()
        self.bar.pack_forget()
        for b in (self.back,self.action):
            b.config(state='normal')
        if self.step==1:
            self.rescan.config(state='normal')
            self.status.set('核对相机画面和 CAN')
        else:
            self.status.set('就绪')

    def work(self,title,fn,success):
        if self.busy:
            return
        self.busy=True
        self.status.set(title)
        self.bar.pack(side='left',padx=10)
        self.bar.start(14)
        for b in (self.action,self.back):
            b.config(state='disabled')
        if self.step==1:
            self.rescan.config(state='disabled')
        def worker():
            try:
                self.events.put(('complete',(success,fn())))
            except Exception as error:
                self.events.put(('fail',str(error) or type(error).__name__))
        threading.Thread(target=worker,daemon=True).start()

    def show_devices(self,result):
        self.page(1,'02    核对适配器，按画面选择视角','保存并一键部署','取消并恢复')
        self.status.set('等待相机预览')
        row=self.row()
        self.can={}
        for side,title in (('arm','主臂 CAN'),('cat','从臂 CAN')):
            label(row,title,10,SUB).pack(side='left')
            mapping=options_for(result[side],side)
            saved=self.previous[side+'_serial']
            if side=='arm':
                saved=next((x['serial'] for x in result[side] if x['id_serial']==saved),None)
            var=tk.StringVar(value=saved_choice(mapping,saved))
            self.can[side]=(var,mapping)
            choice(row,var,list(mapping),25).pack(side='left',fill='x',expand=True,padx=(6,12))
        self.rescan=button(row,'重新搜索',self.scan)
        self.rescan.pack(side='right')
        self.frames={}
        self.port_bound=any(d.get('identity_method')=='uvc_port' for d in result['cameras'])
        self.camera_count=len(result['cameras']) if self.port_bound else 3
        self.capture_modes={}
        saved=self.previous['assignments']
        if self.port_bound:
            row=self.row()
            label(row,'DCXIN 录制分辨率',10,SUB).pack(side='left')
            self.capture_modes={'%d × %d   %d fps'%m:m for m in cameras.DCXIN_MODES}
            initial=next(iter(self.capture_modes))
            if any(str(d.get('factory_serial')).startswith('dcxin-') for d in saved.values()):
                prior=tuple(self.previous.get('mode',()))
                initial=next((k for k,v in self.capture_modes.items() if v==prior),initial)
            self.resolution=tk.StringVar(value=initial)
            choice(row,self.resolution,list(self.capture_modes),23).pack(side='left',padx=10)
            label(row,'相机输入 MJPEG，三路 1280 × 720、30 fps 支持 Cat 硬编 H.265',9,SUB).pack(side='left')
        container=tk.Frame(self.body,bg=PANEL)
        container.pack(fill='both',expand=True,padx=13,pady=10)
        usable=[d for d in result['cameras'] if not d.get('error') and d['usb_speed_mbps']>=5000]
        mapping={f"{'DCXIN' if self.port_bound else d['factory_serial']}   ·   USB {d['usb_path']}":
                 d['factory_serial'] for d in usable}
        optional=self.port_bound and self.camera_count==2
        choices=[*mapping,UNUSED_VIEW] if optional else list(mapping)
        remaining=[k for k,v in mapping.items() if v not in {d['factory_serial'] for d in saved.values()}]
        for i,title in enumerate(VIEWS):
            box=tk.Frame(container,bg=BG)
            box.grid(row=0,column=i,sticky='nsew',padx=6)
            container.columnconfigure(i,weight=1,uniform='view')
            container.rowconfigure(0,weight=1)
            label(box,'0%d   %s'%(i+1,title),11,GOOD,True).pack(fill='x',padx=10,pady=10)
            old=saved.get('cam%d'%i,{})
            initial=saved_choice(mapping,old.get('factory_serial')) if old else ''
            if not initial and remaining:
                initial=remaining.pop(0)
            dev=tk.StringVar(value=initial or (UNUSED_VIEW if optional else ''))
            rot=tk.StringVar(value=str(old.get('rotation',90 if i==2 else 0))+'°')
            choice(box,dev,choices,18).pack(side='bottom',fill='x',pady=(0,12),padx=10)
            line=tk.Frame(box,bg=BG)
            line.pack(side='bottom',fill='x',padx=10,pady=7)
            label(line,'预览旋转',9,SUB).pack(side='left')
            choice(line,rot,['0°','90°','180°','270°'],6).pack(side='right')
            picture=tk.Canvas(box,bg='#060d17',bd=0,highlightthickness=0,width=100,height=100)
            picture.pack(fill='both',expand=True,padx=8)
            self.view_cards.append(dict(dev=dev,rot=rot,mapping=mapping,picture=picture))
        row=self.row()
        button(row,'查看日志',self.display_log).pack(side='right')
        tip='DCXIN 按 USB 端口绑定。换口或互换相机后请重新核对视角。' if self.port_bound else 'D435i 按出厂序列号绑定。旋转只影响预览。'
        if optional:
            tip+='  任选两个视角，另一个选「不使用此视角」。'
        label(row,tip,9,SUB).pack(side='left')
        problems=[d['factory_serial']+' '+d.get('error','USB 带宽不足') for d in result['cameras']
                  if d not in usable]
        if self.port_bound and self.camera_count not in (2,3):
            problems.append('请连接两台或三台 DCXIN 相机并重新搜索')
        self.status.set('请确认相机视角')
        self.log('；'.join(problems) or '可用相机 %d 台，每个启用的视角请选择不同相机。'%len(usable))
        if usable:
            self.job.preview(self.frame,lambda msg:self.events.put(('preview-fail',msg)))

    def draw(self,card):
        canvas=card['picture']
        serial=card['mapping'].get(card['dev'].get())
        stamp,encoded=self.frames.get(serial,(0,None))
        w,h=canvas.winfo_width(),canvas.winfo_height()
        stale=time.monotonic()-stamp>3
        state=(stamp,card['rot'].get(),w,h,serial,stale)
        if card.get('state')==state or min(w,h)<6:
            return
        card['state']=state
        canvas.delete('all')
        if not serial or stale:
            empty=UNUSED_VIEW if card['dev'].get()==UNUSED_VIEW else '请指定相机'
            canvas.create_text(w//2,h//2,text=empty if not serial else '等待画面…',fill=SUB)
            return
        try:
            image=Image.open(io.BytesIO(base64.b64decode(encoded)))
            image=image.rotate(-int(card['rot'].get()[:-1]),expand=True)
            image.thumbnail((w,h),RESAMPLE)
            card['image']=ImageTk.PhotoImage(image)
            canvas.create_image(w//2,h//2,image=card['image'])
        except (ValueError,OSError) as exc:
            self.log(exc)


    def wireless_options(self):
        mode = self.wifi_mode.get()
        return dict(wifi_mode=WIRELESS[mode], wifi_ap80=mode == AP80)

    def bundle(self):
        if self.busy:
            return
        options=self.connection_options()
        if options is None:
            return
        options.update(self.wireless_options())
        target=filedialog.askdirectory(title='选空目录保存两端离线包',parent=self.root)
        if not target:
            return
        def make():
            job=session.Session(options,self.log,self.confirm)
            try:
                return job.bundle(Path(target))
            finally:
                job.close()
        def done(text):
            self.vars['offline_dir'].set(target)
            self.vars['vendor'].set('')
            self.log(text)
            messagebox.showinfo('离线包准备完成','目标目录 '+target+'\n请另外保存这两个清单的 SHA256。\n'+text)
        self.work('制作双端离线包',make,done)

    def scan(self):
        self.work('重新枚举两端设备',self.job.scan,self.show_devices)

    def login(self,rollback=False):
        if self.busy:
            return
        supplement=self.mode.get()==MODES[1]
        extend=self.mode.get()==MODES[3]
        if not rollback and not extend and not self.rebind.get() and self.base.get() and self.pair.get() and not self.pair_confirmed:
            if not self.ipc_settings():
                return
        opts=self.connection_options()
        if opts is None:
            return
        opts['base']=self.previous['base'] if self.rebind.get() else self.base.get()
        opts['pair_joystick']=self.base.get() and self.pair.get()
        opts['supplement']=supplement
        opts['rebind']=self.rebind.get()
        if not rollback and not self.rebind.get() and not supplement:
            opts.update({k:v.get() for k,v in self.wifi_fields.items()})
            opts.update(self.wireless_options(),wifi_reuse=self.wifi_reuse.get(),
                        add_usb=self.add_usb.get() and opts['connection_profile']=='ethernet')
            if extend and not (opts['wifi_mode'] or opts['add_usb']):
                self.link_settings()
                return
        if not rollback and self.mode.get()==MODES[0] and opts['offline_dir'] and opts['vendor']:
            messagebox.showerror('目录冲突','使用离线包时，厂商 deb 应已包含在包内，请清空厂商目录。')
            return
        detail='继续将允许调整专用网口及服务，可能中断阻尼保持。安装过程不会启动跟随或回位。'
        if opts['connection_profile']=='ethernet':
            detail+='\n已选千兆网线 '+opts['ethernet_interface']+'。请确认该口直连 Cat。'
        if opts.get('wifi_mode'):
            detail+='\n无线配对方式为'+self.wifi_mode.get()+'。完成后仍使用有线连接，空闲时可在采集窗口切换。'
        if opts.get('add_usb'):
            detail+='\n请保留网线，同时接好 USB 3 数据线。'
        if extend and not rollback:
            detail+='\n将升级采集程序并添加链路，保留相机、标定和手柄设置。'
        if not rollback and not extend and not opts['rebind']:
            detail+='\n将以 ARM 为时间参考，在空闲时校准 Cat。必要时为 ARM 准备系统启动参数，不会自动重启。'
            if supplement:
                detail+='\n增补模式不重装相机、CAN 和采集程序。'
            else:
                detail+='\n夹爪默认指令为 5 N·m，原默认值 0.5 N·m 将升级到 5 N·m。请确认夹具适用、夹爪区域无人。'
            if self.previous['base'] and not opts['base']:
                detail+='\n本次未勾选手柄采集，现有手柄采集将关闭。'
        if not messagebox.askokcancel('部署前确认',
                '请退出采集窗口，等待归档结束。确认现场无人操作，机械臂已断电或可靠支撑。\n\n'+detail):
            return
        def connect():
            if self.job:
                self.job.cancel()
                self.job.close()
            self.job=session.Session(opts,self.log,self.confirm)
            def start():
                if rollback:
                    return self.job.rollback()
                if extend:
                    return self.job.extend_links()
                if supplement:
                    return self.job.supplement(opts['base'])
                self.job.connect()
                return self.job.prepare()
            return self.guarded(start)
        def done(value):
            self.pair_confirmed=False
            self.wifi_fields['wifi_password'].set('')
            for key in ('arm_password','cat_password','cat_sudo','ipc_password'):
                self.vars[key].set('')
            if rollback:
                self.log('已恢复 '+value+' 之前的受管文件与服务')
                self.status.set('回退完成')
                self.job.close()
                self.job=None
            elif supplement or extend:
                self.finished(value)
            else:
                self.show_devices(value)
        self.work('正在回退' if rollback else ('正在补齐三项' if supplement else '正在准备两端环境'),connect,done)

    def guarded(self,operation):
        try:
            return operation()
        except Exception as exc:
            try:
                self.job.cancel()
            except Exception as reason:
                raise RuntimeError(str(exc)+'\n'+str(reason)) from exc
            finally:
                self.job.close()
                self.job=None
            raise

    def install(self):
        try:
            roles={}
            if self.port_bound and self.camera_count not in (2,3):
                raise ValueError('请连接两台或三台 DCXIN 相机并重新搜索')
            for i,c in enumerate(self.view_cards):
                if self.port_bound and self.camera_count==2 and c['dev'].get()==UNUSED_VIEW:
                    continue
                serial=c['mapping'].get(c['dev'].get())
                if not serial or time.monotonic()-self.frames.get(serial,(0,None))[0]>3:
                    raise ValueError(VIEWS[i]+' 没有可用实时画面')
                roles['cam%d'%i]=dict(factory_serial=serial,rotation=int(c['rot'].get()[:-1]))
            if len(roles)!=self.camera_count:
                raise ValueError('请选择两个视角，另一个选「不使用此视角」')
            if len({c['factory_serial'] for c in roles.values()})!=len(roles):
                raise ValueError('不同视角不能重复使用同一台相机')
            if self.port_bound:
                capture_mode=self.capture_modes.get(self.resolution.get())
                if not capture_mode:
                    raise ValueError('请选择录制分辨率')
            else:
                capture_mode=tuple(self.previous.get('mode',()))
                if capture_mode not in cameras.MODES.values():
                    capture_mode=(1280,720,30)
            adapters=[m.get(v.get()) for v,m in self.can.values()]
            if not all(adapters):
                raise ValueError('请选择主、从臂的 USB-CAN 适配器')
            base=self.job.options.get('base',self.base.get())
        except ValueError as exc:
            messagebox.showwarning('请核对设备',str(exc))
            return
        def apply():
            self.job.previous['mode']=list(capture_mode)
            plan=self.job.make_plan(*adapters,roles,base)
            try:
                return self.guarded(lambda:self.job.install(plan))
            except Exception:
                self.events.put(('restart',None))
                raise
        self.work('正在部署并自检',apply,self.finished)

    def finished(self,warnings):
        # Desktop launchers are narrowly scoped to the files this job generated.
        extra=self.job.options.get('supplement',False)
        if not self.job.rebind and not extra:
            for name in ('PiPER-部署助手.desktop','Piper-LubanCat-开门版.desktop','MIT调参.desktop'):
                try:
                    subprocess.run(['gio','set',str(self.job.desktop/name),'metadata::trusted','true'],
                                   capture_output=True,timeout=2)
                except (OSError,subprocess.TimeoutExpired):
                    pass
        self.page(2,('增补配置' if extra else '03    双端部署')+('已完成，有待确认项' if warnings else '已完成'),'完成','查看日志')
        self.status.set('未启动机械臂')
        link=('千兆网线 '+self.job.options['ethernet_interface']+' · 1000 Mbps'
              if self.job.options.get('connection_profile')=='ethernet' else 'USB RNDIS')
        items=[link] if extra else [link+' 与 CAN 身份','相机预览、视角和 SSHFS 数据目录']
        for text in items+self.job.results:
            label(self.body,'✓   '+text,10,GOOD,True).pack(fill='x',padx=24,pady=3)
        label(self.body,'备份编号  '+self.job.tag,10,SUB).pack(fill='x',padx=24,pady=6)
        for warning in warnings:
            self.log(warning)
            label(self.body,'△   '+warning[:160],10,'#ffc45a',wraplength=820,justify='left').pack(fill='x',padx=24,pady=2)
        self.log('所有警告均可在日志查看。若提示需要重启，请安全停机后手动重启，再点“实时内核状态”。')
        self.job.close()

    def advance(self):
        if self.step==0:
            self.login()
        elif self.step==1:
            self.install()
        else:
            self.quit()

    def reset(self,exit_after=False):
        if self.busy:
            return
        if self.step==0 and not exit_after:
            self.login(rollback=True)
            return
        if self.step==2 and not exit_after:
            self.display_log()
            return
        if not self.job:
            if exit_after:
                self.root.destroy()
            return
        def cancel():
            self.job.cancel()
            self.job.close()
        def done(_):
            self.job=None
            if exit_after:
                self.root.destroy()
            else:
                self.show_login()
        self.work('正在结束连接',cancel,done)

    def quit(self):
        if self.busy:
            messagebox.showinfo('正在执行操作','请等待当前步骤完成后关闭，避免安装中断。')
            return
        self.reset(True)


def main():
    if layout.ROOT == Path.home()/'.local/share/piper-installer':
        # Keep the running wizard independent of the version being restored.
        with tempfile.TemporaryDirectory(prefix='piper-wizard-') as tmp:
            layout.snapshot_assistant(Path(tmp))
            raise SystemExit(subprocess.call([sys.executable, '-B', '-m', 'deploy.gui',
                                              *sys.argv[1:]], cwd=tmp))
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--offline-dir',default='')
    parser.add_argument('--vendor',default='')
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--rebind',action='store_true')
    mode.add_argument('--supplement',action='store_true')
    root=tk.Tk()
    Wizard(root,parser.parse_args())
    root.mainloop()


if __name__=='__main__':
    main()
