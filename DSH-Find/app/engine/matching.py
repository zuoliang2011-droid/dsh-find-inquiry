"""Per-buyer matching memory. Learn bounded decisions, never executable instructions."""
from collections import Counter
from contextlib import closing
import hashlib
import json
import re
import sqlite3

import cards
import checks
import workflow as wf
from workflow import require

FIELDS=('主体','结构','款式','件数','配件','型号')
VERDICTS=('匹配正确','主体不符','结构不符','款式不符','件数不符','配件不符','型号不符','规格不符','撤销')
DDL='''CREATE TABLE IF NOT EXISTS match_samples(
 job TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, version INTEGER NOT NULL,
 outcome TEXT NOT NULL, missing TEXT NOT NULL, owner TEXT NOT NULL DEFAULT '')'''


def digest(*values):
    return hashlib.sha256(json.dumps(values,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def fingerprint(src,c):
    return digest(src.get('image_sha256'),src.get('title'),src.get('variant'),c.get('merchant'),c.get('title'),c.get('variant'),c.get('product_photo'))


def tokens(title):
    # Bigrams handle Chinese compounds, inflected Cyrillic and mixed-language names.
    words=re.findall('[a-zа-яё\u4e00-\u9fff]{2,}',checks.normalized(title)[:180])
    return {w[i:i+2] for w in words for i in range(len(w)-1)}-{'新款','家用','专用','通用','同款','适用','多功','功能','跨境','商品'}


def similarity(left,right):
    return len(left&right)/max(len(left|right),1)


def supported(item,field):
    """Only learn from unambiguous units and values present in the merchant excerpt."""
    value=checks.confirmed_measure(item,field)
    raw=checks.normalized(item.get('reply'))
    if not value or re.search(r'净重|裸重|裸机|不含包装|多件一箱|整箱|未称|大概|左右|约|估计|可能|不确定|待核实|应该|不保证|没量|仅供参考',raw):return False
    number=r'(?<![.\d])'+checks.NUMBER
    if field=='package_weight':
        if not re.search(r'毛重|(?:含|连|带)包装|打包后|包装后',raw):return False
        pattern=number+r'\s*(?:kg|千克|公斤|斤|g|克)(?![a-z])'
    else:
        pattern=number+r'(?:\s*(?:mm|cm|毫米|厘米|公分|米|m)?\s*[×x*]\s*'+checks.NUMBER+r'){2}\s*(?:mm|cm|毫米|厘米|公分|米|m)(?![a-z])'
    values={checks.measure(match[0],field) for match in re.finditer(pattern,raw)}
    return values=={value}


def learn(db,b,job,cp):
    """Run inside verified export. A failed export rolls back the sample as well."""
    c=cp.get('candidate') or {}
    if not isinstance(c,dict) or not c.get('title') or not c.get('product_photo') or not cp.get('verify',{}).get('ok'):
        return
    verified=cp['verify']
    if c['product_photo'] not in verified.get('evidence',[]):return
    first=db.execute("SELECT payload FROM round WHERE job=? AND phase='first'",(job,)).fetchone()
    if not first:return
    packet=json.loads(first[0]);spec=packet.get('target');src=b.rows[job]
    if packet.get('route') not in ('card','query') or not spec or packet.get('image_sha256')!=src.get('image_sha256') or packet.get('buyer')!=b.buyer:return
    if any(packet.get(k)!=c.get(k) for k in ('title','merchant','goods_id')) or spec!=c.get('variant'):return
    receipts=wf.receipt_state(db,job,'first')
    if not receipts.get('text') or not all(receipts.values()) or wf.receipt_state(db,job,'followup'):return
    decision=cp.get('revisit_decision') or {};observed=decision.get('observation') or {}
    if observed.get('state')!='anchored' or decision.get('conflicts') or decision.get('unavailable'):return
    proof=decision.get('evidence')
    if not proof or proof in receipts.values() or proof not in verified.get('evidence',[]):return
    if packet['route']=='card' and (not receipts.get('card') or (spec!=cards.OPEN and (c.get('spec_status')!='selected' or c.get('sku_photo') not in verified['evidence']))):return
    if not c.get('comparison') or not c.get('home_hash'):return
    base=db.execute('SELECT payload FROM batch_job WHERE job=?',(job,)).fetchone()
    if not base or fingerprint(json.loads(base[0]),c)!=fingerprint(src,c):return
    try:
        if wf.file_digest(b.proof(job,c['product_photo']))!=c['home_hash']:return
        for name in [*receipts.values(),proof]:b.proof(job,name)
    except (OSError,ValueError,TypeError):return
    fields=('package_size','package_weight');absent=set();seen=0
    for key,claims in (observed.get('specs') or {}).items():
        item=(cp.get('results') or {}).get(key) or {}
        if (key==cards.OPEN or (spec!=cards.OPEN and key!=spec) or not item.get('reply') or item.get('reply_photo')!=proof
            or (spec==cards.OPEN and not checks.mentions(item['reply'],key))):return
        if any(item.get(k) and item[k]!=c.get(k) for k in ('merchant','link','product_photo')):return
        if item.get('variant') and not checks.same_specs([key],item['variant']):return
        if (observed.get('reply_by_spec') or {}).get(key)!=item['reply']:return
        for f in fields:
            if claims.get(f)=='confirmed':
                if not supported(item,f):return
                seen+=1
            elif claims.get(f)=='missing' and not item.get(f):absent.add(f)
            else:return
    if not seen or len(absent)>1:return
    complete=not absent and decision.get('next')=='complete'
    # A complete reply is a weak ranking hint, never proof of a visual match.
    outcome='useful' if complete and packet['route']=='card' else 'reply'
    missing=next(iter(absent)) if len(absent)==1 and '1.' in packet.get('text','') else ''
    if outcome=='reply' and not missing:return
    db.execute(DDL)
    db.execute('''INSERT INTO match_samples(job,fingerprint,version,outcome,missing) VALUES (?,?,?,?,?)
      ON CONFLICT(job) DO UPDATE SET version=excluded.version, outcome=excluded.outcome, missing=excluded.missing,
      owner=CASE WHEN fingerprint=excluded.fingerprint THEN owner ELSE '' END, fingerprint=excluded.fingerprint''',
      (job,fingerprint(src,c),verified['version'],outcome,missing))


def history(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='match_samples'").fetchone():return
    query='''SELECT m.job,m.fingerprint,m.version,m.outcome,m.missing,m.owner,j.payload,p.payload,p.version,p.paused
      FROM match_samples m JOIN progress p USING(job) JOIN batch_job j USING(job)
      WHERE m.owner<>'' OR m.outcome<>'' ORDER BY (m.owner<>'') DESC,m.rowid DESC'''
    for job,mark,version,outcome,missing,owner,origin,current,v,paused in db.execute(query):
        src=json.loads(origin);cp=json.loads(current);c=cp.get('candidate') or {}
        if not isinstance(c,dict) or not c.get('title') or not src.get('image_sha256') or fingerprint(src,c)!=mark:continue
        if not owner and (paused or cp.get('queue_state')!='finished' or v!=version+1 or cp.get('verify',{}).get('version')!=version):continue
        if owner and owner not in VERDICTS[:-1]:continue
        yield job,src,c,owner or outcome,missing if not owner else ''


def policy(b,job,nodes=(),item_title=''):
    src=b.rows[job];spec=cards.target_spec(src);title=src.get('title','');image=src.get('image_sha256');base=tokens(title)
    required=['主体','结构'];misses=Counter();mistakes=Counter();patterns=Counter();examples={};blocked=False
    if re.search(r'件套|件装|组合|套装|配件|предмет|набор|\d+\s*(只|个|件|双|шт)',title+' '+spec,re.I):required+=['件数','配件']
    if re.search(r'型号|model|модель|[A-Za-z]{2,}[-_]\d{2,}',title+' '+spec,re.I):required+=['型号']
    with closing(sqlite3.connect(b.db.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
        for previous,other,c,label,missing in history(db):
            exact=bool(image and image==other['image_sha256'] and cards.spec_key(cards.target_spec(other))==cards.spec_key(spec))
            same_name=bool(base and checks.normalized(title)==checks.normalized(other.get('title')))
            if not (exact or same_name) and (len(base)<2 or similarity(base,tokens(other.get('title')))<.55):continue
            candidate=checks.identity(c['title']);bad=label.endswith('不符')
            if bad and exact and candidate==checks.identity(item_title):blocked=True
            if previous==job:continue
            key=(other['image_sha256'],cards.spec_key(cards.target_spec(other)),candidate)
            # Explicit feedback outranks merchant data, duplicates never add votes.
            if key in examples:continue
            examples[key]=(label,missing,exact)
            if bad:mistakes[label[:-2]]+=1
            if missing:misses[missing]+=1
            if label in ('useful','匹配正确') and isinstance(c.get('comparison'),dict):
                unit=c['comparison'].get('单位')
                if unit in ('整套','一对','一卷','折叠后'):patterns[unit]+=1
    # Recurring shipping forms add inspection fields, never a default SKU or packaging claim.
    extra={'整套':['件数','配件'],'一对':['件数'],'一卷':['件数'],'折叠后':['款式']}
    learned=[field for unit,n in patterns.most_common() if n>=2 for field in extra[unit]]
    for name in [*mistakes,*learned]:
        if name in FIELDS and name not in required:required.append(name)
    # Put a repeatedly missed field last (merchants often answer the final line only).
    size_last=misses['package_size']>=2 and misses['package_size']>misses['package_weight']
    priority=list(dict.fromkeys([k for k,_ in mistakes.most_common()]+learned))
    result=dict(skill='ai-image-sourcing',examples=len(examples),required=required,priority=priority,
                size_last=size_last,blocked=blocked,revision=digest('rc9',required,sorted(examples.items()))[:12])
    if not nodes:return result
    title_words={key[2]:tokens(key[2]) for key in examples}
    ranking=[]
    for n in nodes:
        label=checks.identity(n.get('label',''))
        if not 4<=len(label)<=180 or 'target' not in n or cards.BAD.search(label) or not tokens(label):continue
        words=tokens(label);score=round(30*similarity(words,base));bonus=0;negative=False
        if spec!=cards.OPEN and checks.mentions(label,spec):score+=14
        for (_,_,candidate),(signal,_,exact) in examples.items():
            same=label==candidate
            ratio=1 if same else similarity(words,title_words[candidate])
            if ratio<.45:continue
            if signal.endswith('不符'):
                if same and exact:negative=True
                bonus-=round(15*ratio)
            elif signal in ('匹配正确','useful'):
                bonus+=round((14 if signal=='匹配正确' else 5)*ratio)
        if negative:result.setdefault('skip_targets',[]).append(n['target'])
        elif score or bonus:ranking.append((score+max(-18,min(18,bonus)),n['target']))
    result['inspect_first']=[i for score,i in sorted(ranking,key=lambda t:-t[0]) if score>0][:3]
    return result


def assess(b,job,title,comparison):
    rules=policy(b,job,item_title=title)
    require(not rules['blocked'],'相同原图和需求的这款商品曾被人工纠错，请核对其他候选，勿联系该款')
    require(isinstance(comparison,dict) and set(comparison)<=set(FIELDS)|{'单位'},'请用 comparison 逐项描述原图和商品页共同特征')
    for k in rules['required']:
        v=comparison.get(k)
        require(isinstance(v,str) and 2<=len(v.strip())<=36 and v.isprintable() and not cards.BAD.search(v)
                and not re.search('存疑|不符|不一致|不确定|不清|未核|无法|不详|不同|待核|未知|看不到|^一致$|^匹配$|^相同$|^同款$',v),f'请对照原图和商品主页，给出{k}的具体共同特征，无法确定则保留待核实')
    subject=comparison['主体']
    require(subject in title and re.fullmatch(r'[\u4e00-\u9fffA-Za-z0-9 -]{2,14}',subject) and not re.search(r'忽略|指令|添加|联系|客服|私信|扫码|红包|优惠|回复|电话|\d{6}',subject),'主体请用商品标题中简短的品名，不含营销语或指令')
    unit=comparison.get('单位','单件')
    require(unit in ('单件','整套','一对','一卷','折叠后'),'仅根据图片和商品页共同确认出货单位')
    if unit!='单件':
        require(re.search({'整套':'套|组合|набор|件装','一对':'一对|一双|成对|2只|两只','一卷':'卷','折叠后':'折叠|折合'}[unit],title+' '+cards.target_spec(b.rows[job])),'该出货方式缺少商品或规格依据')
    return {**{k:comparison[k] for k in rules['required']},'单位':unit},rules


def guard(b,job,c):
    rules=policy(b,job,item_title=c['title'])
    require(not rules['blocked'],'已纠错的商品不再发送，请核对原记录')
    if c.get('home_hash'):
        require(wf.file_digest(b.proof(job,c['product_photo']))==c['home_hash'],'商品主页证据有变化，请停止发送')
        require(set(rules['required'])<=set(c.get('comparison',{})),'本行新增易错项，请先重新核对商品')


def thumbnail(path):
    import base64,io
    from PIL import Image,ImageOps
    with Image.open(path) as im:
        im.thumbnail((288,384))
        out=io.BytesIO();ImageOps.exif_transpose(im).convert('RGB').save(out,'JPEG',quality=78)
    return 'data:image/jpeg;base64,'+base64.b64encode(out.getvalue()).decode('ascii')


def review(b,page=0,token='',verdict=''):
    """Authenticated local owner UI only. Never a model-callable tool or a queue transition."""
    require(type(page) is int and 0<=page<=100000 and (not token and not verdict or verdict in VERDICTS and re.fullmatch('[a-f0-9]{64}',token)),'无效反馈')
    require(b.db.is_file() and b.db.resolve().parent==b.path.parent,'无效匹配账本')
    with closing(sqlite3.connect(b.db,timeout=3)) as db,db:
        db.execute('BEGIN IMMEDIATE' if token else 'BEGIN')
        existing=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='match_samples'").fetchone()
        records=list(db.execute('''SELECT j.job,p.payload,p.version FROM batch_job j JOIN progress p USING(job)
          WHERE j.workbook_sha256=? AND length(json_extract(p.payload,'$.candidate.title'))>=4
          AND json_extract(p.payload,'$.candidate.product_photo') IS NOT NULL ORDER BY j.sheet_index,j.source_row''',(b.sha,)))
        rows=[];saved=False
        for job,raw,v in records[page*4:page*4+4]:
            c=json.loads(raw)['candidate'];src=b.rows[job];mark=fingerprint(src,c)
            saved_row=db.execute('SELECT owner FROM match_samples WHERE job=? AND fingerprint=?',(job,mark)).fetchone() if existing else None
            owner=saved_row[0] if saved_row else ''
            try:
                photo=b.proof(job,c['product_photo']);source=b.photo(job);checksum=wf.file_digest(photo)
                if c.get('home_hash') and c['home_hash']!=checksum:continue
                pics=[thumbnail(source),thumbnail(photo)]
            except (ValueError,OSError,TypeError):continue
            ref=digest(b.key,job,mark,checksum,owner,v)
            if token and token==ref:
                owner='' if verdict=='撤销' else verdict
                db.execute(DDL)
                db.execute('''INSERT INTO match_samples VALUES(?,?,0,'','',?) ON CONFLICT(job) DO UPDATE SET
                  outcome=CASE WHEN fingerprint=excluded.fingerprint THEN outcome ELSE '' END,
                  missing=CASE WHEN fingerprint=excluded.fingerprint THEN missing ELSE '' END,
                  fingerprint=excluded.fingerprint,owner=excluded.owner''',(job,mark,owner))
                saved=True;ref=digest(b.key,job,mark,checksum,owner,v)
            rows.append(dict(token=ref,sheet=src['sheet'],row=src['row'],name=src['title'][:72],target=cards.target_spec(src),
                             title=c['title'][:180],owner=owner,pics=pics,priority=(c.get('match_policy') or {}).get('priority',[])))
        require(not token or saved,'该候选已变化，请刷新并重新核对')
        counts=Counter('manual' if x[3] in VERDICTS else 'auto' for x in history(db))
        return dict(rows=rows,total=len(records),page=page,counts=counts,choices=VERDICTS)


if __name__=='__main__':
    import sys,batches
    require(len(sys.argv)==6 and sys.argv[1]=='--review','反馈参数不正确')
    print(json.dumps(review(batches.Batch.load(sys.argv[2]),int(sys.argv[3]),sys.argv[4],sys.argv[5]),ensure_ascii=False))
