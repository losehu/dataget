"""ARM desktop wizard. Tk owns all widgets; SSH, compiling and probing run on workers."""
import argparse
import base64
import io
from pathlib import Path
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from PIL import Image, ImageTk

from . import devices, session

BG, PANEL, FIELD = '#0d1726', '#182739', '#24384d'
TEXT, SUB, GOOD, BLUE = '#f1f6fa', '#abc0d4', '#60e6be', '#3065dc'
FONT = 'Noto Sans CJK SC'
VIEWS = ('腕部相机','左上视角','右上视角')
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
        self.vars = {k:tk.StringVar(value=v) for k,v in dict(
            host=session.USB,cat_user='cat',cat_password='',arm_password='',cat_sudo='',
            vendor=options.vendor,offline_dir=options.offline_dir,usb='').items()}
        self.rebind=tk.BooleanVar(value=options.rebind)
        self.base=tk.BooleanVar(value=self.previous['base'])
        self.status=tk.StringVar(value='等待连接')
        self.log_text=tk.StringVar(value='准备好 USB 3 数据线、两端的 USB-CAN 和三台 D435i。')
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
        label(self.body,'已开启 RNDIS 用默认地址。新板未开启 USB 网络时，填入临时管理网线的 SSH 地址。',
              10,SUB).pack(fill='x',padx=20,pady=(0,8))
        for a,b in [(('Cat 地址','host'), ('Cat 用户','cat_user')),
                    (('Cat 登录密码','cat_password',True),('Cat sudo 密码','cat_sudo',True))]:
            row=self.row()
            self.field(row,*a)
            self.field(row,*b)
        row=self.row()
        self.field(row,'ARM sudo 密码','arm_password',True)
        label(row,'SSH 可用密钥登录。Cat 的 sudo 密码相同时留空。',9,SUB).pack(side='left')
        row=self.row()
        label(row,'USB 网口',10,SUB,width=15).pack(side='left')
        self.usb_box=choice(row,self.vars['usb'],[],36)
        self.usb_box.pack(side='left',expand=True,fill='x',padx=(0,10))
        self.refresh=button(row,'重新搜索',self.probe)
        self.refresh.pack(side='right')
        for title,key in [('离线包目录','offline_dir'),('厂商 deb 目录','vendor')]:
            row=self.row()
            self.field(row,title,key)
            button(row,'选择目录',lambda k=key:self.browse(k)).pack(side='right')
        label(self.body,'离线包留空时由 ARM 联网下载，Cat 无需公网。首次部署会安装软件包并编译驱动。',
              9,SUB).pack(fill='x',padx=20,pady=5)
        row=self.row()
        self.check(row,'仅重新分配已部署相机，跳过环境安装',self.rebind)
        self.check(row,'采集底盘手柄指令（已配对工控机）',self.base)
        row=self.row()
        button(row,'查看部署日志',self.display_log).pack(side='left')
        button(row,'制作离线包',self.bundle).pack(side='left',padx=8)
        self.probe()

    def probe(self):
        try:
            rows=devices.scan()['rndis']
            self.usbs=options_for(rows,'USB')
            self.usb_box.config(values=list(self.usbs))
            self.vars['usb'].set(saved_choice(self.usbs,self.previous['rndis_serial']))
            self.log('识别到 %d 个 RNDIS 接口。'%len(rows) if rows else
                     '尚未发现 USB 网口。首次开通请提供可访问的网线管理地址。')
        except Exception as error:
            self.usbs={}
            self.log(str(error))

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
                            ('\n\n请核对 Cat 的 SSH 主机指纹后再继续。' if fingerprint.startswith('SHA256:') else ''),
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
            if self.root.winfo_exists():
                self.root.after(75,self.pump)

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
        self.status.set('等待三路预览')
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
        container=tk.Frame(self.body,bg=PANEL)
        container.pack(fill='both',expand=True,padx=13,pady=10)
        usable=[d for d in result['cameras'] if not d.get('error') and d['usb_speed_mbps']>=5000]
        mapping={f"{d['factory_serial']}   ·   USB {d['usb_path']}":d['factory_serial'] for d in usable}
        saved=self.previous['assignments']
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
            dev=tk.StringVar(value=initial)
            rot=tk.StringVar(value=str(old.get('rotation',90 if i==2 else 0))+'°')
            choice(box,dev,list(mapping),18).pack(side='bottom',fill='x',pady=(0,12),padx=10)
            line=tk.Frame(box,bg=BG)
            line.pack(side='bottom',fill='x',padx=10,pady=7)
            label(line,'预览旋转',9,SUB).pack(side='left')
            choice(line,rot,['0°','90°','180°','270°'],6).pack(side='right')
            picture=tk.Canvas(box,bg='#060d17',bd=0,highlightthickness=0,width=100,height=100)
            picture.pack(fill='both',expand=True,padx=8)
            self.view_cards.append(dict(dev=dev,rot=rot,mapping=mapping,picture=picture))
        row=self.row()
        button(row,'查看日志',self.display_log).pack(side='right')
        label(row,'按出厂序列号记住视角。若画面不对，在视角下方切换相机；旋转只影响预览。',9,SUB).pack(side='left')
        problems=[d['factory_serial']+' '+d.get('error','USB 带宽不足') for d in result['cameras']
                  if d not in usable]
        self.status.set('请确认三个视角')
        self.log('；'.join(problems) or '可用相机 %d 台，必须给三个视角分别选择不同相机。'%len(usable))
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
            canvas.create_text(w//2,h//2,text='请指定相机' if not serial else '等待画面…',fill=SUB)
            return
        try:
            image=Image.open(io.BytesIO(base64.b64decode(encoded)))
            image=image.rotate(-int(card['rot'].get()[:-1]),expand=True)
            image.thumbnail((w,h),RESAMPLE)
            card['image']=ImageTk.PhotoImage(image)
            canvas.create_image(w//2,h//2,image=card['image'])
        except (ValueError,OSError) as exc:
            self.log(exc)


    def bundle(self):
        if self.busy:
            return
        target=filedialog.askdirectory(title='选空目录保存两端离线包',parent=self.root)
        if not target:
            return
        options={k:v.get() for k,v in self.vars.items()}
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
        opts={k:v.get() for k,v in self.vars.items()}
        opts['usb']=self.usbs.get(opts['usb'],'')
        opts['rebind']=self.rebind.get()
        if opts['offline_dir'] and opts['vendor']:
            messagebox.showerror('目录冲突','使用离线包时，厂商 deb 应已包含在包内，请清空厂商目录。')
            return
        if not messagebox.askokcancel('部署前确认',
                '请退出采集窗口，等待归档结束。确认现场无人操作，机械臂已断电或可靠支撑。\n\n'
                '继续将允许调整专用网口及服务，可能中断阻尼保持。安装过程不会启动跟随或回位。'):
            return
        def connect():
            if self.job:
                self.job.cancel()
                self.job.close()
            self.job=session.Session(opts,self.log,self.confirm)
            def start():
                if rollback:
                    return self.job.rollback()
                self.job.connect()
                return self.job.prepare()
            return self.guarded(start)
        def done(value):
            for key in ('arm_password','cat_password','cat_sudo'):
                self.vars[key].set('')
            if rollback:
                self.log('已恢复 '+value+' 之前的受管文件与服务')
                self.status.set('回退完成')
            else:
                self.show_devices(value)
        self.work('正在回退' if rollback else '正在准备两端环境',connect,done)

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
            for i,c in enumerate(self.view_cards):
                serial=c['mapping'].get(c['dev'].get())
                if not serial or time.monotonic()-self.frames.get(serial,(0,None))[0]>3:
                    raise ValueError(VIEWS[i]+' 没有可用实时画面')
                roles['cam%d'%i]=dict(factory_serial=serial,rotation=int(c['rot'].get()[:-1]))
            if len({c['factory_serial'] for c in roles.values()})!=3:
                raise ValueError('三个视角不能重复使用同一台相机')
            adapters=[m.get(v.get()) for v,m in self.can.values()]
            if not all(adapters):
                raise ValueError('请选择主、从臂的 USB-CAN 适配器')
            base=self.base.get()
        except ValueError as exc:
            messagebox.showwarning('请核对设备',str(exc))
            return
        def apply():
            plan=self.job.make_plan(*adapters,roles,base)
            try:
                return self.guarded(lambda:self.job.install(plan))
            except Exception:
                self.events.put(('restart',None))
                raise
        self.work('正在部署并自检',apply,self.finished)

    def finished(self,warnings):
        # Desktop launchers are narrowly scoped to the files this job generated.
        if not self.rebind.get():
            for name in ('PiPER-部署助手.desktop','Piper-LubanCat-开门版.desktop','MIT调参.desktop'):
                try:
                    subprocess.run(['gio','set',str(self.job.desktop/name),'metadata::trusted','true'],
                                   capture_output=True,timeout=2)
                except (OSError,subprocess.TimeoutExpired):
                    pass
        self.page(2,'03    双端部署已完成','完成','查看日志')
        self.status.set('服务已启动，未启动机械臂')
        for text in ('USB RNDIS 直连与设备身份','主从臂 CAN 接口检查','三路相机预览和视角绑定','SSHFS 采集目录'):
            label(self.body,'✓   '+text,12,GOOD,True).pack(fill='x',padx=24,pady=8)
        label(self.body,'请从 ARM 桌面打开开门版采集程序。跟随仍需操作员手动启动。',11).pack(
            fill='x',padx=24,pady=12)
        label(self.body,'备份编号  '+self.job.tag,10,SUB).pack(fill='x',padx=24)
        for warning in warnings:
            label(self.body,warning,10,'#ffc45a').pack(fill='x',padx=24,pady=3)
        self.log('建议在安全停放后重启一次新设备，让系统级调度配置完整生效。')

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
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--offline-dir',default='')
    parser.add_argument('--vendor',default='')
    parser.add_argument('--rebind',action='store_true')
    root=tk.Tk()
    Wizard(root,parser.parse_args())
    root.mainloop()


if __name__=='__main__':
    main()
