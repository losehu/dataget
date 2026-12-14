"""Move reviewed episodes from LubanCat eMMC to ARM ~/采集数据归档/<timestamp>/.

Run from the Mac AFTER recording has stopped (see ../SKILL.md). Needs the ssh
ControlMaster sockets created by ./connect.sh in ~/.piper-xfer/ (or $XFER_DIR).
Per file: copy via ARM's /mnt/piper_cat -> sha256 on ARM -> sha256 re-check on
LubanCat -> delete source only for accepted/retained_issues/discarded.
"""
import os,json,time,subprocess as sp,datetime,pathlib,sys
from pathlib import Path
work=Path(os.environ.get('XFER_DIR',Path.home()/'.piper-xfer'))
arm=['ssh','-o','BatchMode=yes','-S',str(work/'arm.sock'),os.environ.get('ARM_HOST','arm@192.168.2.5')]
cat=['ssh','-o','BatchMode=yes','-S',str(work/'cat.sock'),'cat@192.168.56.1']
for sock in ('arm.sock','cat.sock'):
 if not (work/sock).exists(): sys.exit(f'missing {work/sock}: run ./connect.sh first')
def call(host,code,arg=None):
 import shlex
 cmd='python3 -'+(' '+shlex.quote(json.dumps(arg, ensure_ascii=False)) if arg is not None else '')
 p=sp.run(host+[cmd],input=code,text=True,stdout=sp.PIPE,check=True)
 return json.loads(p.stdout)
header="""import os, json, sys, time, hashlib, re, stat
from pathlib import Path
from collections import Counter
arg=json.loads(sys.argv[1]) if len(sys.argv)>1 else {}
root=Path('/home/cat/Piper网线遥操数据')
def sig(p):
 s=p.lstat()
 assert stat.S_ISREG(s.st_mode), str(p)
 return [s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns]
def dum(x): print(json.dumps(x,ensure_ascii=False))
def catalog():
 snap,log=root/'manifest.json',root/'manifest.jsonl'
 def version():return [sig(p) if p.exists() else None for p in (snap,log)]
 before=version()
 d=json.loads(snap.read_bytes()) if before[0] else {'next_id':1,'episodes':[]}
 idx={e['id']:e for e in d['episodes']}
 if len(idx)!=len(d['episodes']):raise RuntimeError('duplicate episode ID')
 if before[1]:
  rows={};next_id=1
  with log.open('rb') as f:
   for line in f:
    if not line.endswith(bytes([10])):raise RuntimeError('incomplete journal append')
    if not line.strip():continue
    e=json.loads(line)
    if '_next_id' in e:next_id=max(next_id,int(e['_next_id']))
    else:rows[e['id']]=e
  next_id=max(next_id,max(rows,default=0)+1)
  if next_id<d['next_id']:raise RuntimeError('stale journal')
  for k,old in idx.items():
   new=rows.get(k)
   if new!=old and (not new or old['status'] not in ('pending','writing')
                    or new.get('created')!=old.get('created')
                    or old['status']=='pending' and new['status']=='writing'):
    raise RuntimeError('snapshot/journal conflict: %d'%k)
  idx=rows;d['next_id']=next_id
 if before!=version():raise RuntimeError('catalog changed, retry when idle')
 return idx,d['next_id']
"""
snapcode=header+"""
idx,next_id=catalog()
groups={}
for folder in ['raw','discarded']:
 for p in sorted((root/folder).iterdir()):
  m=re.fullmatch(r'episode_(\\d+)\\..+',p.name)
  if not m: continue
  i=int(m[1])
  groups.setdefault(i,{})[str(p.relative_to(root))]=sig(p)
dum({'groups':groups,'entries':idx,'next_id':next_id})
"""
s=call(cat,snapcode)
recording=[k for g in s['groups'].values() for k in g if '.partial.' in k]
if recording and '--allow-while-recording' not in sys.argv:
 sys.exit('LubanCat is recording right now (%s). Stop recording first; migrating while recording drops camera frames (SKILL.md section 1). Override: --allow-while-recording' % ', '.join(recording))
