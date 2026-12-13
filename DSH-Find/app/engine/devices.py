"""USB monitor in the stdio worker. Only public, redacted status leaves this process."""
import hashlib
import inspect
import json
import os
import re
import subprocess
import threading
import time
from functools import wraps
from pathlib import Path

import batches
import phone
import workflow as wf
from progress import snapshot_write

PAUSE='手机连接中断，已撤销发送授权。请在设备栏核对后恢复。'
SWITCH='正在更换手机，原发送授权已撤销。请核对买家和原会话。'
# One shell round trip. Filter on the device, never store window names or notifications.
QUERY="""getprop ro.product.model
getprop ro.build.version.release
case "$(pm path com.xunmeng.pinduoduo 2>&1)" in
  package:*) echo package: ;;
  '') echo NO_PACKAGE ;;
  *) echo PACKAGE_UNKNOWN ;;
esac
echo END_PACKAGE
dumpsys battery | grep -E 'level:|scale:|powered:|status:'
dumpsys power | grep 'mWakefulness='
dumpsys window | grep -E 'mCurrentFocus=|mShowingLockscreen=|isStatusBarKeyguard=|mDreamingLockscreen=|mKeyguardShowing='
echo END_STATUS
"""


def adb(*args):
    proc=subprocess.run([phone.ADB,*args],capture_output=True,timeout=5,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if proc.returncode:
        raise RuntimeError('USB 查询失败')
    return proc.stdout.decode('utf-8','replace').replace('\r','')


def discover(run=adb):
    raw=[line.split() for line in run('devices','-l').splitlines()[1:] if len(line.split())>=2]
    rows=[r for r in raw if re.fullmatch('[A-Za-z0-9_-]+',r[0]) and not r[0].startswith('emulator-')]
    if not rows:
        return ('unsupported' if raw else 'missing'),[]
    valid=[r for r in rows if r[1]=='device' and any(t.startswith('usb:') for t in r[2:])]
    if len(rows)==1 and not valid and rows[0][1]=='device':
        try:
            if run('-d','get-serialno').strip()==rows[0][0]:
                valid=rows
        except RuntimeError:
            pass
    if len(rows)>1 and len(valid)!=len(rows):
        return 'multiple',[]
    if not valid:
        return {'unauthorized':'unauthorized','offline':'offline'}.get(rows[0][1],'unsupported'),[]
    return 'connected',[(r[0],next((t for t in r[2:] if t.startswith('transport_id:')),''),
                         next((t[6:48].replace('_',' ') for t in r[2:] if t.startswith('model:')),'安卓手机')) for r in valid]


def details(text):
    lines=text.splitlines()
    if len(lines)<3 or 'END_PACKAGE' not in lines or 'END_STATUS' not in lines:
        raise ValueError('设备状态不完整')
    def number(field):
        m=re.search(r'(?m)^\s*'+field+r':\s*(\d+)\s*$',text)
        return int(m[1]) if m else None
    level,scale=number('level'),number('scale') or 100
    battery=round(level*100/scale) if level is not None and level<=scale else None
    locked=bool(re.search(r'(?:mShowingLockscreen|isStatusBarKeyguard|mDreamingLockscreen|mKeyguardShowing)=true',text))
    awake=re.search(r'mWakefulness=(\w+)',text)
    focus=re.search(r'mCurrentFocus=([^\n]*)',text)
    foreground=bool(focus and phone.APP+'/' in focus[1])
    installed=None if 'PACKAGE_UNKNOWN' in lines[2:] else 'package:' in lines[2:]
    if foreground and installed is None:
        installed=True
    status=('noapp' if installed is False else 'locked' if locked or (awake and awake[1]!='Awake') else
            'foreground' if foreground else 'background' if focus else 'unknown')
    return dict(state=status,model=lines[0][:48] or '安卓手机',android=lines[1][:16],battery=battery,
                charging=number('status') in (2,5),installed=installed,foreground=foreground,
                screen='已锁屏' if locked else ('亮屏' if awake[1]=='Awake' else '息屏') if awake else '屏幕待核实')


class Monitor:
    def __init__(self,mobile,progress):
        self.mobile=mobile
        self.progress=progress
        self.lock=threading.RLock()
        self.started=False
        self.selected=''
        self.identity=None
        self.last_serial=None
        self.changed=False
        self.verified=None
        self.hold=None
        self.pending=None
        self.receipt={}
        self.run=progress.run
        if progress.path:
            self.file=progress.path.with_name('usb-status.json')
            self.request=progress.path.with_name('usb-request.json')

    def token(self,entry):
        return hashlib.sha256((self.run+'|'+entry[0]+'|'+entry[1]).encode()).hexdigest()[:20]

    def interrupt(self,reason,batch=None):
        bound=self.mobile.bound
        self.mobile.revoke()
        self.verified=None
        key=bound[0] if bound else batch
        if not key:
            return
        self.pending=(key,reason)
        b=batches.Batch.load(key)
        q=b.queue()
        if q['counts'].get('finished',0)+q['counts'].get('no_match',0)!=q['total']:
            if not q['pause_reason']:
                b.call('batch-pause',reason=reason)
            if q['pause_reason'] in ('',PAUSE,SWITCH):
                self.hold=key
            self.progress.publish({'batch':key},'pause','done')
        self.pending=None

    def scan(self,choice=None,full=True):
        state,rows=discover()
        options=[dict(id=self.token(r),name=r[2]+' · '+self.token(r)[-4:]) for r in rows] if len(rows)>1 else []
        if choice:
            wf.require(any(self.token(r)==choice for r in rows),'手机列表已变化')
            self.selected=choice
        selected=next((r for r in rows if self.token(r)==self.selected),None)
        if len(rows)==1:
            selected=rows[0]
        if not selected and options:
            state='multiple'
        identity=selected[:2] if selected else None
        if self.mobile.bound and (not identity or self.mobile.bound[1]!=identity[0] or self.identity!=identity):
            self.interrupt(PAUSE)
        if identity!=self.identity:
            self.verified=None
        self.identity=identity
        if identity:
            if self.last_serial and self.last_serial!=identity[0]:
                self.changed=True
            self.last_serial=identity[0]
        data=dict(state=state,options=options,device=self.token(selected) if selected else '',changed=bool(identity and self.changed))
        if identity and full:
            try:
                data.update(details(adb('-s',identity[0],'shell',QUERY)))
            except (RuntimeError,ValueError,OSError,subprocess.TimeoutExpired):
                # A vendor may restrict dumpsys. Verify the transport again before
                # distinguishing missing telemetry from an actual disconnection.
                current=self.scan(full=False)
                if self.identity!=identity:
                    if current['state']=='connected':
                        current.update(state='unknown',partial=True)
                    return current
                data.update(state='unknown',model=selected[2],partial=True)
            if data['state'] not in ('foreground','unknown'):
                self.verified=None
            if self.verified and self.verified[0]==identity and time.monotonic()-self.verified[1]<120:
                data.update(state=self.verified[2],checked=self.verified[3])
        return data

    def record(self,status):
        self.verified=(self.identity,time.monotonic(),status,int(time.time()*1000))

    def command(self,cmd):
        action=cmd['action']
        key=self.mobile.bound[0] if self.mobile.bound else self.progress.key
        if action=='switch':
            wf.require((key or '')==cmd.get('batch',''),'请核对当前批次')
            self.interrupt(SWITCH,key)
            self.selected=''
        if action=='select':
            wf.require(not self.mobile.bound,'请先暂停并更换手机')
        data=self.scan(cmd.get('device') if action=='select' else None)
        if action in ('check','resume'):
            wf.require(data['device'] and data['device']==cmd['device'],'请重新核实设备')
            wf.require(data['state'] in ('foreground','ready','verify','unreadable','unknown'),'请先解锁并打开拼多多')
            try:
                info=phone.inspect_usb(self.identity[0])
                status='verify' if info.get('verification') else 'ready' if info.get('elements') else 'unreadable'
            except Exception:
                status='unreadable'
            self.record(status)
            data=self.scan()
            wf.require(data['device']==cmd['device'] and data['state']=='ready','请查看手机状态提示')
        if action=='resume':
            wf.require(self.hold and self.hold==cmd['batch'],'请核对待恢复批次')
            b=batches.Batch.load(self.hold)
            wf.require(b.queue()['pause_reason'] in (SWITCH,PAUSE),'暂停原因已变化')
            self.mobile.revoke()
            b.call('batch-resume')
            self.progress.publish({'batch':b.key},'resume','done')
            self.hold=None
            self.changed=False
            data['changed']=False
        elif action=='check' and not self.hold:
            self.changed=False
            data['changed']=False
        return data

    def guard(self,fn):
        signature=inspect.signature(fn)
        @wraps(fn)
        def execute(*args,**kwargs):
            if not self.started:
                return fn(*args,**kwargs)
            params=signature.bind(*args,**kwargs)
            params.apply_defaults()
            v=params.arguments
            action=v.get('action',fn.__name__)
            serial=(v.get('data') or {}).get('serial') if action=='handoff' else v.get('serial')
            with self.lock:
                if action in ('screen','enable_inquiry','handoff','freeze','prepare_question','settle','devices') or fn.__name__=='phone_action':
                    if serial:
                        try:
                            self.scan(full=False)
                        except Exception:
                            if self.mobile.bound:
                                self.interrupt(PAUSE)
                            raise ValueError('无法核对手机，请查看设备栏') from None
                        wf.require(self.identity and serial==self.identity[0],'请在设备栏核实唯一 USB 真机')
                        wf.require(not self.pending,'请先核对断线批次')
                if action=='resume' and fn.__name__=='batch_control':
                    reason=batches.Batch.load(v['batch']).queue()['pause_reason']
                    wf.require(reason not in (PAUSE,SWITCH),'请先在设备栏确认账号并恢复原批次')
                # Share this call's fresh USB check only inside the serialized action.
                # Submission keeps the extra independent device/package verification.
                if serial and (action=='screen' or (fn.__name__=='phone_action' and action not in ('draft','submit'))):
                    self.mobile.checked_usb=serial
                try:
                    result=fn(*args,**kwargs)
                except Exception as exc:
                    if action=='submit' and self.mobile.bound and '提交状态未知' in str(exc):
                        self.interrupt(PAUSE)
                    raise
                finally:
                    self.mobile.checked_usb=None
                if action=='devices' and not serial:
                    for d in result['devices']:
                        d['usb_candidate']=bool(self.identity and d['serial']==self.identity[0])
                if action=='devices' and serial:
                    self.record('verify' if result.get('verification') else 'ready' if result.get('elements') else 'unreadable')
                if action=='screen':
                    self.record('ready')
                if action=='release' or action=='find_only':
                    self.verified=None
                return result
        return execute

    def publish(self,data):
        key=self.mobile.bound[0] if self.mobile.bound else self.progress.key
        if self.hold and key and key!=self.hold:
            self.hold=None
        if self.hold:
            key=self.hold
        if key and not self.hold and self.progress.last.get('pause_reason',self.progress.last.get('paused')) in (SWITCH,PAUSE):
            self.hold=key
        payload=dict(data,run=self.run,updated=int(time.time()*1000),batch=key or '',held=bool(self.hold),
                     bound=bool(self.mobile.bound),receipt=self.receipt)
        # A sharing violation while the Web host is reading is not a disconnect.
        try:
            snapshot_write(self.file,payload)
            self.progress.flush()
        except OSError:
            return

    def loop(self):
        deadline=0
        while True:
            try:
                if time.monotonic()>=deadline or self.request.exists():
                    with self.lock:
                        if self.pending:
                            self.interrupt(self.pending[1],self.pending[0])
                        cmd=None
                        if self.request.exists():
                            raw=self.request.read_text(encoding='utf8')
                            self.request.unlink(missing_ok=True)
                            request=json.loads(raw)
                            if request.get('run')==self.run and abs(time.time()-request['time']/1000)<20:
                                cmd=request
                        if cmd:
                            try:
                                data=self.command(cmd)
                                self.receipt={'id':cmd['id'],'ok':True}
                            except Exception:
                                self.receipt={'id':cmd['id'],'ok':False}
                                data=self.scan()
                        else:
                            data=self.scan()
                        self.publish(data)
                    deadline=time.monotonic()+3
            except Exception:
                with self.lock:
                    try:
                        if self.mobile.bound:
                            self.interrupt(PAUSE)
                        self.verified=None
                        self.publish({'state':'error'})
                    except Exception:
                        pass
                deadline=time.monotonic()+3
            time.sleep(.25)

    def start(self):
        if not self.run or not self.progress.path or not phone.ADB:
            return
        if self.progress.path.is_file():
            try:
                key=json.loads(self.progress.path.read_text(encoding='utf8'))['batch']
                if batches.Batch.load(key).queue()['pause_reason'] in (SWITCH,PAUSE):
                    self.hold=key
            except (ValueError,KeyError,OSError):
                pass
        self.started=True
        threading.Thread(target=self.loop,daemon=True,name='USB status').start()
