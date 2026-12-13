"""One foreground Pinduoduo device, one current screen per action, durable send attempts."""
import ctypes
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace as Args
from uuid import uuid4

import books
import workflow as wf
from workflow import require

APP='com.xunmeng.pinduoduo'
ADB=os.environ.get('SOURCING_ADB')
RISK=re.compile(r'立即购买|确认支付|立即支付|提交订单|立即下单|立即拼单|发起拼单|确认下单|去支付|付款|免密|转账|发红包|充值|确认收货|去拼单|单独购买|直接购买|开通|提现|分享给|拼单购买|去结算|购买商品|^购买$|^下单$')
SUBMIT=re.compile(r'发送|发给|确认咨询|发商品|发图片')


def inspect_usb(serial=''):
    result=wf.check_devices(Args(action='devices',adb=ADB,serial=serial))
    if not serial:
        for item in result['devices']:
            s=item['serial']
            item['usb_candidate']=bool(re.fullmatch(r'[A-Za-z0-9_-]+',s) and not s.startswith('emulator-') and item['state']=='device')
        result['help']='请用数据线连接一台安卓真机，解锁并允许 USB 调试。模拟器及无线设备不用于本流程。'
        return result
    import uiautomator2 as u2
    device=u2.connect(serial)
    result.update(foreground=device.app_current().get('package'),screen_on=device.info.get('screenOn'))
    if result['foreground']==APP and result['screen_on']:
        nodes=point_nodes(device.dump_hierarchy())
        result['elements']=len(nodes)
        result['verification']=any(re.search('滑动验证|安全验证|请完成验证|验证码登录|登录后继续|手机号登录',n['label']) for n in nodes)
    return result


def read_product_link(device):
    # Only retry the read, never the preceding click. Do not log clipboard contents.
    for attempt,delay in enumerate((0,.20,.45),1):
        if delay:
            time.sleep(delay)
        require(device.app_current().get('package')==APP,'前台应用变化，请重新取屏')
        text=device.clipboard or ''
        links=[]
        for raw in re.findall(r'https://[^\s，。；、【】<>“”\"\']+',text[:8192]):
            value=raw.rstrip('.,;!！）)]}》')
            try:
                if books.link_ok(value) and value not in links:
                    links.append(value)
            except ValueError:
                continue
        require(len(links)<2,'发现多个商品链接，请仅复制当前商品并核对编号')
        if links:
            return {'link':links[0],'reads':attempt,'verify':'请核对当前商品编号和规格'}
    raise ValueError('未读到拼多多 HTTPS 链接，请用 App 复制链接后重新读屏')


def confirm(text):
    require(os.name=='nt','请从 Windows 桌面确认操作')
    return ctypes.windll.user32.MessageBoxW(None,text,'DSH 找图 · 确认范围',0x10000|0x100|0x30|4)==6


def point_nodes(tree):
    rows=[]
    for node in ET.fromstring(tree).iter('node'):
        if node.get('package')!=APP or node.get('enabled')=='false':
            continue
        bounds=list(map(int,re.findall(r'-?\d+',node.get('bounds',''))))
        if len(bounds)!=4 or bounds[2]<=bounds[0] or bounds[3]<=bounds[1]:
            continue
        text=' '.join(dict.fromkeys(v.strip() for v in [node.get('text',''),node.get('content-desc','')] if v.strip()))
        kind=node.get('class','').split('.')[-1]
        if text or node.get('clickable')=='true' or kind in ('ImageView','EditText'):
            rows.append(dict(label=text[:250],bounds=bounds,kind=kind,click=node.get('clickable')=='true',focus=node.get('focused')=='true'))
    return rows


def locate(nodes,x,y,width,height,submit=False):
    require(0<=x<width and 0<=y<height,'坐标超出当前原始屏幕')
    match=[n for n in nodes if n['bounds'][0]<=x<n['bounds'][2] and n['bounds'][1]<=y<n['bounds'][3]]
    require(match,'当前可见元素未覆盖该点，请重新读屏')
    labels=[n['label'] for n in match if n['label']]
    require(not any(RISK.search(t) for t in labels),'禁止下单、支付、转账或分享给其他人')
    if submit:
        require(any(SUBMIT.search(t) for t in labels),'请先让明确的发送按钮出现在屏幕上')
    else:
        require(not any(SUBMIT.search(t) for t in labels),'发送必须通过已授权的分段提交')
    return labels


