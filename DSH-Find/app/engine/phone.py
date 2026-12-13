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
import cards
import matching
import checks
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
    return ctypes.windll.user32.MessageBoxW(None,text,'AI 找图询价 · 请核对',0x10000|0x100|0x30|4)==6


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
            row=dict(label=text[:250],bounds=bounds,kind=kind,click=node.get('clickable')=='true',focus=node.get('focused')=='true')
            for flag in ('selected','checked'):
                if node.get(flag)=='true':row[flag]=True
            rows.append(row)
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


def gallery_cells(nodes,w,h):
    # Only the search camera has these tabs. Never use this in a merchant chat.
    labels={n.get('label') for n in nodes}
    if not {'我的相册','最近搜索','历史浏览'}<=labels or any(n.get('kind')=='EditText' for n in nodes):
        return {}
    edge=next(n['bounds'][3] for n in nodes if n.get('label')=='我的相册')
    cells={}
    for idx,node in enumerate(nodes[:180]):
        l,t,r,b=node['bounds']
        if not (node.get('click') and node.get('kind') in ('ImageView','ViewGroup','FrameLayout','RelativeLayout') and not node.get('label')):
            continue
        if 0<=l<r<=w and edge<=t<b<=h and w*.12<=r-l<=w*.38 and .55<=(b-t)/(r-l)<=1.05:
            if b-t>=(r-l)*.94 or b>=h-3:
                cells.setdefault((l,t,r,b),idx)
    return cells


def search_step(nodes,w,h):
    """Identify one non-transactional step to the image picker, or stop on ambiguity."""
    labels={n.get('label','').strip() for n in nodes}
    editors=[n for n in nodes if n['kind']=='EditText']
    if any(n.get('label','').strip() for n in editors) or any(re.search('确认支付|提交订单|确认订单|验证码|验证身份|请完成验证|登录后继续|发送给|退出应用',v) for v in labels):
        return 'blocked',None
    if gallery_cells(nodes,w,h):
        return 'album',None
    if {'我的相册','最近搜索','历史浏览'}<=labels:
        return 'loading',None
    if '搜图片同款' in labels or any('正在识别' in v for v in labels):
        return 'results',None
    home=[i for i,n in enumerate(nodes[:180]) if n.get('click') and n.get('label')=='首页' and n['bounds'][1]>.82*h and n['bounds'][0]<.24*w]
    if len(home)==1 and {'个人中心','聊天'}<=labels and not editors:
        bars=[n['bounds'] for n in nodes if n['kind']=='TextView' and n.get('label','').endswith('搜索') and n['bounds'][3]<.16*h]
        if len(bars)==1:
            _,t,r,b=bars[0]
            icons=[i for i,n in enumerate(nodes[:180]) if n['kind']=='ImageView' and n.get('click') and n.get('label','') in ('','相机','拍照搜同款','拍照')
                   and n['bounds'][0]>=max(r,.75*w) and n['bounds'][2]<=w and n['bounds'][1]<=(t+b)/2<n['bounds'][3] and n['bounds'][3]<.16*h]
            return ('camera',icons[0]) if len(icons)==1 else ('unknown',None)
        if '推荐' not in labels:
            return 'home',home[0]
        return 'unknown',None
    # A system back press may dismiss the keyboard before leaving the previous shop.
    if any('返回' in n.get('label','') and n['bounds'][2]<.25*w and n['bounds'][3]<.18*h for n in nodes):
        return 'back',None
    return 'unknown',None


def gallery_match(source,snapshot,cells):
    """Compare the visible portion of each center-cropped tile. Coordinates are per screen."""
    from PIL import Image,ImageChops,ImageOps,ImageStat
    if not cells:
        return None
    with Image.open(source) as im:
        src=ImageOps.exif_transpose(im).convert('RGB')
    reference={}
    scores=[]
    for (l,t,r,b),idx in cells.items():
        side=r-l
        if side not in reference:
            reference[side]=ImageOps.fit(src,(side,side))
        ref=reference[side].crop((0,0,side,min(side,b-t))).resize((24,20))
        if max(ImageStat.Stat(ref).stddev)<15:
            continue
        actual=snapshot.crop((l,t,r,t+min(side,b-t))).convert('RGB').resize((24,20))
        diff=sum(ImageStat.Stat(ImageChops.difference(actual,ref)).mean)/3
        scores.append((diff,idx,(l,t,r,b)))
    scores.sort()
    if not scores or scores[0][0]>11 or (len(scores)>1 and scores[1][0]-scores[0][0]<9):
        return None
    diff,idx,box=scores[0]
    return dict(target=idx,bounds=list(box),pixel_error=round(diff,2))


