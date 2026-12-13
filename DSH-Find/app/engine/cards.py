"""Product identity, target specification and guarded merchant-card controls."""
import re
import checks
from workflow import require

OPEN='可选规格'
PLUS={'更多功能','加号','+','＋','展开更多功能'}
OPTIONS={'选择规格','请选择规格','选规格','请选择款式','选择款式','选款式','规格选择','选择型号','规格','选择商品规格'}
SEND={'发送','发送商品','发送商品卡片','发送该商品','发送给商家','发送给客服','发给客服','发给商家'}
MENU={'商品','宝贝'}
STEPS={'enter_chat','open_plus','open_goods','open_specs','pick_spec','ask_specs'}
BAD=re.compile(r'http|www\.|付款|支付|下单|微信|转账|链接|复制口令|[\r\n]',re.I)


def spec_key(value):
    value=checks.normalized(value).replace('мм','mm').replace('см','cm').replace('х','x')
    value=re.sub(r'(?<![a-z])((?:x{0,3}|[2-9]x)[sml])\s*码',r'\1',value)
    value=re.sub(r'(?<=[a-z0-9米])\s*[x*]\s*(?=\d)','×',value)
    value=re.sub(r'(?<=\d)\s*(?:mm|cm|毫米|厘米)\s*(?=\d+\s*(?:mm|cm|毫米|厘米))',lambda m:m[0].strip()+'×',value)
    return re.sub(r'[\s,，、/]+','',checks.canonical(value))


def target_spec(source,fragment=''):
    # Old manifests stored the shipping template's 长/宽/高 in variant. These are not product options.
    col=str(source.get('variant') or '').strip()
    if re.match(r'^(?:包装|外箱|物流|包裹|打包)|^长\s*[:：].*宽\s*[:：].*高\s*[:：]',col) or col in ('无','不详','待核实','默认','未知','-','/','无规格'):
        col=''
    title=checks.normalized(source.get('title')).replace('мм','mm').replace('см','cm').replace('х','x')
    title=re.split('包装尺寸|外箱尺寸|物流尺寸|包裹尺寸',title)[0]
    parts=[]
    size=re.search(r'(?:размер|尺码|型号|size)\s*[:：=]?\s*((?:x{0,3}|[2-9]x)[sml])(?![a-z0-9])|(?<![a-z0-9])((?:x{0,3}|[2-9]x)[sml])\s*码',title)
    if size:
        parts.append((size[1] or size[2]).upper()+'码')
    elif (label:=re.search(r'(?<![a-z0-9])((?:x{1,3}|[2-9]x)[sml]|[sml])(?![a-z0-9])',title)):
        if not re.search(r'\d\s*$',title[:label.start()]):
            parts.append(label[1].upper()+'码')
    title=re.sub(r'(?<=\d)\s*([x×*])\s*[长宽高厚深]度?\s*',r'\1',title)
    for match in re.finditer(r'(?<![\d.])\d+(?:\.\d+)?(?:\s*[x×*]\s*\d+(?:\.\d+)?){1,2}\s*(?:mm|cm|毫米|厘米|公分|米|m)?|(?<![\d.])\d+(?:\.\d+)?\s*(?:厘米|公分|毫米|米|cm|mm|件套|只装|个装|片装|毫升|ml|升|l|瓦|w|вт|предметов|шт\.?|码|英寸|寸|头)(?![a-wyzа-я])',title):
        unit=re.sub(r'\s+','',match[0]).replace('вт','W').replace('предметов','件套').replace('шт.','件').replace('шт','件').replace('x','×')
        if parts and re.fullmatch(r'\d+(?:\.\d+)?(?:mm|cm|毫米|厘米)',unit) and re.fullmatch(r'\d+(?:\.\d+)?(?:mm|cm|毫米|厘米)',parts[-1]):
            parts[-1]+='×'+unit
        else:
            parts.append(unit)
    for color in re.findall(r'(?:米白|深灰|浅灰|深蓝|浅蓝|灰|白|黑|蓝|红|粉|橙|绿|紫|黄|银|金|原木)色',title):
        if not col or color not in col:
            parts.append(color)
    if fragment:
        require(isinstance(fragment,str) and fragment.strip() and fragment in source.get('title','') and len(fragment)<=64 and not BAD.search(fragment),'补充规格必须是商品名里真实的规格短语')
        parts.append(fragment.strip())
    target=col
    for part in parts:
        if spec_key(part)!=spec_key(target) and not checks.mentions(target,part):
            target=(target+' '+part).strip()
    return target or OPEN