cut=max(map(int,s['groups']),default=0)
dest=call(arm,header+"""
p=Path.home()/'采集数据归档'/time.strftime('LubanCat_%Y%m%d_%H%M%S')
p.mkdir(parents=True,exist_ok=False)
assert p.stat().st_dev == Path.home().stat().st_dev
dum(str(p))
""")
print('ARCHIVE',dest,'cutoff',cut,flush=True)
cpcode=header+"""
mount=Path('/mnt/piper_cat')
mounts=[x for x in Path('/proc/self/mountinfo').read_text().splitlines() if ' /mnt/piper_cat ' in x]
if len(mounts)!=1 or ' - fuse.sshfs cat@192.168.56.1:' not in mounts[0]:
 raise RuntimeError('expected one USB RNDIS data mount')
dest=Path(arg['dest'])
result={}
for rel,s in arg['files'].items():
 p=mount/rel; t=dest/rel; t.parent.mkdir(exist_ok=True)
 tmp=t.with_suffix(t.suffix+'.copying')
 h=hashlib.sha256()
 with p.open('rb') as a, tmp.open('xb') as b:
  while block:=a.read(2**20):
   h.update(block); b.write(block)
  b.flush(); os.fsync(b.fileno())
 if tmp.stat().st_size!=s[2]: raise RuntimeError('size changed '+rel)
 h2=hashlib.sha256()
 with tmp.open('rb') as a:
  while block:=a.read(4*2**20): h2.update(block)
 assert h.digest()==h2.digest()
 os.utime(tmp,ns=(s[3],s[3])); assert not t.exists(); tmp.rename(t)
 fd=os.open(t.parent,os.O_RDONLY);os.fsync(fd);os.close(fd)
 result[rel]=h.hexdigest()
dum(result)
"""
metacode=header+"""
p=Path(arg['dest'])/arg['name']; tmp=p.with_suffix('.new')
with tmp.open('w') as f: json.dump(arg['data'],f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
tmp.replace(p); fd=os.open(p.parent,os.O_RDONLY);os.fsync(fd);os.close(fd);dum(True)
"""
verifycode=header+"""
files=arg['files']; ds=arg['sha']; i=arg['entry']['id']
def verify_entry():
 live=catalog()[0][i]
 assert live==arg['entry'] and live['file'] in files
 assert all(sig(root/k)==v for k,v in files.items())
verify_entry()
for k,v in files.items():
 h=hashlib.sha256()
 with (root/k).open('rb') as f:
  while block:=f.read(4*2**20): h.update(block)
 assert h.hexdigest()==ds[k],k
verify_entry()
if arg['remove']:
 assert arg['entry']['status'] in ('accepted','retained_issues','discarded')
 for k in files: (root/k).unlink()
 assert all(not (root/k).exists() for k in files)
dum(True)
"""
def meta(name,data):call(arm,metacode,{'dest':dest,'name':name,'data':data})
rows=[]; hashes={}; completed=set()
def batch(s):
 for key,files in sorted(s['groups'].items(),key=lambda v:int(v[0])):
  i=int(key);entry=s['entries'].get(key,{}); status=entry.get('status'); remove=status in ('accepted','retained_issues','discarded')
  if i in completed or i>cut or not (remove or status=='pending' and '.aborted.' in entry.get('file','')):continue
  if entry.get('file') not in files or any('.partial.' in k for k in files):continue
  if not entry['file'].endswith('.hdf5') or sum(k.endswith('.hdf5') for k in files)!=1:continue
  h=call(arm,cpcode,dict(dest=dest,files=files))
  hashes.update(h); rows.append(entry)
  meta('manifest.json',dict(next_id=cut+1,episodes=rows))
  meta('SHA256.json',hashes)
  call(cat,verifycode,dict(files=files,sha=h,entry=entry,remove=remove))
  completed.add(i)
  print(i,status,'moved' if remove else 'copied_only',sum(v[2] for v in files.values()),flush=True)
batch(s); batch(call(cat,snapcode))
end=call(cat,snapcode)
print('REMAIN',[(i,end['entries'].get(i,{}).get('status')) for i,fs in end['groups'].items() if any(k.endswith('.hdf5') for k in fs)],flush=True)
print('DONE',len(completed),len(hashes),dest,flush=True)
