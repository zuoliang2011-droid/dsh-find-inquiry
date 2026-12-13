"""Conservative, local checks used by both the ledger and the phone worker."""
import re
import unicodedata
from decimal import Decimal


def normalized(value):
    return unicodedata.normalize('NFKC',str(value or '')).strip().casefold()


def identity(value):
    # Keep punctuation and internal word boundaries. Never match a substring.
    return ' '.join(unicodedata.normalize('NFC',str(value or '')).split())


def exact_chat(nodes, height, packet):
    merchant=identity(packet['merchant'])
    title=identity(packet['conversation'])
    if not merchant or not title or any(t in {'客服','官方客服','在线客服','店铺','聊天','咨询'} for t in (merchant,title)):
        return False
    headers={identity(n['label']) for n in nodes if n['kind'] in ('TextView','View','Button') and 0<=n['bounds'][1]<height*.18 and n['bounds'][3]<=height*.25}
    return merchant in headers and title in headers and not any(
        label!=merchant and merchant in label for label in headers if label!=title)


NUMBER=r'(?:[0-9]{1,8}(?:\.[0-9]{1,6})?)'
LENGTH={'mm':'.1','毫米':'.1','cm':'1','厘米':'1','公分':'1','m':'100','米':'100'}
MASS={'kg':'1','公斤':'1','千克':'1','g':'.001','克':'.001','斤':'.5'}


def decimal_text(value):
    return format(value.normalize(),'f')


def canonical(value):
    v=normalized(value)
    v=re.sub(r'(?<=\d)\s*[x×*]\s*(?=\d)','×',v)
    # A trailing unit on a dimensional tuple applies to every axis.
    def dimensions(m):
        return '×'.join(x+m[2] for x in m[1].split('×'))
    v=re.sub(r'(?<![\d.])('+NUMBER+r'(?:×'+NUMBER+r'){1,2})\s*('+'|'.join(LENGTH)+r')(?![a-z])',dimensions,v)
    units={**LENGTH,**MASS}
    def unit(m):
        u=m[2]
        return decimal_text(Decimal(m[1])*Decimal(units[u]))+('cm' if u in LENGTH else 'kg')
    v=re.sub(r'(?<![\d.])('+NUMBER+r')\s*('+'|'.join(sorted(units,key=len,reverse=True))+r')(?![a-z])',unit,v)
    return re.sub(r'\s+',' ',v).strip()


def same_specs(registered,selected):
    if not registered or not isinstance(selected,str):
        return False
    wanted=[canonical(s) for s in registered]
    if not all(wanted) or len(set(wanted))!=len(wanted):
        return False
    if len(wanted)==1:
        return wanted[0]==canonical(selected)
    choices=re.split(r'[、;；\n]',selected)
    return sorted(wanted)==sorted(canonical(s) for s in choices)


def mentions(text,spec):
    token=canonical(spec)
    if not token:
        return False
    return bool(re.search(r'(?<![a-z0-9.])'+re.escape(token)+r'(?![a-z0-9.])',canonical(text)))


def measure(raw,field):
    # Bare numbers in the typed columns use the contract units cm and kg.
    # Free text, ranges, estimates and partial dimensions belong in the reply.
    s=normalized(raw)
    if len(s)>96 or not s:
        return ''
    mass=field=='package_weight'
    units=MASS if mass else LENGTH
    if mass:
        s=re.sub(r'^(?:单件含包装毛重|含包装毛重|毛重)\s*[:：]?\s*','',s)
    else:
        s=re.sub(r'^(?:单件外箱|外箱|包装)(?:尺寸|长宽高)?\s*[:：]?\s*','',s)
    parts=[s] if mass else re.split(r'[x×*]',s)
    if len(parts)!=(1 if mass else 3):
        return ''
    fields=[]
    for part in parts:
        m=re.fullmatch(r'\s*('+NUMBER+r')\s*('+'|'.join(units)+r')?\s*',part)
        if not m or Decimal(m[1])<=0:
            return ''
        fields.append((Decimal(m[1]),m[2]))
    if not mass and any(u for _,u in fields) and not (all(u for _,u in fields) or (not fields[0][1] and not fields[1][1] and fields[2][1])):
        return ''
    values=[x*Decimal(units.get(u or fields[-1][1],'1')) for x,u in fields]
    return ' × '.join(decimal_text(value) for value in values)


def ambiguous_weight(reply):
    text=normalized(reply)
    if not re.search('净重|裸重|不含包装|不带包装|商品重|重量|单重|产品重|不含外箱',text):
        return False
    clean=re.sub('不含包装|不带包装','',text)
    return not re.search(r'毛重|(?:连|带|含)包装(?:的)?重|(?:打包|包装)后(?:的)?重',clean)


def confirmed_measure(item,field):
    value=measure(item.get(field),field)
    if not value:
        return ''
    # A numeric extraction must not turn an approximate statement into a fact.
    original=normalized(item.get('reply') or item.get('reason') or '')
    if field=='package_weight' and item.get('reply') and ambiguous_weight(original):
        return ''
    for part in re.split('[。；;，,！!？?\\n]',original):
        if not re.search('应该|可能|估摸|约|左右|大概|估计|估算|差不多|大致|未称|不确定|不清楚|不详|待确认|待文字|待核实|没称|查不到|无法提供|仅供参考',part):
            continue
        mass=bool(re.search(r'毛重|净重|重量|称重|公斤|千克|斤|\d\s*(?:kg|g|克)',part))
        length=bool(re.search(r'长宽高|尺寸|厘米|毫米|\d\s*(?:cm|mm|[×*x])',part))
        if (mass if field=='package_weight' else length) or not (mass or length):
            return ''
    return value


def packaging(item):
    result=dict(item)
    warnings=[]
    for key,label in [('package_size','外箱尺寸'),('package_weight','含包装毛重')]:
        raw=item.get(key)
        if not raw:
            continue
        result[key]=confirmed_measure(item,key)
        if not result[key]:
            warnings.append(label+'待核实，不能采用原数值 '+str(raw)[:96])
    if warnings:
        result['reason']=' · '.join(warnings)
        if not result.get('reply') and item.get('reason'):
            result['reason']+=' · 原说明（仅供核对）'+str(item['reason'])
    reply=str(result.get('reply') or '')
    if not result.get('package_weight') and ambiguous_weight(reply):
        result['reason']='商家只说明重量，未确认是否含包装。'+('外箱尺寸待核实。' if not result.get('package_size') else '')
    elif not result.get('package_weight') and re.search('约|左右|大概|估计|差不多',reply):
        result['reason']='商家给出的是估计值，精确毛重待核实。'+('单件外箱尺寸待补。' if not result.get('package_size') else '')
    return result