def question(spec,title='',query=False):
    item='“'+title[:max(44,113-len(spec))]+'”' if query and title else '这款'
    if spec==OPEN:
        start=f'您好，{item}有哪些规格？我们想先估算运费，麻烦按规格分别告知'
    elif query:
        start=f'您好，{item}有“{spec}”这个规格吗？想核算运费，若没有请说明可选规格。麻烦按实际规格分别告知'
    else:
        start=f'您好，想核算一下运费，请问{item}“{spec}”的'
    return start+'单件打包后外箱长宽高（厘米）和含包装毛重（公斤），谢谢。'


def one(items,reason):
    require(len(items)==1,reason)
    return items[0]


def is_item(n,title):
    return checks.identity(n['label'])==checks.identity(title) and len(title)>=4


def hits(nodes,names):
    return [n for n in nodes if n['label'].strip() in names]


def center(n):
    l,t,r,b=n['bounds']
    return (l+r)//2,(t+b)//2


def contains(outer,inner):
    l,t,r,b=outer['bounds'];x,y=center(inner)
    return l<=x<r and t<=y<b


def control(nodes,names,reason):
    found=hits(nodes,names)
    # The app often exposes both a clickable container and its TextView.
    return one([n for n in found if n.get('click')] or found,reason)


def in_store(nodes,h,packet):
    if checks.exact_chat(nodes,h,packet):
        return True
    # Standalone picker pages can cover the store header. They must be reached from the
    # verified conversation and show the exact item, an explicit picker heading and no other store.
    headers=[n['label'] for n in nodes if n['bounds'][1]<.18*h and n['label']]
    return bool(any(v in OPTIONS|{'选择商品','发送商品','商品列表','我的足迹','最近浏览','商品'} for v in headers)
                and not any(re.search('店铺|旗舰店|专卖店|商店|客服|店$',v) and v not in (packet['merchant'],packet['conversation']) for v in headers)
                and not any(n['kind']=='EditText' and n['bounds'][1]>.45*h for n in nodes))


def item_area(nodes,h,packet):
    require(in_store(nodes,h,packet),'无法核实原会话或商品栏，禁止跨店发送')
    title=one([n for n in nodes if is_item(n,packet['title'])],'商品栏未找到唯一同名商品，请核对完整标题，不能按第一项发送')
    groups=[n for n in nodes if n['kind'] in ('LinearLayout','RelativeLayout','FrameLayout','ViewGroup','View') and contains(n,title)
            and n['bounds'][3]-n['bounds'][1]<h*.65 and any(contains(n,c) for c in hits(nodes,OPTIONS|SEND))]
    if groups:
        group=min(groups,key=lambda a:(a['bounds'][3]-a['bounds'][1])*(a['bounds'][2]-a['bounds'][0]))
        area=[n for n in nodes if contains(group,n)]
        require(not any(n['label'] in SEND and n.get('click') and n['bounds'][1]<title['bounds'][1]-.05*h for n in area),'发送按钮不属于当前商品行')
        return area
    require(not any(n['kind']=='EditText' for n in nodes),'当前仍显示聊天输入框，不能把聊天发送按钮当作商品卡按钮')
    # A picker displaying a single product may have one footer outside its item container.
    require(not any(len(n['label'])>=8 and n['label']!=packet['title'] and n['bounds'][1]>h*.15 and n['kind']=='TextView' and not n['label'].startswith(('已选','已选择','规格','请选择','¥','￥')) for n in nodes),'商品栏有多项，不能确认按钮归属')
    return nodes