def packaging_reply(nodes,w,question):
    # Only short, quantitative inbound text below this exact outgoing question.
    # Never save the whole screen tree or other messages in the result table.
    anchors=[n['bounds'][3] for n in nodes if n['kind']=='TextView' and n['bounds'][2]>=.8*w and checks.identity(n['label'])==checks.identity(question)]
    if not anchors:
        return ''
    texts=[]
    for n in nodes:
        left,top,right,_=n['bounds']
        msg=n['label'].strip()
        if n['kind']!='TextView' or top<max(anchors) or left>=w*.25 or right>=w*.8 or len(msg)>100:
            continue
        if re.search(r'\d{7}|链接|电话|地址|微信|http|[￥¥]|元|下单|[?？]',msg):
            continue
        if re.search(r'\d\s*(?:kg|g|千克|公斤|克|斤|厘米|cm|mm|毫米|[x×*]\s*\d)',msg,re.I) and msg not in texts:
            texts.append(msg)
    return '；'.join(texts[:3])


def title_size(source):
    # Do not read packaging dimensions from the source workbook as an apparel size.
    title=checks.normalized((source or {}).get('title'))
    size=re.search(r'(?:размер|尺码|型号|size)\s*[:：=]?\s*(xxxs|xxs|xs|s|m|l|xl|xxl|xxxl|[2-9]xl)(?![a-z0-9])',title)
    return size[1].upper() if size else ''


def verify_selection(status,packet):
    cp=status['checkpoint']
    candidate=cp.get('candidate') or {}
    require(isinstance(candidate,dict) and all(packet.get(k) and str(packet[k])==str(candidate.get(k,'')) for k in ('merchant','goods_id')),'商品或店铺与候选不符，请先核实')
    if packet.get('route'):
        require(candidate.get('title')==packet['title'] and checks.same_specs([packet['target']],candidate.get('variant')),'原商品或规格发生变化，请核对记录')
    elif packet.get('link') or candidate.get('link'):
        require(packet.get('link')==candidate.get('link'),'商品链接与候选不符')
    require(checks.same_specs(cp.get('quote_fields'),candidate.get('variant')),'已选规格与登记规格不一致，请逐项核对尺寸、数量、颜色和配件')
    size=title_size(status.get('source'))
    if size:
        require(checks.mentions(candidate.get('variant'),size),f'原表要求 {size} 码，请保留目标尺码，不要只写商品名')
        require(candidate.get('sku_photo') or candidate.get('spec_status')=='requested',f'尚无选中 {size} 码的证据。核对同款后可将目标规格明确标为 requested 并先问是否有货')


