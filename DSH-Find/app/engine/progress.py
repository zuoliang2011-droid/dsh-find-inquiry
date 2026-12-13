"""Publish small, read-only projections of the active sourcing ledger to the local Web profile."""
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from functools import wraps
import inspect
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import batches
import workflow

ACTIONS = {
    'import_excel': '导入表格并提取原图', 'source_image': '比对商品原图', 'screen': '读取手机界面',
    'queue': '读取批次进度', 'status': '核对原行进度', 'checkpoint': '保存本行结果',
    'pause': '暂停任务', 'resume': '恢复任务', 'release': '交还手机', 'find_only': '切换为仅找货',
    'enable_inquiry': '确认本批询价授权', 'export': '写回并核验 Excel', 'schedule_plan': '检查回访计划',
    'handoff': '交接手机', 'reply': '核对商家回复', 'revisit-start': '开始回访',
    'revisit-finish': '记录回访结果', 'revisit-release': '保留回访进度', 'revisit-arm': '登记回访时间',
    'upload': '上传并校验原图', 'tap': '操作商品页面', 'back': '返回上一页', 'up': '浏览商品页面',
    'down': '浏览商品页面', 'product_link': '核对商品链接', 'draft': '准备询价草稿',
    'prepare_question': '核对商品、规格和包装问题', 'submit': '尝试提交询价', 'freeze': '核对询价内容', 'settle': '核实新增消息回执',
    'image_search': '以图找货', 'candidate': '核对候选商品', 'vision': '比对图片',
    'page_recovery': '恢复手机页面', 'title_search': '按标题查找', 'devices': '检查手机连接',
}
ISSUES = {'needs_image','needs_review','awaiting_approval','paused','reconcile'}


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def brief(task):
    if not task:
        return None
    src = task['source']
    return {'sheet':src['sheet'][:32],'row':src['row'],'title':(src.get('title') or src.get('variant') or '图片商品')[:58],
            'state':task['state'], 'reason':str(task.get('reason') or '')[:95]}


