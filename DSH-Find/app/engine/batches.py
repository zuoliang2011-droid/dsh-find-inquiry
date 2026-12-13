"""Batch storage independent of the application installation, keyed by buyer and source bytes."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as Args
from uuid import uuid4

import books
import workflow as wf
from workflow import require

ROOT = Path(os.environ.get('SOURCING_WORK',Path.cwd())).resolve()
INBOX = ROOT/'待找图'
PHOTO_KEYS=('product_photo','sku_photo','reply_photo','price_photo','chat_photo','first_reply_photo')
RESULT_KEYS = (set(books.FIELDS[1:])-{'contact'}) | set(PHOTO_KEYS) | {'status_note'}


def save(path, data):
    tmp = path.with_name(uuid4().hex+'.tmp')
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    os.replace(tmp,path)


def inbox():
    INBOX.mkdir(parents=True, exist_ok=True)
    return [p.name for p in INBOX.glob('*.xlsx') if p.is_file() and not p.name.startswith('~$') and not p.is_symlink()]


def source_path(path):
    if not path:
        files=inbox()
        require(len(files)==1,'请在待找图中指定一份工作簿。可选文件 '+str(files[:20]))
        path=files[0]
    p=Path(path)
    if not p.is_absolute():
        p=(ROOT/p) if (ROOT/p).is_file() else INBOX/p
    p=p.resolve(strict=True)
    require(p.is_relative_to(ROOT) and p.is_file() and p.suffix.lower()=='.xlsx' and not p.name.startswith('~$'), '请将 .xlsx 拖到启动脚本或放进工作区的待找图文件夹')
    require(not p.is_relative_to(ROOT/'批次'),'请导入原始工作簿，恢复请用批次号')
    return p


def catalog():
    result=[]
    for path in (ROOT/'批次').glob('*/*/01-过程/manifest.json'):
        m=wf.read_object(path)
        if 'key' in m:
            result.append(dict(batch=m['key'],buyer=m['buyer'],name=m['name'],rows=len(m['rows'])))
    return {'inbox':inbox(),'batches':result,'input_dir':str(INBOX)}


class Batch:
    def __init__(self, path):
        self.path=path.resolve()
        require(self.path.is_relative_to(ROOT/'批次'),'批次目录越界')
        self.db=path.parent/'inquiry.sqlite3'
        self.folder=path/'01-过程'
        self.evidence=self.folder/'证据'
        self.out=path/'02-结果'
        self.manifest=self.folder/'manifest.json'
        self.meta=wf.read_object(self.manifest)
        self.key=self.meta['key']
        self.source=books.safe_file(self.folder/'源表',self.meta['name'])
        self.sha=self.meta['workbook_sha256']
        self.buyer=self.meta['buyer']
        self.rows={f"{self.sha}:{s['sheet_index']}:{s['row']}":s for s in self.meta['rows']}

    @classmethod
    def load(cls,key):
        require(re.fullmatch('[a-f0-9]{20}',key),'请使用返回的 20 位批次号')
        paths=[p.parents[1] for p in (ROOT/'批次').glob('*/*/01-过程/manifest.json') if wf.read_object(p).get('key')==key]
        require(len(paths)==1,'批次不存在或不唯一，请先查看批次列表')
        return cls(paths[0])

    @classmethod
    def create(cls,source,buyer):
        buyer=buyer.strip()
        require(0<len(buyer)<=60 and buyer.isprintable(),'请指定固定的买家代号')
        sha=books.digest(source)
        account=hashlib.sha256(buyer.encode()).hexdigest()[:16]
        key=hashlib.sha256((account+sha).encode()).hexdigest()[:20]
        root=ROOT/'批次'/account
        require(root.resolve().is_relative_to(ROOT/'批次'),'批次目录越界')
        matches=[m for m in root.glob('*-'+sha[:8]+'/01-过程/manifest.json') if wf.read_object(m).get('key')==key]
        require(len(matches)<=1,'存在多个相同批次，请核对移交记录')
        if matches:
            manifest=matches[0]
            path=manifest.parents[1]
            original=books.safe_file(manifest.parent/'源表',wf.read_object(manifest)['name'])
        else:
            layout=wf.batch_new(Args(workbook=source,root=root))
            path=Path(layout['batch_dir'])
            original=Path(layout['source_copy'])
            manifest=Path(layout['manifest'])
            require(not manifest.exists(),'批次目录存在不同的登记记录，请核对源文件')
            rows,headers,warnings=books.read_rows(original,Path(layout['images_dir']))
            save(manifest,dict(key=key,workbook_sha256=sha,mode='find_only',name=source.name,buyer=buyer,rows=rows,headers=headers,warnings=warnings))
        require(books.digest(original)==sha,'批次原件校验失败')
        wf.batch_layout(Args(output=path))
        batch=cls(path)
        require(batch.sha==sha and batch.buyer==buyer,'批次身份不符')
        batch.call('init')
        with closing(sqlite3.connect(batch.db)) as db:
            db.execute(wf.BATCH_SCHEMA[0])
            present=db.execute('SELECT mode FROM batch WHERE workbook_sha256=?',(sha,)).fetchone()
        if not present:
            batch.call('batch-import',file=manifest,workbook=original)
        for job, row in batch.rows.items():
            if not row['image'] and not batch.call('status',job)['version']:
                batch.checkpoint(job,0,{'queue_state':'needs_image','reason':row['image_error']})
        return batch

    def call(self,action,job='',payload=None,**options):
        if job:
            require(job in self.rows,'任务不在本批次')
        args=Args(db=self.db,batch=self.sha,action=action,job=job,**options)
        if payload is None:
            return wf.ledger(args)
        with tempfile.TemporaryDirectory(dir=self.folder) as tmp:
            args.file=Path(tmp)/'input.json'
            save(args.file,payload)
            return wf.ledger(args)

    def queue(self,offset=0):
        q=self.call('queue')
        return {**q,'batch':self.key,'buyer':self.buyer,'name':self.meta['name'],'warnings':self.meta['warnings'],
                'jobs':q['jobs'][offset:offset+15],'total':len(q['jobs']),'result_dir':str(self.out)}

    def task(self,job):
        status=self.call('status',job)
        return {**status,'source':self.rows[job]}

    def photo(self,job):
        row=self.task(job)['source']
        require(row['image'],'当前行待补图')
        p=books.safe_file(self.folder/'原图',row['image'])
        require(books.digest(p)==row['image_sha256'],'原图与导入摘要不同')
        return p

    def proof(self,job,name):
        require(job in self.rows and re.fullmatch(r's'+job.split(':')[1]+'-r'+job.split(':')[2]+r'-[a-f0-9]{32}\.png',name),'请使用本行取屏返回的证据文件名')
        return books.safe_file(self.evidence,name)

    def checkpoint(self,job,version,patch):
        old=self.call('status',job)['checkpoint']
        allowed={'queue_state','reason','candidate','results','quote_fields','reply_fields','stage','evidence','writeback_evidence'}
        require(set(patch)<=allowed,'检查点字段无效。顶层只可提交 queue_state、reason、candidate、results、quote_fields、reply_fields、stage、evidence。商品链接、店名及尺寸请放入 results 下的规格分组。')
        for item in ([patch['candidate']] if isinstance(patch.get('candidate'),dict) else [])+list((patch.get('results') or {}).values() if isinstance(patch.get('results'),dict) else []):
            require(isinstance(item,dict),'请按规格提供结果')
            if item.get('price') not in (None,''):
                price=str(item['price']).strip().removeprefix('¥').removeprefix('￥')
                require(re.fullmatch(r'\d{1,8}(?:\.\d{1,2})?',price) and float(price)>0,'单价请填人民币金额，最多两位小数')
                require(item.get('price_type') in ('选中规格价','页面参考价','商家报价'),'请区分选中规格价、页面参考价或商家报价')
                require(item.get('price_photo'),'价格须附本行的价格截图')
                item['price']=price
            for photo in PHOTO_KEYS:
                if item.get(photo):
                    self.proof(job,item[photo])
        if 'results' in patch:
            results=patch['results']
            require(isinstance(results,dict) and results,'results 应按规格分组')
            for spec,item in results.items():
                require(spec.strip() and isinstance(item,dict) and set(item)<=RESULT_KEYS and all(isinstance(v,str) for v in item.values()),'请核对结果字段、规格和单位')
                books.strings(item)
                for key in PHOTO_KEYS:
                    if item.get(key):
                        self.proof(job,item[key])
            patch['results']={**old.get('results',{}),**{k:{**old.get('results',{}).get(k,{}),**v} for k,v in results.items()}}
        state={**old,**patch}
        if old.get('queue_state')=='finished' and any(k in patch for k in ('results','candidate','reason')):
            state.pop('writeback_evidence',None)
            state.setdefault('reason','结果更新，等待核验')
            if state.get('queue_state')=='finished':
                state['queue_state']='writeback'
        return self.call('checkpoint',job,state,version=version)

    def export(self):
        require(books.digest(self.source)==self.sha,'原件校验失败，保留现有结果')
        require(len(self.rows)>0,'批次清单为空，无法导出')
        target=self.out/'找图询价结果.xlsx'
        q=self.call('queue')
        items=[]
        pending=[]
        for task in q['jobs']:
            job=task['job']
            status=self.call('status',job)
            require(status['version']==task['version'],'任务正在变化，请稍后重新导出')
            cp=status['checkpoint']
            source=self.rows[job]
            state=task['state']
            if state=='writeback' and not q['pause_reason']:
                pending.append((job,task['version']))
                state='finished'
            for variant, result in (cp.get('results') or {source['variant'] or '待核实':{}}).items():
                candidate=cp.get('candidate') if isinstance(cp.get('candidate'),dict) else {}
                base={k:candidate[k] for k in ('merchant','link','variant','price','price_type','price_note','price_photo','product_photo','sku_photo') if isinstance(candidate.get(k),str)}
                if not books.link_ok(base.get('link','')):
                    base.pop('link',None)
                if not cp.get('results'):
                    variant=base.get('variant') or variant
                elif base.get('variant')!=variant or (result.get('link') and base.get('link')!=result['link']):
                    base={}
                item={**source,**base,'job':job,'state':state,'reason':cp.get('reason',''),'variant':variant,**result,'contact':task.get('contact','仅找货')}
                if status['rounds']:
                    latest=status['rounds'][-1]
                    if state in ('paused','reconcile'):
                        item['reason']=wf.segment_status(latest['phase'],latest['receipts'],latest['parts'])['hint']+'，先核实原会话。'+item['reason']
                    for part in ('text','link'):
                        evidence=latest['receipts'].get(part)
                        if evidence and not item.get('chat_photo'):
                            try:
                                self.proof(job,evidence)
                                item['chat_photo']=evidence
                            except (ValueError,OSError):
                                pass
                items.append(item)
        require(not [p for p in self.path.iterdir() if p.is_file() and p.name!=wf.INDEX_NAME],'批次根目录只允许索引文件')
        require(not [p for p in self.out.iterdir() if p.name not in (target.name,'results.json','图文明细')],'请先关闭 Excel，并将其他文件移出结果目录')
        for item in items:
            if item.get('image'):
                self.photo(item['job'])
            for key in PHOTO_KEYS:
                if item.get(key):
                    self.proof(item['job'],item[key])
                    item[key.replace('_photo','_image')]=item[key]
        import visual
        report=visual.render(self.out/'图文明细'/'商品图价与询价证据.xlsx',items,self.folder)
        checksum=books.export(self.source,self.folder,items,self.meta['headers'],target)
        save(self.out/'results.json',{'batch':self.key,'source_sha256':self.sha,'excel_sha256':checksum,'jobs':items})
        wf.batch_layout(Args(output=self.path))
        for job,version in pending:
            src=self.rows[job]
            readback=f"{src['sheet']}!第{src['row']}行新增9列、询价证据页图片锚点及商品链接已回读"
            checked=self.call('verify',job,version=version,batch_dir=self.path,readback=readback)
            self.checkpoint(job,checked['version'],{'queue_state':'finished','writeback_evidence':checked['detail']})
        return dict(excel=str(target),json=str(self.out/'results.json'),verified_sha256=checksum,lines=len(items),finished=len(pending),**report,**self.outcome())

    def outcome(self):
        q=self.call('queue')
        summary=q.get('inquiry_summary')
        if not summary:
            return {'mode':q['mode']}
        todo=[dict(sheet=t['source']['sheet'],row=t['source']['row'],state=t['state'],contact=t['contact'],has_weight=t['has_weight']) for t in q['jobs'] if t['state']!='finished' or not t['complete_specs'] or not t['contact'].startswith('本轮正文已确认')]
        return {'inquiry_summary':summary,'pending_rows':todo[:30],'pending_count':len(todo),'inquiry_complete':not todo,'message':'仍有缺项或未确认本轮正文，须报告明细，禁止宣称全部询价成功。' if todo else '本批正文、包装字段和写回均已核实。'}
