"""Batch storage independent of the application installation, keyed by buyer and source bytes."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import zipfile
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


def source_files():
    """Keep the manual inventory and the web file chooser on the same roots."""
    INBOX.mkdir(parents=True,exist_ok=True)
    for directory,folders,files in os.walk(ROOT):
        base=Path(directory)
        folders[:]=[name for name in folders if (base!=ROOT or name==INBOX.name)
                    and not name.startswith('.') and not (base/name).is_symlink()
                    and not getattr(base/name,'is_junction',lambda:False)()]
        for name in files:
            path=base/name
            if name.lower().endswith('.xlsx') and not name.startswith(('~$','.')) and path.is_file() and not path.is_symlink():
                yield path


def inbox():
    return sorted((str(p.relative_to(ROOT)) for p in source_files()),key=str.casefold)


MODES={'check','find','ask','retry','review','export'}


def read_selection(token):
    # The web host writes only relative names and hashes; never use a model-supplied path here.
    require(re.fullmatch('[a-f0-9]{20}',token),'选表单编号无效，请重新勾选表格')
    profile=os.environ.get('SOURCING_PROGRESS_PATH')
    require(profile,'未找到当前工作区，请通过便携程序选表')
    path=Path(profile).parent/'选表记录'/(token+'.json')
    require(path.is_file() and not path.is_symlink() and path.stat().st_size<=4*1024*1024,'未找到选表单，请重新勾选')
    raw=path.read_bytes()
    require(hashlib.sha256(raw).hexdigest()[:20]==token,'选表单有改动，请重新勾选')
    picked=json.loads(raw)
    require(picked.get('mode') in MODES and isinstance(picked.get('files'),list) and picked['files'],'选表单内容无效')
    available={p.relative_to(ROOT).as_posix():p for p in source_files()}
    unique={}
    duplicates=[]
    for row in picked['files']:
        name=row['path']
        p=available.get(name)
        require(p and p.resolve().is_relative_to(ROOT) and not p.is_symlink(),f'勾选的表格已移动或移除，请重新勾选。{name}')
        digest=books.digest(p)
        require(digest==row.get('sha256'),f'表格在勾选后发生变化，请重新勾选。{name}')
        if digest in unique:
            duplicates.append({'file':name,'same_as':unique[digest].relative_to(ROOT).as_posix()})
        else:
            unique[digest]=p
    return picked['mode'],unique,duplicates


def source_path(path):
    if not path:
        files=inbox()
        require(len(files)==1,'请在网页“选择表格”中勾选本次要处理的原表，不能自动选择或默认处理全部文件。')
        path=files[0]
    p=Path(path)
    if not p.is_absolute():
        if len(p.parts)==1 and (ROOT/p).is_file() and (INBOX/p).is_file():
            raise ValueError('存在同名原表，请在网页选择表格，按所在文件夹区分')
        p=(ROOT/p) if (ROOT/p).is_file() else INBOX/p
    p=p.resolve(strict=True)
    require(p.is_relative_to(ROOT) and p.is_file() and p.suffix.lower()=='.xlsx' and not p.name.startswith('~$'), '请将 .xlsx 拖到启动脚本或放进工作区的待找图文件夹')
    require(not p.is_relative_to(ROOT/'批次'),'请导入原始工作簿，恢复请用批次号')
    return p


def selected_batches(token,buyer):
    mode,files,duplicates=read_selection(token)
    buyer=buyer.strip()
    require(0<len(buyer)<=60 and buyer.isprintable(),'请指定固定的买家代号')
    selected=[]
    skipped=[]
    history={}
    for manifest in (ROOT/'批次').glob('*/*/01-过程/manifest.json'):
        info=wf.read_object(manifest)
        if info.get('workbook_sha256') in files:
            history.setdefault(info['workbook_sha256'],[]).append(info)
    for digest,path in files.items():
        filename=path.relative_to(ROOT).as_posix()
        prior=history.get(digest,[])
        matched=[item for item in prior if item['buyer']==buyer]
        if prior and len(matched)!=1:
            skipped.append({'file':filename,'reason':'未能唯一匹配原买家，请核对买家账号，未另建批次'})
            continue
        if matched:
            b=Batch.load(matched[0]['key'])
            require(b.sha==digest and books.digest(b.source)==digest,'旧批次原件不一致，请核对后再处理')
        elif mode in ('review','export','retry'):
            skipped.append({'file':filename,'reason':'没有同一版本的历史批次，未新建'})
            continue
        else:
            try:
                b=Batch.create(path,buyer,expected_sha=digest)
            except (ValueError,OSError,zipfile.BadZipFile) as exc:
                skipped.append({'file':filename,'reason':str(exc)[:150] if isinstance(exc,ValueError) else '表格无法打开或格式不正确，请检查原表'})
                continue
        selected.append(dict(batch=b.key,buyer=b.buyer,file=filename,rows=len(b.rows),reused=bool(prior)))
    return {'selection':token,'task_mode':mode,'selected_batches':selected,'duplicates':duplicates,'skipped':skipped}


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
        if (self.folder/'.previous-results').exists():
            self.recover_export()

    def recover_export(self):
        # Crashes can occur between a directory rename and the SQLite commit.
        # Preserve both generations in that case, including any external edits.
        previous=self.folder/'.previous-results'
        require(self.db.is_file(),'批次账本缺失，保留已有结果，请恢复原账本')
        with closing(sqlite3.connect(self.db,timeout=8)) as db:
            db.execute('BEGIN IMMEDIATE')
            if not previous.exists():
                return
            require(previous.is_dir() and not previous.is_symlink() and not getattr(previous,'is_junction',lambda:False)(),'旧结果目录需要人工核实')
            committed=db.execute('SELECT generation FROM export_version WHERE batch=?',(self.sha,)).fetchone() if db.execute("SELECT 1 FROM sqlite_master WHERE name='export_version'").fetchone() else None
            current=self.out/'results.json'
            saved=self.folder/('中断保留-'+uuid4().hex[:12])
            if current.is_file() and committed and wf.read_object(current).get('generation')==committed[0]:
                os.replace(previous,saved)
            else:
                if self.out.exists():
                    os.replace(self.out,saved)
                os.replace(previous,self.out)

    @classmethod
    def load(cls,key):
        require(re.fullmatch('[a-f0-9]{20}',key),'请使用返回的 20 位批次号')
        paths=[p.parents[1] for p in (ROOT/'批次').glob('*/*/01-过程/manifest.json') if wf.read_object(p).get('key')==key]
        require(len(paths)==1,'批次不存在或不唯一，请先查看批次列表')
        return cls(paths[0])

    @classmethod
    def create(cls,source,buyer,*,expected_sha=None):
        buyer=buyer.strip()
        require(0<len(buyer)<=60 and buyer.isprintable(),'请指定固定的买家代号')
        sha=books.digest(source)
        require(not expected_sha or sha==expected_sha,'表格内容已变化，请重新勾选后再导入')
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
        args=Args(db=self.db,batch=self.sha,action=action,job=job,first_pass=True,**options)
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

    def retry_search(self,job,version):
        # Only a previously unsent search with no known result may be reopened.
        require(job in self.rows and self.rows[job].get('image'),'请先核实本行原图')
        with closing(sqlite3.connect(self.db,timeout=3)) as db,db:
            db.row_factory=sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            q=wf.batch_queue(db,Args(action='queue',batch=self.sha,first_pass=True))
            task=next(t for t in q['jobs'] if t['job']==job)
            require(not q['pause_reason'] and task['state'] in ('needs_review','no_match') and task['version']==version,'仅可补查未询价的待核实或无匹配行，请先核对版本')
            require(not any(t['state'] in ('reconcile','revisit_in_progress') for t in q['jobs']),'请先核实待确认的消息或回看')
            require(not db.execute('SELECT 1 FROM round WHERE job=? UNION SELECT 1 FROM receipt WHERE job=?',(job,job)).fetchone(),'存在已登记询价，请保留原会话，不得重置')
            cp=json.loads(db.execute('SELECT payload FROM progress WHERE job=?',(job,)).fetchone()[0])
            require(not any(cp.get(k) for k in ('results','first_sent_at','revisit_decision','verify','writeback_evidence')),'已有结果或历史回复，请保留原资料进行复核')
            require(db.execute("SELECT 1 FROM budget WHERE job=? AND kind='image_search' AND used>0",(job,)).fetchone(),'尚无已执行图搜记录')
            if cp.get('candidate'):
                cp['prior_candidate']=cp.pop('candidate')
            for key in ('match_result','evidence','quote_fields','reply_fields'):
                if key in cp:
                    cp['prior_'+key]=cp.pop(key)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='search_evidence'").fetchone():
                db.execute('DELETE FROM search_evidence WHERE job=?',(job,))
            cp.update(queue_state='ready',prior_search_reason=cp.get('reason',''),reason='按原行补查，请先核实本行原图')
            db.execute("DELETE FROM budget WHERE job=? AND kind IN ('navigation','observations','candidate_moves','search_start','uploaded','route_started','album_ready','album_match','source_selected','result_seen','product_seen','candidate','page_recovery','vision')",(job,))
            db.execute('UPDATE progress SET payload=?,version=version+1 WHERE job=?',(wf.json_text(cp),job))
            return dict(version=version+1,queue_state='ready',next='核对原图后从 upload 开始，不会自动发送消息')

    def first_pass(self,job,action):
        """Admit one real phone interaction. Never retry a send or discard a pending receipt."""
        require(job in self.rows,'任务不在本批次')
        with closing(sqlite3.connect(self.db,timeout=3)) as db,db:
            db.row_factory=sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            q=wf.batch_queue(db,Args(action='queue',batch=self.sha,first_pass=True))
            rows=q['jobs']
            row=next(r for r in rows if r['job']==job)
            require(not q['pause_reason'] and row['state']!='paused','已暂停，请先核对原行')
            if action=='open_search':
                require(row['state']=='ready' and not any(t['state'] in ('reconcile','revisit_in_progress') for t in rows),'仅当前找货行可以进入相册')
            if action in ('album_match','source_selected','album_ready','product_seen') and row['state']!='ready':
                return None
            if action=='screen' and row['state']=='needs_review':
                return {'stopped':True,'reason':row.get('reason'),'next':'处理下一行或核实旧记录'}
            first=next((t for t in rows if t['state']=='ready'),None)
            pending=next((t for t in rows if t['state']=='reconcile'),None)
            if pending:
                require(job==pending['job'] and action in ('screen','back','up','down','tap'),'先核实原会话的待确认消息，勿重发')
                return None
            claimed=next((t for t in rows if t['state']=='revisit_in_progress'),None)
            if claimed:
                require(job==claimed['job'] and action in ('screen','back','up','down','tap'),'正在只读收集回复，不允许换行、草拟或发送')
                return None
            if row['state']=='no_match':
                return {'stopped':True,'queue_state':'no_match','reason':'未找到合适的商品，未询价','next':'继续下一行，不重试'}
            if action in ('enter_chat','open_plus','open_goods','open_specs','pick_spec','ask_specs'):
                require(row['state']=='ready' and q['mode']=='packaging_inquiry','只允许对已启用包装询价且尚未发问的行操作商品栏')
                require(not wf.receipt_state(db,job,'first'),'已有发送记录，禁止重新发卡')
            if row['state']=='followup':
                require(not row.get('collect_status'),'分组回访只核实回复，禁止追问')
                require(not first,'先处理尚未找货的商品，再核对缺项')
                return None
            if action=='upload' and any(t.get('collect_status')=='active' and t['action']=='revisit' and not t.get('collect_visits') for t in rows):
                return {'stopped':True,'collection_due':True,'next':'本组已满，先按 schedule_plan 只读收取本组反馈；设备不可用时保留回访，不重发'}
            if first and first['job']!=job:
                raise ValueError(f"当前轮到 {first['source']['sheet']} 第 {first['source']['row']} 行，先登记该行结果或明确跳过原因，再处理其他行")
            if row['state']!='ready':
                require(row['state']=='waiting_reply' and action not in ('upload','submit','draft') and not row.get('collect_status'),'本行已留存结果或待核实，收集反馈请先领取到期行。请勿重复找货')
                return None
            raw=db.execute('SELECT payload FROM progress WHERE job=?',(job,)).fetchone()
            cp=json.loads(raw[0]) if raw else {}
            used=dict(db.execute('SELECT kind,used FROM budget WHERE job=?',(job,)))
            receipts=wf.receipt_state(db,job,'first')
            if receipts:
                require(action not in ('upload','open_search','select_source'),'已有消息记录，禁止重新上传找货，核对原会话后续接')
                return None
            def count(k,value):
                db.execute('INSERT OR REPLACE INTO budget VALUES (?,?,?)',(job,k,value))
            if action=='upload':
                if used.get('uploaded'):
                    return {'already_uploaded':True,'next':'本行已上传，按原图核对当前相册，不重复上传'}
                return None
            if action=='uploaded':
                if not used.get('image_search'):
                    count('image_search',1)
                count('search_start',int(wf.time.time()))
                count('uploaded',1)
                return None
            if action=='open_search':
                require(used.get('uploaded') and not used.get('source_selected') and not cp.get('candidate') and not receipts,'仅上传本行原图且尚未选图时可打开相册')
                require(not used.get('route_started'),'已尝试返回图搜入口，请按最新屏幕继续，不重复导航')
                count('route_started',1)
                return None
            if action in ('album_match','source_selected','album_ready','product_seen'):
                if used.get('uploaded') and not used.get(action):
                    count(action,int(wf.time.time()))
                return None
            if cp.get('candidate'):
                if action in ('tap','back','up','down'):
                    moves=used.get('candidate_moves',0)
                    if moves<8:
                        count('candidate_moves',moves+1)
                        return None
                    note='已保留候选，进入会话或核实规格未成功，请复核后继续，未询价'
                    cp.update(queue_state='needs_review',reason=note)
                    db.execute('INSERT OR REPLACE INTO progress VALUES (?,?,0,?)',(job,row['version']+1,wf.json_text(cp)))
                    db.execute('UPDATE round SET approved_until=NULL WHERE job=?',(job,))
                    return {'stopped':True,'reason':note,'next':'处理下一行，不重复提交'}
                return None
            if action in ('enter_chat','tap','select_source','back','up','down','product_link') and not used.get('uploaded'):
                raise ValueError('本行尚未上传原图，请先用 upload 获取本行原图和最新屏幕，勿沿用上一行')
            if not used.get('uploaded'):
                return None
            moves=used.get('navigation',0)
            reads=used.get('observations',0)
            now=int(wf.time.time())
            age=max(0,now-used['search_start'])
            milestone=max(used['search_start'],used.get('album_ready',0),used.get('album_match',0),used.get('source_selected',0),used.get('result_seen',0),used.get('product_seen',0))
            # Renew only on verified progress, once per stage. Never on arbitrary taps.
            stalled=now-milestone>=40 or age>=75
            if action=='product_link' and used.get('candidate',0)<wf.LIMITS['candidate']:
                count('candidate',used.get('candidate',0)+1)
                return None
            if action in ('draft','submit'):
                raise ValueError('请先核实并保存本行候选商品和规格')
            if (moves>=12 and action!='screen') or reads>=8 or stalled or action=='product_link':
                cause='搜索已达75秒' if age>=75 else '40秒无新进展' if stalled else '独立读屏已达上限' if reads>=8 else '候选链接已达上限' if action=='product_link' else '导航已达上限'
                stage='已选择原图' if used.get('source_selected') else '相册已匹配原图' if used.get('album_match') else '尚未核实相册原图'
                note=f'{cause}，{stage}，导航 {moves} 次，未取得可核实候选，未询价'
                cp.update(queue_state='needs_review',reason=note)
                db.execute('INSERT OR REPLACE INTO progress VALUES (?,?,0,?)',(job,row['version']+1,wf.json_text(cp)))
                db.execute('UPDATE round SET approved_until=NULL WHERE job=?',(job,))
                later=next((t for t in rows if t['state']=='ready' and t['job']!=job),None)
                return {'stopped':True,'version':row['version']+1,'queue_state':'needs_review','reason':note,'next_job':later['job'] if later else None,'next_action':'ready' if later else 'export','next':'已保存本行停点。不要恢复或重复登记，'+('继续下一行' if later else '先导出已有结果')}
            if action=='screen':
                count('observations',reads+1)
            elif action in ('tap','select_source','back','up','down'):
                count('navigation',moves+1)
            return None

    def photo(self,job):
        require(job in self.rows,'任务不在本批次')
        row=self.rows[job]
        require(row['image'],'当前行待补图')
        p=books.safe_file(self.folder/'原图',row['image'])
        require(books.digest(p)==row['image_sha256'],'原图与导入摘要不同')
        return p

    def proof(self,job,name):
        require(job in self.rows and re.fullmatch(r's'+job.split(':')[1]+'-r'+job.split(':')[2]+r'-[a-f0-9]{32}\.png',name),'请使用本行取屏返回的证据文件名')
        return books.safe_file(self.evidence,name)

    def record_search(self,job,filename):
        path=self.proof(job,filename)
        with closing(sqlite3.connect(self.db,timeout=3)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("SELECT 1 FROM budget WHERE job=? AND kind='source_selected'",(job,)).fetchone():
                return
            db.execute('CREATE TABLE IF NOT EXISTS search_evidence(job TEXT, photo TEXT, digest TEXT, PRIMARY KEY(job,photo))')
            db.execute('INSERT OR REPLACE INTO search_evidence VALUES (?,?,?)',(job,filename,books.digest(path)))
            db.execute("INSERT OR IGNORE INTO budget VALUES (?,'result_seen',?)",(job,int(wf.time.time())))

    def checkpoint(self,job,version,patch):
        current=self.call('status',job)
        old=current['checkpoint']
        if patch.get('candidate') is not None and any(r['receipts'] and r['payload'].get('route') for r in current['rounds']):
            require(patch['candidate']==old.get('candidate'),'本行已尝试发送，请保留原商品和规格，不能改成其他款式')
        if patch.get('queue_state')=='candidate' and patch.get('candidate'):
            patch={**patch,'queue_state':'ready'}
        if patch.get('queue_state')=='no_match':
            require(not current['rounds'] and not current['paused'] and not self.queue()['pause_reason'],'该行已有询价记录或暂停中，请保留原状态')
            reason=str(patch.get('reason') or '').strip()
            require(reason and patch.get('match_result') in ('no_similar','spec_mismatch','empty_results'),'请说明无相似候选、规格不符或空结果的具体依据')
            require(not re.search(r'看不到|无法看图|缺少图片|无法渲染|无法确认|未核实|超时|未加载|加载失败|断线|未能确认|未选规格|链接异常|无法读取|sharp',reason,re.I),'图片、链接或规格尚未核实，请记 needs_review，不可记无匹配')
            require(current['budget'].get('source_selected') and not (patch.get('candidate') or patch.get('results')),'仅在已选中本行原图并查过候选后才能记录无匹配')
            proof=self.proof(job,patch.get('evidence') or '')
            require(proof.stat().st_mtime>=current['budget']['source_selected'],'请保存本次图搜结果截图，不能复用旧图')
            with closing(sqlite3.connect(self.db,timeout=3)) as db:
                recorded=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_evidence'").fetchone()
                require(recorded and db.execute('SELECT 1 FROM search_evidence WHERE job=? AND photo=? AND digest=?',(job,proof.name,books.digest(proof))).fetchone(),'缺少已加载的图搜证据，请重新取得结果页截图，不得使用相册或正在识别的截图')
            require(not old.get('candidate') or patch['match_result']=='spec_mismatch','已有候选时请说明实际不符的关键规格')
            patch={**patch,'reason':reason}
        allowed={'queue_state','reason','candidate','results','quote_fields','reply_fields','stage','evidence','writeback_evidence','match_result'}
        require(set(patch)<=allowed,'本行未保存，请核实字段。商品链接、店名及尺寸请放入 results 下的规格分组。')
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
                if item.get('variant'):
                    require(wf.checks.same_specs([spec],item['variant']),'登记规格与结果不一致，请重新核对规格、价格和图片')
                if set(old.get('quote_fields') or {})=={'可选规格'} and any(item.get(k) for k in ('package_size','package_weight')):
                    merged={**(old.get('results') or {}).get(spec,{}),**item}
                    require(spec not in ('可选规格','待核实','默认','未知') and merged.get('reply_photo') and wf.checks.mentions(merged.get('reply'),spec),'未指定款式时，包装数据须按商家实际回复的规格分组并提供原话和截图')
                require(spec.strip() and isinstance(item,dict) and set(item)<=RESULT_KEYS and all(isinstance(v,str) for v in item.values()),'请核对结果字段、规格和单位')
                books.strings(item)
                for key in PHOTO_KEYS:
                    if item.get(key):
                        self.proof(job,item[key])
            patch['results']={**old.get('results',{}),**{k:{**old.get('results',{}).get(k,{}),**v} for k,v in results.items()}}
        state={**old,**patch}
        if patch.get('candidate') and 'quote_fields' not in state and self.queue()['mode']=='packaging_inquiry':
            spec=state['candidate'].get('variant') if isinstance(state['candidate'],dict) else None
            if isinstance(spec,str) and spec.strip() and not any(t in spec for t in ('待核','待确认','未知','、','；',';')):
                state['quote_fields']={spec:['package_size','package_weight']}
        if patch.get('results') and state.get('queue_state','ready')=='ready':
            status=self.task(job)
            if self.queue()['mode']=='packaging_inquiry' and not any(r['phase']=='first' and r['receipts'].get('text') for r in status['rounds']):
                state.update(queue_state='needs_review',reason='已保留历史资料，须核实估算及本轮询价状态。'+str(state.get('reason') or ''))
        if old.get('queue_state')=='finished' and any(k in patch for k in ('results','candidate','reason')):
            state.pop('writeback_evidence',None)
            state.setdefault('reason','结果更新，等待核验')
            if state.get('queue_state')=='finished':
                state['queue_state']='writeback'
        if state.get('queue_state')=='no_match' and old.get('queue_state')!='no_match':
            if old.get('candidate'):
                state['excluded_candidate']=state.pop('candidate')
        return self.call('checkpoint',job,state,version=version)

    def export(self,*,allow_snapshot=False):
        require(books.digest(self.source)==self.sha,'原件校验失败，保留现有结果')
        require(len(self.rows)>0,'批次清单为空，无法导出')
        target=self.out/'找图询价结果.xlsx'
        self.call('collect-flush')
        q=self.call('queue')
        require(not [p for p in self.path.iterdir() if p.is_file() and p.name!=wf.INDEX_NAME],'批次根目录只允许索引文件')
        detail=Path('图文明细')/'商品图价与询价证据.xlsx'
        snapshot=False
        try:
            self.validate_output(detail,target)
        except PermissionError:
            if not allow_snapshot:
                raise
            snapshot=True
        items=[]
        pending=[]
        for task in q['jobs']:
            job=task['job']
            status=self.call('status',job)
            require(status['version']==task['version'],'任务正在变化，请稍后重新导出')
            cp=status['checkpoint']
            source=self.rows[job]
            state=task['state']
            if state=='writeback' and not q['pause_reason'] and not snapshot:
                pending.append((job,task['version']))
                state='finished'
            for variant, result in (cp.get('results') or {source['variant'] or '待核实':{}}).items():
                candidate=cp.get('candidate') if isinstance(cp.get('candidate'),dict) else {}
                base={k:candidate[k] for k in ('merchant','link','variant','price','price_type','price_note','price_photo','product_photo','sku_photo') if isinstance(candidate.get(k),str)}
                if not books.link_ok(base.get('link','')):
                    base.pop('link',None)
                if not cp.get('results'):
                    variant=base.get('variant') or variant
                elif candidate.get('spec_status')=='open' and variant=='可选规格' and len(cp['results'])>1 and not result.get('reply'):
                    continue
                elif base.get('variant')!=variant or (result.get('link') and base.get('link')!=result['link']):
                    base={}
                item={**source,**base,'job':job,'state':state,'reason':task.get('reason') or cp.get('reason',''),'variant':variant,**result,'contact':task.get('contact','仅找货')}
                if candidate.get('spec_status')=='requested' and not item.get('sku_photo') and variant==candidate.get('variant'):
                    item['variant']='需求规格（未选中） '+str(variant)
                    item['price_note']='仅咨询目标规格，未选中该规格。'+str(item.get('price_note') or '')
                if candidate.get('spec_status')=='open':
                    if variant=='可选规格':
                        item.update(variant='未指定规格，待商家说明',package_size='',package_weight='')
                    else:
                        for key in ('merchant','product_photo','link'):
                            if candidate.get(key):item.setdefault(key,candidate[key])
                if state=='paused' and not item.get('reason'):
                    item['reason']='本行暂停，尚未留存可核实的候选或询价结果'
                if not candidate and not result:
                    item['variant']='候选规格待核实'
                if task.get('asked') and task.get('contact')=='本轮正文已确认':
                    item['contact']='本批正文已确认'
                if task.get('contact')=='本轮正文未确认':
                    item['contact']='本批未确认正文'
                if not candidate and not result and task['state']=='needs_review':
                    item['reason']='未询价，需重新核对相册原图并补查。'+str(item.get('reason') or '')
                if item.get('price_type')=='页面参考价' and item.get('sku_photo') and item.get('sku_photo')==item.get('product_photo'):
                    item.pop('sku_photo',None)
                    item['price_note']='未留独立选中规格凭证。'+str(item.get('price_note') or '')
                decision=cp.get('revisit_decision') or {}
                last_proof=decision.get('evidence')
                if last_proof and (decision.get('observation') or {}).get('state')=='anchored':
                    try:
                        self.proof(job,last_proof)
                    except (OSError,ValueError):
                        item['reason']='回访截图缺失，请核对原会话。'+str(item.get('reason') or '')
                    else:
                        # Older clients stored the merchant text in the observation only.
                        obs=decision['observation']
                        raw=wf.revisit_text(cp,obs,variant)
                        if raw and not item.get('reply'):
                            item['reply']=raw
                        if item.get('reply_photo') and item['reply_photo']!=last_proof:
                            item.setdefault('first_reply_photo',item['reply_photo'])
                        item['reply_photo']=last_proof
                if status['rounds']:
                    latest=status['rounds'][-1]
                    if state in ('paused','reconcile'):
                        item['reason']=wf.segment_status(latest['phase'],latest['receipts'],latest['parts'])['hint']+'，先核实原会话。'+item['reason']
                    for part in ('text','card','link'):
                        evidence=latest['receipts'].get(part)
                        if evidence and not item.get('chat_photo'):
                            try:
                                self.proof(job,evidence)
                                item['chat_photo']=evidence
                            except (ValueError,OSError):
                                pass
                if result.get('variant') and not wf.checks.same_specs([variant],result['variant']):
                    item.update(package_weight='',package_size='',price='',price_type='',reason='规格与登记项不一致，请核对价格、包装尺寸和毛重')
                item=wf.checks.packaging(item)
                if item.get('price') and (not item.get('price_photo') or item.get('price_type') not in ('选中规格价','商家报价','页面参考价')):
                    item.update(price='',price_type='价格待核实',price_note='未取得价格凭证或价格口径不清，不能用于采购核算')
                if state=='no_match':
                    item={**source,'job':job,'state':state,'contact':'未找到合适的商品，未询价',
                          'reason':cp['reason'],'variant':'无匹配规格','search_photo':cp['evidence']}
                    self.proof(job,item['search_photo'])
                if task.get('review_reason'):
                    item['reason']=' · '.join(dict.fromkeys(x for x in (task['review_reason'],item.get('reason')) if x))
                items.append(item)
        for item in items:
            if item.get('image'):
                self.photo(item['job'])
            for key in PHOTO_KEYS:
                if item.get(key):
                    self.proof(item['job'],item[key])
                    item[key.replace('_photo','_image')]=item[key]
        import visual
        with tempfile.TemporaryDirectory(dir=self.folder,prefix='export-') as temp:
            stage=Path(temp)/'ready'
            report=visual.render(stage/detail,items,self.folder)
            checksum=books.export(self.source,self.folder,items,self.meta['headers'],stage/target.name)
            generation=uuid4().hex
            save(stage/'results.json',{'batch':self.key,'source_sha256':self.sha,'excel_sha256':checksum,
                'visual_sha256':books.digest(stage/detail),'generation':generation,'jobs':items,'snapshot_only':snapshot})
            if snapshot:
                wf.verified_files(stage)
                require(self.call('queue')==q and books.digest(self.source)==self.sha,'批次已更新，请重新导出，无需重复询价')
                dest=self.folder/('另存结果-'+wf.datetime.now().strftime('%Y%m%d-%H%M%S-')+generation[:6])
                os.rename(stage,dest)
                status=self.outcome()
                status.update(snapshot_only=True,inquiry_complete=False,original_updated=False,
                              message='已核验独立副本，原结果目录被占用或含其他文件，原表未更新。不重试、不重复询价，直接提供副本路径。')
                report['visual']=str(dest/detail)
                return dict(excel=str(dest/target.name),json=str(dest/'results.json'),verified_sha256=checksum,
                            lines=len(items),finished=0,**report,**status)
            self.publish_results(stage,detail,target,generation,q,pending)
        report['visual']=str(self.out/detail)
        try:
            wf.batch_layout(Args(output=self.path))
        except OSError:
            report['index_warning']='结果已核验，索引暂未更新，请直接打开图文明细。'
        return dict(excel=str(target),json=str(self.out/'results.json'),verified_sha256=checksum,lines=len(items),finished=len(pending),**report,**self.outcome())

    def validate_output(self,detail,target):
        for path in (self.out,self.out/detail.parent):
            require(not path.is_symlink() and not getattr(path,'is_junction',lambda:False)(),'结果目录不能是快捷链接')
        allowed={target,self.out/'results.json',self.out/detail,self.out/detail.parent}
        for path in self.out.rglob('*'):
            require(not path.is_symlink() and not getattr(path,'is_junction',lambda:False)(),'结果目录不能使用快捷链接')
            if path not in allowed:
                raise PermissionError('结果目录有额外文件，保留原目录并另存核验副本')
            require(path.is_dir() if path==self.out/detail.parent else path.is_file(),'结果路径类型异常，原件已保留')
        if (self.out/'results.json').exists():
            previous=wf.read_object(self.out/'results.json')
            require(previous.get('batch')==self.key,'结果目录属于其他批次，请先核实')
            wf.verified_files(self.out,previous)
        else:
            require(not target.exists() and not (self.out/detail).exists(),'结果缺少核验记录，请先保留原有副本再导出')
        for path in (target,self.out/detail):
            if path.is_file() and os.name=='nt':
                import ctypes
                from ctypes import wintypes
                kernel=ctypes.WinDLL('kernel32',use_last_error=True)
                op=kernel.CreateFileW
                op.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
                op.restype=wintypes.HANDLE
                handle=op(str(path),0x80000000,0,None,3,0,None)
                if handle==wintypes.HANDLE(-1).value:
                    raise PermissionError('请关闭 Excel 或 WPS 中的两份结果表，再只执行导出，不必重新询价。')
                kernel.CloseHandle(wintypes.HANDLE(handle))

    def publish_results(self,stage,detail,target,generation,q,pending):
        # One ledger transaction for the whole batch. Swap only a complete, verified directory.
        previous=self.folder/'.previous-results'
        with closing(sqlite3.connect(self.db,timeout=5)) as db:
            db.row_factory=sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            latest=wf.batch_queue(db,Args(action='queue',batch=self.sha,first_pass=True))
            require(latest==q and books.digest(self.source)==self.sha,'批次已更新，请重新导出，无需重复询价')
            self.validate_output(detail,target)
            require(not previous.exists(),'检测到未结束的导出，请重新打开原批次核对')
            legacy=(self.out/detail).is_file() and not wf.read_object(self.out/'results.json').get('visual_sha256')
            checked_files=wf.verified_files(stage)
            for job,version in pending:
                src=self.rows[job]
                readback=f"{src['sheet']}!第{src['row']}行新增{len(books.HEAD)}列、图文明细及商品链接已回读"
                wf.verify_writeback(db,Args(job=job,version=version,batch_dir=self.path,readback=readback,staged=stage),checked_files)
                cp=json.loads(db.execute('SELECT payload FROM progress WHERE job=?',(job,)).fetchone()[0])
                cp.update(queue_state='finished',writeback_evidence=cp['verify']['detail'])
                db.execute('UPDATE progress SET payload=?,version=version+1 WHERE job=?',(wf.json_text(cp),job))
                import matching
                matching.learn(db,self,job,cp)
            db.execute('INSERT OR REPLACE INTO export_version VALUES (?,?)',(self.sha,generation))
            os.replace(self.out,previous)
            installed=False
            try:
                os.replace(stage,self.out)
                installed=True
                db.commit()
            except BaseException:
                db.rollback()
                if installed:
                    os.replace(self.out,stage)
                os.replace(previous,self.out)
                raise
            # Only old program outputs go into the disposable staging area.
            try:
                destination=self.folder/('升级前结果-'+generation[:12]) if legacy else stage.parent/'replaced'
                os.replace(previous,destination)
            except OSError:
                pass

    def outcome(self):
        q=self.call('queue')
        summary=q.get('inquiry_summary')
        unmatched=[dict(sheet=t['source']['sheet'],row=t['source']['row'],reason=t['reason']) for t in q['jobs'] if t['state']=='no_match']
        excluded={'no_match_count':len(unmatched),'no_match_rows':unmatched[:30]}
        if not summary:
            return {'mode':q['mode'],**excluded}
        todo=[dict(sheet=t['source']['sheet'],row=t['source']['row'],state=t['state'],contact=t['contact'],has_weight=t['has_weight'],reason=t.get('review_reason') or t.get('reason')) for t in q['jobs'] if t['state']!='no_match' and (t['state']!='finished' or not t['complete_specs'] or not t['asked'])]
        message='仍有未完成的询价或包装数据，按原行汇报。' if todo else '本批其余行已处理。' if unmatched else '本批正文、包装字段和写回均已核实。'
        if unmatched:
            message+=f'未找到合适的商品 {len(unmatched)} 项，未询价。单列汇报，禁止计入询价成功或自动重查。'
        return {'inquiry_summary':summary,'pending_rows':todo[:30],'pending_count':len(todo),'inquiry_complete':not (todo or unmatched),'message':message,**excluded}