def projection(key, job):
    b = batches.Batch.load(key)
    # Read a consistent snapshot without acquiring a write transaction or changing the queue.
    with closing(sqlite3.connect(b.db.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        q=workflow.batch_queue(db,SimpleNamespace(action='queue',batch=b.sha))
        for item in [t for t in q['jobs'] if t['state'] in ISSUES][:30]:
            if item['state'] not in ('paused','reconcile'):
                continue
            record=db.execute('SELECT phase FROM round WHERE job=? ORDER BY phase DESC LIMIT 1',(item['job'],)).fetchone()
            if record:
                phase=record['phase']
                receipts=workflow.receipt_state(db,item['job'],phase)
                hint=workflow.segment_status(phase,receipts,workflow.send_parts(db,item['job'],phase))['hint']
                item['reason']=hint+'，先核实原会话'+(' · '+str(item['reason']) if item.get('reason') else '')
    rows=q['jobs']
    current=next((t for t in rows if t['job']==job),None)
    return dict(batch=key,name=b.meta['name'][:140],mode=q['mode'],total=len(rows),counts=q['counts'],inquiry=q['inquiry_summary'],
                paused=q['pause_reason'][:110],current=brief(current),next=brief(q['next']),
                due=q['next_revisit_at'],issues=[brief(t) for t in rows if t['state'] in ISSUES][:30])


def snapshot_write(path,body):
    # On Windows a short-lived reader or antivirus can deny rename. Retry only the
    # publication of the same data, never the operation that produced the snapshot.
    tmp=path.with_name('projection-'+uuid4().hex+'.tmp')
    try:
        tmp.write_text(json.dumps(body,ensure_ascii=False,separators=(',',':')),encoding='utf-8')
        for delay in (.02,.04,.08,.16,.32,.5):
            try:
                os.replace(tmp,path)
                return
            except PermissionError:
                time.sleep(delay)
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def issue_code(exc):
    # Classify locally without retaining the exception, filenames, links or UI content.
    if isinstance(exc,PermissionError):
        return '文件被占用或不可写'
    msg=str(exc)
    for marker,label in (('提交状态未知','回执不明，禁止重发'),('多个商品链接','多条链接待核对'),
                         ('未读到拼多多','未获取有效链接'),('最新屏幕','需重新读屏'),('目标控件','控件变化'),
                         ('位置已变化','目标移位'),('当前可见元素','点击位置未命中'),('坐标超出','坐标越界'),
                         ('界面变化','页面变化'),('前台','前台变化'),('验证','需人工验证'),('授权','需核对授权'),
                         ('暂停','任务暂停'),('检查点字段无效','检查结果字段层级'),('请核对结果字段','按规格核实字段'),
                         ('下一段为参考图','须先核对参考图'),('下一段为','分段顺序不符'),('禁止重发','需先核对回执'),
                         ('顶部未核实','商家或会话未确认'),('点中原会话输入框','输入框未聚焦'),('发送必须','禁止直接发送'),('禁止下单','保护性拦截')):
        if marker in msg:
            return label
    return '请查看对话'


def record_step(root,key,body,options,elapsed,reason,reads):
    if not isinstance(key,str) or len(key)!=20 or any(c not in '0123456789abcdef' for c in key):
        return
    folder=root/'执行记录'
    folder.mkdir(exist_ok=True)
    action=body['action']
    row=(body.get('current') or {}).get('row') if options.get('job') else None
    entry={'time':body['updated'],'row':row if type(row) is int else None,
           'action':action if action in ACTIONS else 'other','phase':body['phase'],
           'ms':elapsed,'issue':reason,'counts':body.get('counts',{})}
    if action=='product_link' and type(reads) is int:
        entry['reads']=reads
    with (folder/(key+'.jsonl')).open('a',encoding='utf8') as out:
        out.write(json.dumps(entry,ensure_ascii=False,separators=(',',':'))+'\n')


class Progress:
    def __init__(self):
        self.history=deque(maxlen=12)
        self.last={}
        self.key=''
        self.run=os.environ.get('SOURCING_RUN_ID','')
        self.path=Path(os.environ['SOURCING_PROGRESS_PATH']) if os.environ.get('SOURCING_PROGRESS_PATH') else None

        self.unsaved=None

    def flush(self):
        if self.unsaved is not None:
            snapshot_write(self.path,self.unsaved)
            self.unsaved=None

    def publish(self, options, action, phase, result=None, elapsed=None, reason=''):
        if self.path is None:
            return
        try:
            key=options.get('batch','')
            if action=='devices':
                if not self.key:
                    return
                key=self.key
            if action=='import_excel' and phase=='done':
                key=result['batch']
            if self.key!=key or (action=='import_excel' and phase=='busy'):
                if not (action=='import_excel' and phase=='done'):
                    self.history.clear()
                self.key=key
                self.last={}
            job=options.get('job','')
            if key and (phase!='busy' or not self.last):
                self.last=projection(key,job)
            body=dict(self.last)
            if not key:
                body['name']=Path(options.get('filename') or '待找图').name[:140]
            if job and key and phase=='busy':
                row=batches.Batch.load(key).rows.get(job)
                if row:
                    body['current']=brief(dict(source=row,state='active'))
            if not job:
                body['current']=None
            label=ACTIONS.get(action,'更新任务进度')
            if action in ('submit','settle','draft'):
                label+=' · '+{'link':'商品链接','image':'参考图','text':'正文'}.get(options.get('segment','text'),'正文')
            now=timestamp()
            if phase!='busy':
                if phase=='done' and action in ('queue','status') and self.history:
                    label=self.history[0]['text']
                    if self.history[0]['row']:
                        recent=self.history[0]
                        body['current']=dict(sheet=recent['sheet'],row=recent['row'],title=recent.get('title',''))
                if action=='submit' and phase=='done':
                    label='提交已尝试，待核对回执'
                elif action=='export' and phase=='done':
                    label='已核验结果副本，新增完成 '+str(result['finished'])+' 行'
                elif action=='import_excel' and phase=='done':
                    label=f"已导入 {body['total']} 行"
                elif action=='product_link' and phase=='done' and result.get('reads',1)>1:
                    label+=f" · 第 {result['reads']} 次读取成功"
                elif action=='checkpoint' and phase=='done' and (options.get('data') or {}).get('queue_state')=='writeback':
                    label='本行结果已保存，待写回'
                if phase=='error':
                    label+='未完成 · '+(reason or '请查看对话')
                row=body.get('current')
                if action not in ('queue','status') or phase=='error' or not self.history:
                    self.history.appendleft({'time':now,'text':label,'row':row['row'] if row else None,
                                             'sheet':row['sheet'] if row else '', 'title':row['title'] if row else '',
                                             'failed':phase=='error','ms':elapsed})
            body.update(schema=1,run=self.run,phase=phase,action=action,label=label,updated=now,events=list(self.history))
            self.path.parent.mkdir(parents=True,exist_ok=True)
            self.unsaved=body
            if phase!='busy' and key:
                try:
                    reads=result.get('reads') if isinstance(result,dict) else None
                    record_step(self.path.parent,key,body,options,elapsed,reason,reads)
                except Exception:
                    print('执行记录暂时无法保存',file=sys.stderr)
            self.flush()
        except Exception as exc:
            # Reporting must never turn a submitted action into a retryable failure.
            print('找图看板暂时无法刷新',type(exc).__name__,file=sys.stderr)

    def watch(self, fn):
        if fn.__name__=='inventory':
            return fn
        signature=inspect.signature(fn)
        @wraps(fn)
        def monitored(*args,**kwargs):
            bound=signature.bind(*args,**kwargs)
            bound.apply_defaults()
            options=bound.arguments
            action=options.get('action',fn.__name__)
            if action=='reserve':
                action=(options.get('data') or {}).get('kind','reserve')
            self.publish(options,action,'busy')
            start=time.monotonic()
            try:
                result=fn(*args,**kwargs)
            except Exception as exc:
                self.publish(options,action,'error',elapsed=round((time.monotonic()-start)*1000),reason=issue_code(exc))
                raise
            self.publish(options,action,'done',result,elapsed=round((time.monotonic()-start)*1000))
            return result
        return monitored