class Phone:
    def __init__(self):
        self.scope=None
        self.screen=None
        self.bound=None
        self.sent={}
        self.card=None
        self.retried=set()
        self.checked_usb=None
        self.collect_replies=False

    def revoke(self):
        self.card=None
        self.collect_replies=False
        self.scope=None
        self.screen=None
        self.bound=None

    def enable(self,b,serial,collect_replies=False):
        self.revoke()
        require(serial,'请指定 USB 手机序列号')
        info=inspect_usb(serial)
        require(info['foreground']==APP and info.get('elements') and not info.get('verification'),'请先解锁并打开已登录的拼多多')
        require(not b.queue()['pause_reason'],'先核对并恢复暂停的批次')
        # enable_inquiry is the explicit, per-batch opt-in. Do not ask a second time.
        require(b.buyer and b.rows and b.key,'批次或买家信息缺失，无法启用询价')
        self.collect_replies=collect_replies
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
        cells=gallery_cells(nodes,w,h)
        labels={n['label'].strip() for n in nodes}
        empty=any(re.search('未找到.*商品|暂无.*结果|没有.*匹配',v) for v in labels)
        has_items=any(len(v)>9 and not re.search('正在识别|搜索中|加载中',v) for v in labels)
        results=('搜图片同款' in labels and not any(re.search('正在识别|搜索中|加载中',v) for v in labels)
                 and (empty or (has_items and len({'综合','销量','价格','品牌'} & labels)>=2)))
        album={'search_results':results}
        if picture or cells:
            snap=d.screenshot()
            require(d.app_current().get('package')==APP and snap.size==(w,h),'屏幕或前台应用变化，请重试')
            if picture:
                _,si,row=job.split(':')
                image=f's{si}-r{row}-{screen_id}.png'
                snap.save(b.evidence/image,'PNG')
                if not results and not cells and {'店铺','客服'}<=labels and any('商品评价' in v for v in labels):
                    album['product_evidence']=image
            if cells:
                matched=gallery_match(b.photo(job),snap,cells)
                album={'album_match':matched,'album_hint':'仅用 select_source 选择核实后的原图' if matched else '未找到唯一匹配。请展开相册或滑动后重新核实，不可猜测第一格'}
        self.screen=(screen_id,b.key,job,serial,nodes,w,h,time.monotonic())
        # Keep full nodes for local validation. The model needs coordinates once,
        # but not a screen full of redundant false flags and empty labels.
        visible=[dict({k:v for k,v in n.items() if v},target=i) for i,n in enumerate(nodes[:180])]
        if album.get('search_results') or album.get('product_evidence'):
            album['match_policy']=matching.policy(b,job,visible if results else ())
        return {'screen_id':screen_id,'width':w,'height':h,'nodes':visible,'truncated':len(nodes)>180,'evidence':image,**album}

    def check_screen(self,b,job,serial,screen_id):
        prev=self.screen
        require(prev and prev[:4]==(screen_id,b.key,job,serial) and time.monotonic()-prev[-1]<150,'请先获取本行最新屏幕')
        self.screen=None
        d=self.current(b,job,serial)
        nodes=point_nodes(d.dump_hierarchy())
        require(tuple(d.window_size())==prev[5:7] and nodes,'界面变化，请重新取屏')
        return d,nodes,prev[4],prev[5],prev[6]

    def open_search(self,b,job,serial,screen_id):
        # Each step is classified twice. Never touch an editor, an album tile or a shopping button.
        history=[]
        fresh=None
        waiting_for_album=False
        for _ in range(12):
            snap=self.screen
            require(snap and snap[:4]==(screen_id,b.key,job,serial) and time.monotonic()-snap[-1]<150,'请先获取本行最新屏幕')
            step,index=search_step(snap[4],snap[5],snap[6])
            if step in ('blocked','album','results'):
                break
            if waiting_for_album and history.count('wait')>=2:
                # A stale storefront can surface after leaving the previous conversation.
                # Recover once only if the editor is still empty and a back control is present.
                if step!='back' or history.count('camera')!=1 or not any(n['kind']=='EditText' and not n.get('label') for n in snap[4]):
                    break
                waiting_for_album=False
            if step=='loading' or waiting_for_album:
                if history.count('wait')>=2:
                    break
                time.sleep(.35)
                history.append('wait')
            else:
                if step=='unknown' or history.count(step)>={'back':6,'home':1,'camera':2}[step]:
                    break
                waiting_for_album=step=='camera'
                action='back' if step=='back' else 'tap'
                guard=b.first_pass(job,action)
                if guard:
                    return guard
                device,nodes,old,w,h=self.check_screen(b,job,serial,screen_id)
                require(search_step(nodes,w,h)==(step,index),'导航页面已变化，请重新取屏，不能沿用原控件')
                if action=='back':
                    device.press('back')
                else:
                    require(old[index]==nodes[index],'目标位置已变化，请重新取屏')
                    l,t,r,bottom=nodes[index]['bounds']
                    x,y=(l+r)//2,(t+bottom)//2
                    require(locate(old,x,y,w,h)==locate(nodes,x,y,w,h),'导航控件已变化，请重新取屏')
                    device.click(x,y)
                history.append(step)
            fresh=self.observe(b,job,serial,False)
            screen_id=fresh['screen_id']
        if fresh is None:
            fresh=self.observe(b,job,serial,False)
        step,_=search_step(self.screen[4],self.screen[5],self.screen[6])
        if step=='album':
            b.first_pass(job,'album_ready')
            if fresh.get('album_match'):
                b.first_pass(job,'album_match')
        result={**fresh,'route':history,'page':step,'next':fresh.get('album_hint') or '未核实到图搜相册，停止自动导航。请按本行最新屏幕检查，勿重复上传或盲选。'}
        if step=='blocked':
            result.update(next='当前有编辑内容、验证或交易页面，保留现场，暂停该行，不要继续点击')
        return result

    def card_step(self,b,job,serial,screen_id,action,item_title='',option='',matched=False,comparison=None):
        require(self.active(b,serial),'请先启用本批包装询价')
        if action=='enter_chat':
            require(isinstance(comparison,dict),'先读取 match_policy，并在 comparison 中提供原图与主页的具体共同特征')
        status=b.task(job)
        require(not b.queue()['pause_reason'] and not any(n.get('label') in ('发送失败','重新发送','正在发送') for n in (self.screen[4] if self.screen else [])),'存在暂停或未确认消息，请核对原会话')
        cp=status['checkpoint']
        require(not status['paused'] and cp.get('queue_state','ready')=='ready' and not cp.get('results') and not any(r['receipts'] for r in status['rounds']),'已有记录或本行不在待询价阶段，禁止重新发卡')
        key=(b.key,job,serial)
        d,nodes,old,w,h=self.check_screen(b,job,serial,screen_id)
        if action=='enter_chat':
            require(matched and 4<=len(item_title)<=180 and not cards.BAD.search(item_title),'先查看商品主页，核对原图、标题和款式，传 matched=true 和 item_title')
            require(status['budget'].get('source_selected') or cp.get('candidate',{}).get('product_photo'),'先核对本行原图与商品页')
            photo='s%s-r%s-%s.png'%(*job.split(':')[1:],screen_id)
            home=b.proof(job,photo)
            b.photo(job)
            facts,rules=matching.assess(b,job,item_title,comparison)
            packet={'title':item_title}
            ctx=dict(key=key,title=item_title,photo=photo,stage='chat',comparison=facts,home_hash=books.digest(home),policy=rules)
        else:
            ctx=self.card
            require(ctx and ctx['key']==key,'请先核对本行商品主页并进入客服，禁止借用旧会话')
            first=next((r for r in status['rounds'] if r['phase']=='first'),None)
            require(first and first['payload'].get('route')=='card','请在原店会话准备本行问题')
            packet=first['payload']
            verify_selection(status,packet)
            require(ctx['title']==packet['title'] and cp['candidate'].get('product_photo')==ctx['photo'],'候选与本次商品主页不符')
            require(ctx.get('comparison')==cp['candidate'].get('comparison') and ctx.get('policy')==cp['candidate'].get('match_policy'),'本行匹配核对已变动，不能替换商品核对依据')
            allowed={'open_plus':('chat',),'open_goods':('plus',),'open_specs':('goods',),'pick_spec':('goods','options','picked'),'ask_specs':('goods','options')}
            require(ctx['stage'] in allowed[action],'请按客服加号、商品、原表规格的顺序操作，不重复点击')
            if action=='open_plus':
                ctx['digest']=first['digest']
                ctx['prior_cards']=cards.outgoing(nodes,w,h,packet,'card')
            require(ctx.get('digest')==first['digest'],'询价内容已变，必须重新核实主页及会话')
        node=cards.identify(action,nodes,w,h,packet,option)
        require(node==cards.identify(action,old,w,h,packet,option),'页面已变化，请重新取屏')
        if action=='ask_specs':
            require(matched,'先核实未指定或列表无原表规格，不能按默认款发送')
            require(packet['target']==cards.OPEN or ctx['stage']=='options' or cards.hits(nodes,{'暂无该规格','该规格缺货','无此规格'}) or (cards.hits(nodes,cards.SEND) and not cards.hits(nodes,cards.OPTIONS)),'请先核实完整规格列表')
            photo='s%s-r%s-%s.png'%(*job.split(':')[1:],screen_id)
            b.proof(job,photo)
            draft={**packet,'route':'query','text':cards.question(packet['target'],packet['title'],True,cp['candidate'])}
            digest=self.freeze(b,job,serial,'first',draft)['digest']
            ctx.update(stage='query',digest=digest)
            b.checkpoint(job,status['version'],{'evidence':photo,'stage':'已核对同款，咨询可选规格和单件包装'})
            return dict(action=action,prepared_only=True,text=draft['text'],next_segment='text',instruction='仅返回原店聊天，核对商品和店名后输入该问题。不发送默认规格、卡片或链接。')
        x,y=cards.center(node)
        require(locate(old,x,y,w,h)==locate(nodes,x,y,w,h),'控件变化，禁止沿用原位置')
        hints={'enter_chat':('chat','核实原店完整会话名和历史记录，无已发记录才 prepare_question'),
               'open_plus':('plus','核对下方菜单商品入口，调用 open_goods'),
               'open_goods':('goods','核实本款标题，按原表规格 open_specs 或 pick_spec；原表无规格不能代选'),
               'open_specs':('options','选与原表一致的规格，若列表确实没有，核实后用 ask_specs'),
               'pick_spec':('picked','核对已选规格，仍有选项可继续 pick_spec。核实后用 submit(segment=card)')}
        self.card=None
        d.click(x,y)
        ctx['stage'],hint=hints[action]
        self.card=ctx
        return dict(action=action,instruction=hint,product_photo=ctx['photo'],item_title=ctx['title'],target_spec=cards.target_spec(status['source']))

    def send_card(self,b,job,serial,screen_id,d,nodes,old,w,h):
        ctx=self.card
        require(self.active(b,serial) and ctx and ctx['key']==(b.key,job,serial) and ctx['stage'] in ('goods','options','picked'),'请先从当前商品主页进入原店客服的加号、商品栏')
        status=b.task(job)
        record=next((r for r in status['rounds'] if r['phase']=='first'),None)
        require(record and record['digest']==ctx['digest'] and not record['receipts'] and not status['paused'] and status['checkpoint'].get('queue_state','ready')=='ready','已有发送尝试或状态变化，请核实原消息，勿重发')
        packet=record['payload']
        require(packet.get('route')=='card' and packet['serial']==serial and packet['buyer']==b.buyer,'原买家、路径或设备不符')
        verify_selection(status,packet)
        node=cards.identify('submit',nodes,w,h,packet)
        require(node==cards.identify('submit',old,w,h,packet),'发送控件变化，重新核对')
        x,y=cards.center(node)
        require(locate(old,x,y,w,h,True)==locate(nodes,x,y,w,h,True),'商品发送入口变化')
        name='s%s-r%s-%s.png'%(*job.split(':')[1:],screen_id)
        b.proof(job,name)
        candidate=status['checkpoint']['candidate']
        require(candidate['product_photo']==ctx['photo'],'主页证据已变')
        if packet['target']!=cards.OPEN:
            candidate=dict(candidate,spec_status='selected',sku_photo=name)
        b.checkpoint(job,status['version'],{'candidate':candidate,'evidence':name,'stage':'已核对商品栏，等待商品卡回执'})
        return self.commit_click(b,job,serial,d,x,y,record,'card',ctx['prior_cards'])

    def commit_click(self,b,job,serial,d,x,y,record,segment,prior):
        phase=record['phase']
        candidate=b.task(job)['checkpoint'].get('candidate') or {}
        if candidate.get('title'):
            matching.guard(b,job,candidate)
        args=dict(phase=phase,serial=serial,digest=record['digest'])
        b.call('authorize',job,**args,minutes=15)
        b.call('begin',job,**args,segment=segment,prior_bubbles=prior)
        self.sent[job,phase,segment]=time.time_ns()
        self.card=None
        try:
            d.click(x,y)
        except Exception as exc:
            raise ValueError('提交状态未知，必须核实原会话，禁止重发') from exc
        return {'attempted':True,'state':'reconcile','phase':phase,'segment':segment,'next':'读取新气泡截图，核实后才可 settle，禁止重发'}

    def act(self,b,job,serial,screen_id,action,x,y,phase,segment,*,target=None):
        if action=='upload':
            self.card=None
            self.current(b,job,serial)
            self.screen=None
            result=wf.check_devices(Args(action='upload',adb=ADB,serial=serial,image=b.photo(job),sha256=b.rows[job]['image_sha256']))
            try:
                fresh=self.observe(b,job,serial,False)
                result.update({k:fresh[k] for k in ('screen_id','width','height','nodes','truncated','album_match','album_hint') if k in fresh})
                result['next']=fresh.get('album_hint') or '用 open_search 和本行 screen_id 返回图搜相册，勿沿用上行会话或按文字搜商品。'
            except Exception:
                self.screen=None
                result['next']='已上传，禁止再次上传。请先重新读屏，如遇验证请本人处理。'
            return result
        d,nodes,old,w,h=self.check_screen(b,job,serial,screen_id)
        if action in ('draft','submit'):
            require(segment in ('card','text'),'商品链接和参考图仅保留历史回执，禁止发送')
            if segment=='card':
                require(action=='submit' and phase=='first','商品卡只能在原店商品栏单独提交，不输入草稿')
                return self.send_card(b,job,serial,screen_id,d,nodes,old,w,h)
        cells=gallery_cells(nodes,w,h) if action in ('tap','select_source') else {}
        selecting=action=='select_source'
        if selecting:
            require(cells and cells==gallery_cells(old,w,h),'图搜相册已变化，请重新取屏')
            action='tap'
            target=None
            x=y=-1
        selected=False
        if action in ('tap','submit'):
            if target is not None:
                require(0<=target<min(180,len(old)),'目标编号已失效，请使用最新屏幕的编号')
                node=old[target]
                require(node in nodes and (node['click'] or node['label'] or node['kind']=='ImageView'),'目标位置已变化，请重读页面')
                left,top,right,bottom=node['bounds']
                x,y=(left+right)//2,(top+bottom)//2
            elif action=='submit' and (x,y)==(-1,-1):
                buttons=[n for n in old if n['label']=='发送' and n['click'] and n['kind'] in ('Button','TextView','View') and n['bounds'][1]>h*.35]
                require(len(buttons)==1 and buttons[0] in nodes,'请核对唯一可见的发送按钮，勿反复提交')
                left,top,right,bottom=buttons[0]['bounds']
                x,y=(left+right)//2,(top+bottom)//2
            if action=='tap' and cells and y>=min(box[1] for box in cells):
                require(any(l<=x<r and t<=y<bottom for l,t,r,bottom in cells),'请展开相册后再匹配，不能点击未核实的缩略图')
            if cells and (selecting or any(l<=x<r and t<=y<bottom for l,t,r,bottom in cells)):
                require(cells==gallery_cells(old,w,h),'图搜相册已变化，请重新取屏')
                snap=d.screenshot()
                require(snap.size==(w,h) and d.app_current().get('package')==APP,'相册界面已变化，请重新核实')
                hit=gallery_match(b.photo(job),snap,cells)
                require(hit,'相册中没有唯一匹配的本行原图，请展开或滑动后重新核实')
                l,t,r,bottom=hit['bounds']
                require((x,y)==(-1,-1) or l<=x<r and t<=y<bottom,'所选缩略图与本行不符，已拦截。重新取屏后用 select_source 选原图')
                x,y=(l+r)//2,(t+bottom)//2
                selected=True
            require(0<=x<w and 0<=y<h,f'坐标超出当前原始屏幕 {w}×{h}，请重新读取后传 target 编号')
            labels=locate(nodes,x,y,w,h,action=='submit')
            require(labels==locate(old,x,y,w,h,action=='submit'),'目标控件发生变化，请重新核实')
            require(any(n in old for n in nodes if n['bounds'][0]<=x<n['bounds'][2] and n['bounds'][1]<=y<n['bounds'][3] and (n['click'] or n['label'] or n['kind']=='ImageView')),'目标位置已变化')
        if action=='tap':
            require(not any(t in cards.PLUS or t in ('客服','联系客服') for t in labels),'从已核对的商品主页用 enter_chat、open_plus 进入客服商品栏')
            if cards.hits(nodes,cards.PLUS) and any(t in cards.MENU for t in labels):
                raise ValueError('聊天商品入口请用 open_goods')
            if self.card and self.card['stage'] in ('goods','options','picked'):
                raise ValueError('商品栏仅可用专用选款和商品卡提交动作')
            d.click(x,y)
            if selected:
                return {'action':'select_source','source_selected':True,'verify':'已点中与本行原图一致的缩略图，请核实图搜结果'}
            if any(t.strip()=='复制链接' for t in labels):
                try:
                    # Treat the system clipboard as a candidate, never as a verified product.
                    time.sleep(.20)
                    link=read_product_link(d)
                    last=getattr(self,'last_link',None)
                    if last and last[0]!=job and last[1]==link['link']:
                        raise ValueError('不能沿用上一行链接')
                    self.last_link=(job,link['link'])
                    return link
                except Exception:
                    return {'action':'tap','link_pending':True,'verify':'尚未取得唯一链接，仅重读剪贴板，不重复点击'}
        elif action=='back':
            if self.card and self.card['stage']!='query':self.card=None
            d.press('back')
        elif action in ('up','down'):
            a,c=(.70,.32) if action=='up' else (.32,.70)
            d.swipe(w//2,int(h*a),w//2,int(h*c),duration=.36)
        elif action=='product_link':
            link=read_product_link(d)
            last=getattr(self,'last_link',None)
            require(not last or last[0]==job or last[1]!=link['link'],'疑似沿用上一行链接，请重新核对商品，不重复询价')
            self.last_link=(job,link['link'])
            return link
        elif action in ('draft','submit'):
            require(self.active(b,serial),'当前启动未启用此买家、设备和批次的询价')
            status=b.task(job)
            require(status['checkpoint'].get('queue_state')!='no_match','未找到合适的商品，不发送询价')
            record=next((r for r in status['rounds'] if r['phase']==phase),None)
            require(record and record['payload']['buyer']==b.buyer,'请先冻结对应发送包')
            guidance=wf.segment_status(phase,record['receipts'],record['parts'])
            require(guidance['next_segment']==segment,guidance['hint']+'。请核实原会话，不要重复发送。')
            packet=record['payload']
            require(checks.exact_chat(nodes,h,packet) and checks.exact_chat(old,h,packet),'顶部未核实完整店名与会话，请返回原商家聊天页重新读屏，勿重复发送')
            require(not cards.BAD.search(packet['text'].replace('\n','')),'不允许向商家发送链接或非询价文字')
            if phase=='first':
                require(packet.get('route') in ('card','query'),'旧首包只保留历史回执，勿补发链接、卡片或正文')
                verify_selection(status,packet)
                candidate=status['checkpoint']['candidate']
                require(packet['text']==cards.question(packet['target'],packet['title'],packet['route']=='query',candidate),'询价内容发生变化，停止发送')
                if packet['route']=='query':
                    require(self.card and self.card['key']==(b.key,job,serial) and self.card['stage']=='query' and self.card['digest']==record['digest'],'请从本款商品栏重新核实缺少的规格')
                    entry=cards.PLUS if action=='draft' else {'发送'}
                    require(not cards.hits(nodes,cards.OPTIONS|cards.MENU) and cards.hits(nodes,entry) and (any(cards.is_item(n,packet['title']) for n in nodes) or packet['title'] in packet['text']),'请返回能核实本款的原店对话，不能串款')
                else:
                    require(record['receipts'].get('card'),'商品卡回执未确认，不能发送正文')
            else:
                require(not self.collect_replies and not status['checkpoint'].get('collect_status') and status['checkpoint'].get('queue_state')=='followup','回访期间禁止发送')
            editors=[n for n in nodes if n['kind']=='EditText']
            require(len(editors)==1,'请先核对原会话输入框')
            if action=='draft':
                require(editors[0]['focus'],'请先点中原会话输入框')
                require(editors[0]['label'] in ('',packet['text']),'输入框已有其他草稿，不能覆盖')
                d(focused=True,className='android.widget.EditText').set_text(packet['text'])
                return {'draft':True,'verify':'请重新读屏逐字核对，尚未发送'}
            require(editors[0]['label']==packet['text'],'请核对原聊天框中的包装正文，内容不一致时禁止提交')
            send=cards.control(nodes,{'发送'},'请核对唯一的正文发送按钮')
            require(send['bounds'][0]<=x<send['bounds'][2] and send['bounds'][1]<=y<send['bounds'][3],'未命中原聊天的发送按钮')
            return self.commit_click(b,job,serial,d,x,y,record,'text',cards.outgoing(nodes,w,h,packet,'text'))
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
        selected={k:str(packet.get(k) or candidate.get(k) or '') for k in ('merchant','link','goods_id')}
        selected['conversation']=str(packet.get('conversation') or '')
        require(selected['conversation'].strip(),'请提供本次实屏核实的完整会话标题')
        verify_selection(status,selected)
        # A saved link is an internal reference only. The delivery packet never contains a URL.
        require(not selected['link'] or books.link_ok(selected['link']),'请核对留存的商品地址')
        parsed=urlsplit(selected['link'])
        query=parse_qs(parsed.query,keep_blank_values=True)
        ids=query.get('goods_id',[])
        share=query.get('ps',[])
        valid_id=len(ids)==1 and ids[0].isascii() and ids[0].isdigit() and ids[0]==selected['goods_id']
        valid_share=(not ids and len(share)==1 and re.fullmatch('[A-Za-z0-9_-]{6,100}',share[0])
                     and selected['goods_id']=='ps='+share[0] and parsed.netloc.lower()=='mobile.yangkeduo.com'
                     and parsed.path in ('/goods.html','/goods1.html','/goods2.html') and not parsed.fragment)
        require(not selected['link'] or valid_id or valid_share,'内部商品编号和链接不一致，请核对已留存的证据')
        selected.pop('link')
        if first and first['receipts']:
            require(all(first['payload'][k]==v for k,v in selected.items()),'原询价商品或会话不符，禁止切换')
            require(((status.get('handoff') or {}).get('serial') or first['payload']['serial'])==serial,'请先核实并交接原设备')
            require(not any(v is None for v in first['receipts'].values()),'回执待核实，禁止重复准备或提交')
            require(first['payload'].get('route')=='card' and first['receipts'].get('card') and not first['receipts'].get('text'),'已发送过消息，保留原会话，不重发链接、商品卡或正文')
            digest=first['digest']
            text=first['payload']['text']
            plan=wf.segment_status('first',first['receipts'],first['parts'])
        else:
            require(cp.get('queue_state','ready')=='ready' and not cp.get('results'),'有原始记录或本行已结束，不自动发问')
            title=candidate.get('title','')
            require(4<=len(title)<=180 and not cards.BAD.search(title),'请保留本行商品主页的完整标题')
            require(len(specs)==1,'请按本行需要询问的款式核实规格组合')
            spec=next(iter(specs))
            require(cards.spec_key(spec)==cards.spec_key(cards.target_spec(status['source'],candidate.get('spec_basis',''))),'规格与原表要求不符。未指定时请询问可选规格，不选默认款')
            text=cards.question(spec,title,candidate=candidate)
            digest=self.freeze(b,job,serial,'first',dict(selected,title=title,target=spec,route='card',text=text))['digest']
            plan={'next_segment':'card','target_spec':spec,'next_action':'open_plus','hint':'先核实店名与已问记录，点加号、商品，核对商品与规格后发卡。不发链接。'}
        snap=self.screen
        context={}
        if snap and snap[1:4]==(b.key,job,serial) and time.monotonic()-snap[-1]<150 and checks.exact_chat(snap[4],snap[6],selected):
            context['screen_id']=snap[0]
            inputs=[(i,n) for i,n in enumerate(snap[4][:180]) if n['kind']=='EditText']
            if len(inputs)==1:
                index,editor=inputs[0]
                context.update(input_target=index,input_focused=bool(editor.get('focus')))
        return dict(plan,text=text,digest=digest,prepared_only=True,phase='first',**context)

    def prepare_followup(self,b,job,serial,packet):
        """Prepare a single missing-field question. This never clicks or sends."""
        require(self.active(b,serial),'请先启用本批询价')
        status=b.task(job)
        cp=status['checkpoint']
        if cp.get('collect_status') or cp.get('queue_state')!='followup' or status['paused']:
            return dict(prepared_only=True,next_segment=None,next='保留已取得的回复。当前为只读、暂停或未登记追问，禁止发送，不重复准备。')
        first=next((r for r in status['rounds'] if r['phase']=='first'),None)
        require(first and first['receipts'].get('text'),'首轮正文未核实，不可追问')
        require(not any(r['receipts'] for r in status['rounds'] if r['phase']=='followup'),'已有追问记录，先核对原会话，勿重发')
        original=first['payload']
        require(packet.get('conversation')==original['conversation'] and all(packet.get(k,original[k])==original[k] for k in ('merchant','goods_id')),'请核对首轮原商家及会话')
        fields=cp.get('reply_fields') or cp.get('quote_fields') or {}
        require(len(fields)==1,'多规格追问须先逐项核对缺失字段')
        spec=next(iter(fields))
        if spec==cards.OPEN:
            return dict(prepared_only=True,next_segment=None,next='尚未明确款式，不把多款的包装数据当作同一规格追问，请按实际回复分款保留')
        item=cp.get('results',{}).get(spec,{})
        require(item.get('reply_photo') and item.get('reply'),'请先保存原商家回复和截图')
        b.proof(job,item['reply_photo'])
        missing=[k for k in cards.QUESTIONS if k in fields[spec] and not checks.confirmed_measure(item,k)]
        if not missing:
            return dict(prepared_only=True,next_segment=None,next='包装数据已齐，无需追问')
        text=cards.supplement(spec,missing)
        target={k:original[k] for k in ('merchant','conversation','goods_id')}
        result=self.freeze(b,job,serial,'followup',dict(target,text=text))
        return dict(result,prepared_only=True,next_segment='text',text=text,phase='followup')

    def freeze(self,b,job,serial,phase,packet):
        require(self.active(b,serial),'请先确认本批次询价')
        status=b.task(job)
        require(status['checkpoint'].get('quote_fields'),'请先保存已选规格及 quote_fields')
        if phase=='first':
            require(packet.get('route') in ('card','query') and 'link' not in packet,'不允许发送商品链接，请核对主页后从聊天商品栏选款')
            b.photo(job)
            packet['image_sha256']=b.rows[job]['image_sha256']
        else:
            require(not self.collect_replies and not status['checkpoint'].get('collect_status'),'只读回访不发送追问')
            require(status['checkpoint'].get('queue_state')=='followup','仅追问确认缺失的字段')
        packet.update(serial=serial,buyer=b.buyer)
        require(2<=len(packet['merchant'])<=80 and 2<=len(packet['conversation'])<=80,'请用可回读的完整商家名和会话名')
        require(len(packet['text'])<=200 and re.search('包装|外箱|毛重|尺寸|长宽高|备注|重量',packet['text']) and not re.search('https?://|转账|微信|付款|下单链接',packet['text']),'正文限简短包装咨询')
        return b.call('freeze',job,packet,phase=phase)

    def settle(self,b,job,serial,phase,segment,evidence,sent_at):
        file=b.proof(job,evidence)
        s=b.task(job)
        record=next((r for r in s['rounds'] if r['phase']==phase),None)
        pending=[part for part,proof in (record or {}).get('receipts',{}).items() if proof is None]
        require(record and pending==[segment],'本段未尝试或已确认，不能重复确认。'+('当前待核对 segment='+pending[0]+'，请核实本段截图，勿重发' if len(pending)==1 else '请读取原行状态'))
        started=max(record.get('attempt_ns',{}).get(segment,0),self.sent.get((job,phase,segment),0))
        require(file.stat().st_mtime_ns>=started,'不能使用发送前的截图对账，请在原会话核实新消息，勿重发')
        snap=self.screen
        require(snap and snap[1:4]==(b.key,job,serial) and file.name.endswith('-'+snap[0]+'.png') and time.monotonic()-snap[-1]<150,'请在原商家会话重新截图，核对新消息后再确认，勿重发')
        require(checks.exact_chat(snap[4],snap[6],record['payload']),'截图中未核实原商家会话，勿重发')
        prior=s['budget'].get('before_'+phase+'_'+segment)
        if record['payload'].get('route') or prior is not None:
            require(prior is not None and cards.outgoing(snap[4],snap[5],snap[6],record['payload'],segment)>prior,'未核实本次新增的己方气泡，保留待对账，不能重发')
            require(not any(re.search('发送失败|重新发送|正在发送|消息未发出',n['label']) for n in snap[4]),'回执未确认，保留待核对，不能重发')
        if not started:
            require(confirm('这条旧任务没有保留发送时间。\n请在原会话核实本段确有新增消息。选择否将继续保留待核对状态，不能重发。\n\n已确认该段消息确实发出吗？'),'旧任务缺少发送时间，已保留待核对状态')
        require(((s['handoff'] or {}).get('serial') or record['payload']['serial'])==serial,'设备不符')
        require(evidence not in [v for r in s['rounds'] for v in r['receipts'].values()],'不同分段须单独核实新增气泡')
        if started and phase=='first' and segment=='text':
            # Use the recorded device action, never an inferred date from a model.
            sent_at=wf.datetime.fromtimestamp(started/1e9,wf.timezone.utc).isoformat()
        grouped=self.active(b,serial) and getattr(self,'collect_replies',False)
        result=b.call('settle',job,phase=phase,segment=segment,digest=record['digest'],serial=serial,evidence=evidence,sent_at=sent_at or None,collect=grouped)
        result.update(wf.segment_status(phase,{**record['receipts'],segment:evidence},record['parts']))
        result['screen_id']=snap[0]
        if not result['next_segment']:
            q=b.queue()
            result['next_job']=(q['next'] or {}).get('job')
            result['next_action']=(q['next'] or {}).get('action') or 'export'
            result['next']='本组已满，按 schedule_plan 只读收集，禁止追问' if result.get('collection_due') else '本段已核实，先处理下一原行。不要停留等待回复或再次发问。'
        return result