def chosen(nodes):
    values=[]
    for n in nodes:
        v=n['label'].strip()
        m=re.match(r'^(?:已选择|已选|选中规格|已选规格)\s*[:：]?\s*(.+)$',v)
        if m:
            values.append(re.sub('^规格[:：]?','',m[1]).strip(' “"”'))
        elif (n.get('selected') or n.get('checked')) and v and v not in OPTIONS|MENU|SEND|{'最近浏览','全部','浏览记录','我的收藏'}:
            values.append(v)
    return list(dict.fromkeys(values))


def matches(values,spec):
    if spec==OPEN:
        return not values
    return bool(values) and (all(spec_key(v)==spec_key(spec) for v in values) or spec_key(' '.join(values))==spec_key(spec))


def identify(action,nodes,w,h,packet,option=''):
    require(not any(re.search(r'验证码登录|滑动验证|安全验证|提交订单|确认支付|请完成验证|正在加载|加载中|网络异常|加载失败|重新加载',n['label']) for n in nodes),'页面未就绪、需要验证或已转到交易，停止操作')
    if action=='enter_chat':
        require(any(is_item(n,packet['title']) for n in nodes) and hits(nodes,{'店铺','收藏','进店','进店逛逛'}) and not hits(nodes,PLUS),'商品主页或标题不符，请先比对原图与主页')
        return control(nodes,{'客服','联系客服'},'请在商品主页核对唯一客服入口')
    require(not any(n['kind']=='EditText' and n['label'].strip() for n in nodes),'有未清空的输入内容，请保留草稿，不打开或发送商品')
    if action in ('open_plus','open_goods'):
        require(checks.exact_chat(nodes,h,packet),'未核实原商家会话')
        editor=one([n for n in nodes if n['kind']=='EditText' and n['bounds'][1]>.4*h],'未核实客服输入框')
        if action=='open_plus':
            require(not hits(nodes,{'发送','发送消息'}),'输入框仍有发送入口，请先核对原会话')
            return one([n for n in hits(nodes,PLUS) if n['click'] and n['bounds'][0]>=editor['bounds'][2] and editor['bounds'][1]<=center(n)[1]<=editor['bounds'][3]],'请核对聊天输入框旁的加号')
        actions=[n for n in nodes if n['bounds'][1]>=editor['bounds'][3]]
        require(hits(actions,{'照片','拍摄','订单','相册'}),'请先在聊天框展开更多功能')
        return control(actions,MENU,'聊天菜单中未找到唯一的商品入口')
    area=item_area(nodes,h,packet)
    spec=packet['target']
    if action=='open_specs':
        return control(area,OPTIONS,'本商品没有明确的选规格入口，请核对商品栏')
    if action=='pick_spec':
        require(spec!=OPEN and option and spec_key(option) in [spec_key(x) for x in [spec,*re.split(r'[、,，/\s]+',spec)]],'该选项不属于原表规格，不能代选')
        require(not any(n.get('click') and n['label'] in SEND and contains(n,item) for item in hits(area,{option}) for n in area),'该选项会触发发送，不能当作普通选款')
        return one([n for n in area if n['label'] and spec_key(n['label'])==spec_key(option) and not n.get('selected') and not n.get('checked')],'规格不可选、已选或不唯一，请查看已选项')
    if action=='ask_specs':
        require(not any(n['label'] and spec_key(n['label'])==spec_key(spec) for n in area) and not (spec!=OPEN and matches(chosen(area),spec)),'已找到目标规格，请先选择并核对')
        return None
    require(matches(chosen(area),spec),'已选规格与原表不一致，未指定规格时禁止代选默认款')
    buttons=[n for n in hits(area,SEND) if n['click']]
    return one(buttons,'未找到属于当前商品的唯一发送按钮，禁止猜测发送')


def outgoing(nodes,w,h,packet,part):
    text=packet['title'] if part=='card' else packet['text']
    return sum(1 for n in nodes if n['kind'] in ('TextView','View','Button') and n['bounds'][1]>.1*h and n['bounds'][2]>=.78*w and n['bounds'][0]>.09*w
               and checks.identity(n['label'])==checks.identity(text))