class Phone:
    def __init__(self):
        self.scope=None
        self.screen=None
        self.bound=None
        self.sent={}
        self.checked_usb=None
    def revoke(self):
        self.scope=None
        self.screen=None
        self.bound=None

    def enable(self,b,serial):
        self.revoke()
        require(serial,'请指定 USB 手机序列号')
        info=inspect_usb(serial)
        require(info['foreground']==APP and info.get('elements') and not info.get('verification'),'请先解锁并打开已登录的拼多多')
        require(not b.queue()['pause_reason'],'先核对并恢复暂停的批次')
        msg=(f"允许对这批商品自动发送包装询价吗？\n\n原表  {b.meta['name']}\n买家代号  {b.buyer}\n手机  {serial}\n任务  {len(b.rows)} 行\n\n请核对手机中的买家账号。每行最多一家店。核准商品及规格后发送商品链接和含规格、外箱长宽高、毛重的问题，必要时才另附参考图。缺项最多追问一次。已确认的消息禁止重复发送。只在当前程序运行期间有效。\n\n选择“否”不会授权发送。")
        require(confirm(msg),'本机未授权，禁止发送')
        result=b.call('batch-mode',mode='packaging_inquiry')
        self.scope=(b.key,b.buyer,serial)
        self.bound=(b.key,serial)
        return {'enabled':True,'batch':b.key,'mode':result['mode']}

    def active(self,b,serial):
        return self.scope==(b.key,b.buyer,serial)

    def current(self,b,job,serial):
        require(serial and re.fullmatch(r'[A-Za-z0-9_-]+',serial) and not serial.startswith('emulator-'),'请明确指定已授权的 USB 真机序列号')
        status=b.task(job)
        require(not status['paused'] and not b.queue()['pause_reason'],'任务或批次暂停中')
        require(self.bound in (None,(b.key,serial)),'请先结束前一个批次的手机控制')
        registered=(status['handoff'] or {}).get('serial') or (status['rounds'][0]['payload']['serial'] if status['rounds'] else None)
        require(not registered or registered==serial,'设备已变更，请先核实和交接')
        if self.checked_usb!=serial:
            wf.check_devices(Args(action='devices',adb=ADB,serial=serial))
        import uiautomator2 as u2
        d=u2.connect(serial)
        require(d.info.get('screenOn') and d.app_current().get('package')==APP,'请解锁手机并把已登录的拼多多放在前台')
        self.bound=(b.key,serial)
        return d

    def observe(self,b,job,serial,picture):
        self.screen=None
        d=self.current(b,job,serial)
        tree=d.dump_hierarchy()
        nodes=point_nodes(tree)
        require(nodes,'未能读取拼多多界面')
        require(not any(re.search('滑动验证|安全验证|请完成验证|验证码登录|登录后继续|手机号登录',n['label']) for n in nodes),'请由使用者本人处理登录或验证，再继续')
        w,h=d.window_size()
        screen_id=uuid4().hex
        image=None
        if picture:
            _,si,row=job.split(':')
            image=f's{si}-r{row}-{screen_id}.png'
            snap=d.screenshot()
            require(d.app_current().get('package')==APP and snap.size==(w,h),'屏幕或前台应用变化，请重试')
            snap.save(b.evidence/image,'PNG')
        self.screen=(screen_id,b.key,job,serial,nodes,w,h,time.monotonic())
        return {'screen_id':screen_id,'width':w,'height':h,'nodes':nodes[:180],'truncated':len(nodes)>180,'evidence':image}

    def check_screen(self,b,job,serial,screen_id):
        prev=self.screen
        require(prev and prev[:4]==(screen_id,b.key,job,serial) and time.monotonic()-prev[-1]<150,'请先获取本行最新屏幕')
        self.screen=None
        d=self.current(b,job,serial)
        nodes=point_nodes(d.dump_hierarchy())
        require(tuple(d.window_size())==prev[5:7] and nodes,'界面变化，请重新取屏')
        return d,nodes,prev[4],prev[5],prev[6]

    def act(self,b,job,serial,screen_id,action,x,y,phase,segment):
        if action=='upload':
            self.current(b,job,serial)
            self.screen=None
            result=wf.check_devices(Args(action='upload',adb=ADB,serial=serial,image=b.photo(job),sha256=b.rows[job]['image_sha256']))
            try:
                fresh=self.observe(b,job,serial,False)
                result.update({k:fresh[k] for k in ('screen_id','width','height','nodes','truncated')})
                result['next']='仅用新屏幕定位。选图前仍须比对相册缩略图。'
            except Exception:
                self.screen=None
                result['next']='已上传，禁止再次上传。请先重新读屏，如遇验证请本人处理。'
            return result
        d,nodes,old,w,h=self.check_screen(b,job,serial,screen_id)
        if action in ('tap','submit'):
            labels=locate(nodes,x,y,w,h,action=='submit')
            require(labels==locate(old,x,y,w,h,action=='submit'),'目标控件发生变化，请重新核实')
            require(any(n in old for n in nodes if n['bounds'][0]<=x<n['bounds'][2] and n['bounds'][1]<=y<n['bounds'][3] and (n['click'] or n['label'] or n['kind']=='ImageView')),'目标位置已变化')
        if action=='tap':
            d.click(x,y)
        elif action=='back':
            d.press('back')
        elif action in ('up','down'):
            a,c=(.70,.32) if action=='up' else (.32,.70)
            d.swipe(w//2,int(h*a),w//2,int(h*c),duration=.36)
        elif action=='product_link':
            return read_product_link(d)
        elif action in ('draft','submit'):
            require(self.active(b,serial),'尚未在本机确认此买家、设备和批次的询价')
            status=b.task(job)
            record=next((r for r in status['rounds'] if r['phase']==phase),None)
            require(record and record['payload']['buyer']==b.buyer,'请先冻结对应发送包')
            guidance=wf.segment_status(phase,record['receipts'],record['parts'])
            require(guidance['next_segment']==segment,guidance['hint']+'。请核实原会话，不要重复发送。')
            packet=record['payload']
            require(any(packet['merchant'] in n['label'] or packet['conversation'] in n['label'] for n in nodes if n['bounds'][1]<h*.25),'顶部未核实目标商家或会话，请返回原会话')
            if action=='draft':
                require(segment in ('text','link') and segment in packet,'仅允许正文或链接草稿')
                editors=[n for n in nodes if n['kind']=='EditText' and n['focus']]
                require(len(editors)==1,'请先点中原会话输入框')
                d(focused=True,className='android.widget.EditText').set_text(packet[segment])
                return {'draft':True,'verify':'请重新读屏逐字核对，尚未发送'}
            require(segment in wf.SEGMENTS[phase],'无效发送段')
            if segment=='text' or (segment=='link' and any(n['kind']=='EditText' and n['focus'] for n in nodes)):
                require(any(n['kind']=='EditText' and n['label']==packet[segment] for n in nodes),'草稿与冻结内容不同，禁止提交')
            args=dict(phase=phase,serial=serial,digest=record['digest'])
            b.call('authorize',job,**args,minutes=15)
            b.call('begin',job,**args,segment=segment)
            self.sent[job,phase,segment]=time.time_ns()
            try:
                d.click(x,y)
            except Exception as exc:
                raise ValueError('提交状态未知，必须核实原会话，禁止重发') from exc
            return {'attempted':True,'state':'reconcile','next':'读取新气泡截图，核实后才可 settle，禁止重发'}
        else:
            raise ValueError('不支持的操作')
        return {'action':action,'next':'重新读取最新界面'}

    def prepare_question(self,b,job,serial,packet):
        from urllib.parse import urlsplit,parse_qs
        require(self.active(b,serial),'请先确认本批次询价')
        status=b.task(job)
        require(not status['paused'] and not b.queue()['pause_reason'],'请核实原会话并恢复本行')
        cp=status['checkpoint']
        specs=cp.get('quote_fields') or {}
        require(isinstance(specs,dict) and specs and all(isinstance(k,str) and 0<len(k.strip())<=64 and k.strip() not in ('未知','待确认','待核实','默认') and k.isprintable() and not re.search('https?://|支付|付款|转账|微信|下单链接',k) for k in specs),'请先核准本行明确的商品规格和询价字段')
        first=next((r for r in status['rounds'] if r['phase']=='first'),None)
        candidate=cp.get('candidate') or {}
        selected={k:str(packet.get(k) or '') for k in ('merchant','conversation','link','goods_id')}
        require(isinstance(candidate,dict) and all(selected[k] and selected[k]==str(candidate.get(k,'')) for k in ('merchant','goods_id','link')),'商品、店铺或链接与候选不符，请先核实')
        require(books.link_ok(selected['link']),'请使用已核实的商品链接')
        parsed=urlsplit(selected['link'])
        query=parse_qs(parsed.query)
        ids=query.get('goods_id',[])
        share=query.get('ps',[])
        valid_id=len(ids)==1 and ids[0].isdigit() and ids[0]==selected['goods_id']
        valid_share=not ids and len(share)==1 and re.fullmatch('[A-Za-z0-9_-]{6,100}',share[0]) and selected['goods_id']=='ps='+share[0] and parsed.hostname=='mobile.yangkeduo.com' and parsed.path in ('/goods.html','/goods2.html')
        require(valid_id or valid_share,'请先核对商品编号和原链接。分享参数只用于匹配原链接，不代表规格。')
        require(candidate.get('variant') and all(re.sub(r'\s+','',k).lower() in re.sub(r'\s+','',str(candidate['variant'])).lower() for k in specs),'已选规格与询价字段不一致，请先核对候选规格')
        if first:
            require(all(first['payload'][k]==v for k,v in selected.items()),'原询价商品或会话不符，禁止切换')
            require(((status.get('handoff') or {}).get('serial') or first['payload']['serial'])==serial,'请先核实并交接原设备')
        if first and first['receipts']:
            digest=first['digest']
            text=first['payload']['text']
        else:
            text='您好，请问这款商品（'+ '、'.join(specs)+'）每个规格单件打包后的外箱长宽高各是多少厘米？含包装毛重多少公斤？谢谢。'
            digest=self.freeze(b,job,serial,'first',dict(selected,text=text))['digest']
        plan=b.call('question-route',job,phase='first',digest=digest)
        return dict(plan,text=text,link=selected['link'],digest=digest,prepared_only=True)

    def freeze(self,b,job,serial,phase,packet):
        require(self.active(b,serial),'请先确认本批次询价')
        status=b.task(job)
        require(status['checkpoint'].get('quote_fields'),'请先保存已选规格及 quote_fields')
        if phase=='first':
            require(books.link_ok(packet['link']),'商品链接需来自拼多多')
            b.photo(job)
            packet['image_sha256']=b.rows[job]['image_sha256']
        else:
            require(status['checkpoint'].get('queue_state')=='followup','仅追问确认缺失的字段')
        packet.update(serial=serial,buyer=b.buyer)
        require(2<=len(packet['merchant'])<=80 and 2<=len(packet['conversation'])<=80,'请用可回读的完整商家名和会话名')
        require(len(packet['text'])<=200 and re.search('包装|外箱|毛重|尺寸|长宽高|备注|重量',packet['text']) and not re.search('https?://|转账|微信|付款|下单链接',packet['text']),'正文限简短包装咨询')
        return b.call('freeze',job,packet,phase=phase)

    def settle(self,b,job,serial,phase,segment,evidence,sent_at):
        file=b.proof(job,evidence)
        require(file.stat().st_mtime_ns>=self.sent.get((job,phase,segment),0),'不能使用发送前的截图对账')
        s=b.task(job)
        record=next(r for r in s['rounds'] if r['phase']==phase)
        require(((s['handoff'] or {}).get('serial') or record['payload']['serial'])==serial,'设备不符')
        require(evidence not in [v for r in s['rounds'] for v in r['receipts'].values()],'不同分段须单独核实新增气泡')
        result=b.call('settle',job,phase=phase,segment=segment,digest=record['digest'],serial=serial,evidence=evidence,sent_at=sent_at or None)
        result.update(wf.segment_status(phase,{**record['receipts'],segment:evidence},record['parts']))
        return result
