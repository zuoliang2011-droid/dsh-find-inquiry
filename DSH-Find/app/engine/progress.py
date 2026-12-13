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
    'retry_search': '重查未询价的原行', 'open_search':'返回首页并定位搜图相册', 'select_source':'按原图核对相册缩略图',
    'enable_inquiry': '核对设备并启用本批询价', 'export': '写回并核验 Excel', 'schedule_plan': '检查回访计划',
    'handoff': '交接手机', 'reply': '核对商家回复', 'revisit-start': '只读收集商家回复',
    'revisit-finish': '记录回访结果', 'revisit-release': '保留回访进度', 'revisit-arm': '登记回访时间',
    'enter_chat':'核实商品主页并进入客服','open_plus':'展开客服加号菜单','open_goods':'打开原店商品栏',
    'open_specs':'核对该商品可选规格','pick_spec':'选择原表规格','ask_specs':'准备询问可选规格与包装数据',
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


def projection(key, job, started_ns=None):
    b = batches.Batch.load(key)
    # Read a consistent snapshot without acquiring a write transaction or changing the queue.
    with closing(sqlite3.connect(b.db.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        q=workflow.batch_queue(db,SimpleNamespace(action='queue',batch=b.sha,first_pass=True))
        if started_ns is not None and q.get('inquiry_summary') and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='send_attempt_time'").fetchone():
            q['inquiry_summary']['new_asked']=db.execute("""SELECT COUNT(DISTINCT t.job) FROM send_attempt_time t
                JOIN receipt r USING(job,phase,segment) JOIN batch_job j USING(job)
                WHERE j.workbook_sha256=? AND t.phase='first' AND t.segment='text' AND t.started_ns>=? AND length(r.evidence)>0""",(b.sha,started_ns)).fetchone()[0]
        issues=[dict(t) for t in q['jobs'] if t['state'] in ISSUES or t.get('review_reason')]
        issues.sort(key=lambda t:0 if t['state']=='reconcile' else 1 if t['state'] in ISSUES else 2)
        for item in issues[:30]:
            if item.get('review_reason'):
                item['reason']=' · '.join(filter(None,[item['review_reason'],item.get('reason')]))
                if item['state'] not in ISSUES:
                    item['state']='needs_review'
            if item['state'] not in ('paused','reconcile'):
                continue
            record=db.execute('SELECT phase FROM round WHERE job=? ORDER BY phase DESC LIMIT 1',(item['job'],)).fetchone()
            if record:
                phase=record['phase']
                receipts=workflow.receipt_state(db,item['job'],phase)
                hint=workflow.segment_status(phase,receipts,workflow.send_parts(db,item['job'],phase))['hint']
                item['reason']=hint+'，先核实原会话'+(' · '+str(item['reason']) if item.get('reason') else '，不要重复发送')
    rows=q['jobs']
    current=next((t for t in rows if t['job']==job),None)
    return dict(batch=key,name=b.meta['name'][:140],mode=q['mode'],total=len(rows),counts=q['counts'],inquiry=q['inquiry_summary'],
                paused=q['pause_reason'][:110],current=brief(current),next=brief(q['next']),
                due=q['next_revisit_at'],issue_count=len(issues),issues=[brief(t) for t in issues[:30]])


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
        return '请检查文件占用与写入权限，勿重发'
    msg=str(exc)
    for marker,label in (('请先保存商家和商品截图','缺商品或规格证据，请核对是否仅咨询目标规格'),('请从队列当前行','请按原行进度核对上传和选品状态'),('本段未尝试','回执分段错误，请核对待对账分段，禁止重发'),('导航页面','导航页面变化，请重新读屏'),('价格须附','请用本行价格截图，未取证时先保留候选不填价格'),('队列状态无效','请使用有效行状态，保存候选无需设状态'),('图搜证据','请保留本行图搜截图再判断是否有合适商品'),('缩略图与本行不符','选图已拦截，请按本行原图重新匹配'),('图搜相册','相册已变化，请重新核对本行图片'),('相册中没有唯一','请展开相册核实原图，不能盲选'),('当前启动','请先启用本批询价'),('核准本行明确','先登记所选规格和包装字段'),('区分选中规格价','请注明选中规格价、页面参考价或商家报价'),
                         ('请用导出回读','行状态由导出核验，请勿手动结案'),('商品编号和原链接','请核对商品标识与链接'),('追问必须','只能单独核实缺项再追问'),
                         ('回访范围','请保留原规格，只列缺少的字段'),('回复状态须','请区分未回复、已绑定回复与待核实'),('仅追问','当前行未进入追问，先处理下一行'),
                         ('字段不能覆盖','已发问，不能改动原规格'),('冻结对应','请先确认本段内容'),('无需再次回看','本行未安排回看或已经核实'),
                         ('尚未上传','请先上传该行原图'),('旧记录','历史信息需复核'),('已暂停','请先核实本行进度'),('本行无新正文','历史回复记为待核实，勿调用回访'),
                         ('进度版本','数据已更新，请读取最新进度'),('候选','请核对商家、商品和规格'),('轮到','请处理当前排队的商品'),('提交状态未知','请打开原商家会话确认消息，勿重发'),('多个商品链接','请只复制当前商品的链接'),
                         ('重新截图','请核对原会话并重新截图，勿重发'),('另存','请先另存修改，再恢复原结果并导出'),
                         ('商家或会话','请返回原商家会话，核对店名再读屏'),('关闭','请关闭结果表，再单独导出'),
                         ('未读到拼多多','未获取有效链接'),('最新屏幕','需重新读屏'),('目标控件','控件变化'),
                         ('位置已变化','目标移位'),('当前可见元素','点击位置未命中'),('坐标超出','坐标越界'),
                         ('界面变化','页面变化'),('前台','前台变化'),('验证','需人工验证'),('授权','需核对授权'),
                         ('暂停','任务暂停'),('本行未保存','本行未保存，请核对规格和结果字段'),('请核对结果字段','按规格核实字段'),
                         ('下一段为参考图','须先核对参考图'),('下一段为','分段顺序不符'),('禁止重发','需先核对回执'),
                         ('发送前的截图','请在原会话重新截图，勿重发'),('登记规格','请核对尺寸、数量和款式'),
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
    job=options.get('job') or ''
    row=int(job.rsplit(':',1)[-1]) if job and job.rsplit(':',1)[-1].isdigit() else None
    entry={'time':body['updated'],'row':row if type(row) is int else None,
           'action':action if action in ACTIONS else 'other','phase':body['phase'],
           'ms':elapsed,'issue':reason,'counts':body.get('counts',{})}
    if action in ('draft','submit','settle'):
        if options.get('segment') in ('card','link','image','text'):
            entry['segment']=options['segment']
        if options.get('phase') in ('first','followup'):
            entry['round']=options['phase']
    if action in ('tap','product_link') and type(reads) is int:
        entry['reads']=reads
    with (folder/(key+'.jsonl')).open('a',encoding='utf8') as out:
        out.write(json.dumps(entry,ensure_ascii=False,separators=(',',':'))+'\n')


class Progress:
    def __init__(self):
        self.started_ns=time.time_ns()
        self.history=deque(maxlen=12)
        self.last={}
        self.key=''
        self.picked=[]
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
            if action=='import_excel' and phase=='busy':
                self.picked=[]
            if action=='import_excel' and phase=='done':
                key=result.get('batch','')
                self.picked=[t['batch'] for t in result.get('selected_batches',[])]
            if self.key!=key or (action=='import_excel' and phase=='busy'):
                if not (action=='import_excel' and phase=='done'):
                    self.history.clear()
                self.key=key
                self.last={}
            job=options.get('job','')
            if key and (phase!='busy' or not self.last):
                self.last=projection(key,job,self.started_ns)
            body=dict(self.last)
            if key in self.picked:
                body.update(document_index=self.picked.index(key)+1,document_total=len(self.picked))
            if not key:
                body['name']=Path(options.get('filename') or ('本次勾选的表格' if options.get('selection') else '待找图')).name[:140]
            if job and key and phase=='busy':
                row=batches.Batch.load(key).rows.get(job)
                if row:
                    body['current']=brief(dict(source=row,state='active'))
            if not job:
                body['current']=None
            label=ACTIONS.get(action,'更新任务进度')
            if action in ('submit','settle','draft'):
                label+=' · '+{'card':'商品卡','link':'历史链接','image':'历史参考图','text':'正文'}.get(options.get('segment','text'),'正文')
            now=timestamp()
            if phase!='busy':
                if phase=='done' and action in ('queue','status') and self.history:
                    label=self.history[0]['text']
                    if self.history[0]['row']:
                        recent=self.history[0]
                        body['current']=dict(sheet=recent['sheet'],row=recent['row'],title=recent.get('title',''))
                if action=='prepare_question' and phase=='done' and isinstance(result,dict) and result.get('next_segment') is None and options.get('phase')=='followup':
                    label='不满足追问条件，未发送'
                elif phase=='done' and isinstance(result,dict) and result.get('phase')=='followup' and result.get('next_segment')=='text':
                    label='已准备追问缺项，尚未发送'
                elif phase=='done' and isinstance(result,dict) and result.get('stopped'):
                    label='本组询价完成，请只读核实商家回复' if result.get('collection_due') else str(result.get('reason') or result.get('next') or '待核实，处理下一行')[:100]
                elif action=='submit' and phase=='done':
                    label='提交已尝试，待核对回执'
                elif action=='export' and phase=='done':
                    label='结果目录占用，已核验独立副本，原目录未更新' if result.get('snapshot_only') else '已核验文件，本次写回 '+str(result['finished'])+' 行'
                elif action=='import_excel' and phase=='done':
                    label=f"已导入 {body['total']} 行"
                elif action=='product_link' and phase=='done' and result.get('reads',1)>1:
                    label+=f" · 第 {result['reads']} 次读取成功"
                elif action=='checkpoint' and phase=='done' and (options.get('data') or {}).get('queue_state')=='no_match':
                    label='未找到合适的商品，未询价，继续下一行'
                elif action=='checkpoint' and phase=='done' and (options.get('data') or {}).get('queue_state')=='writeback':
                    label='未确认本轮正文，请先核对原会话，勿重发' if isinstance(result,dict) and result.get('queue_state')=='needs_review' else '本行结果已保存，待写回'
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
                    diagnostic=reason
                    if phase=='done' and isinstance(result,dict):
                        if result.get('snapshot_only'):
                            diagnostic='已另存核验副本，原目录未更新'
                        elif result.get('stopped'):
                            diagnostic='已停止本行或等待收集，不自动重试'
                        elif action=='open_search':
                            diagnostic={'album':'到达图搜相册','blocked':'存在草稿或受限页面','unknown':'无法判断页面','loading':'相册加载中','results':'已在结果页'}.get(result.get('page'),'未到达相册')
                    record_step(self.path.parent,key,body,options,elapsed,diagnostic,reads)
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
