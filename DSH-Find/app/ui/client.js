/** Client-only presentation for the portable sourcing workspace. */
window.__ModuleLoader__.load({
  id: 'dsh-sourcing-ui',
  factory(require) {
    const { createElement, Fragment, useState, useRef, useEffect } = require('react')
    const h = createElement
    const stateNames = {
      ready: '待找货', no_match: '未找到合适的商品', needs_image: '待补图', needs_review: '待核实', awaiting_approval: '待授权',
      paused: '已暂停', reconcile: '核对原会话，勿重发', followup: '待追问', writeback: '待写回',
      waiting_reply: '待回复', revisit_in_progress: '回访中', finished: '已完成', active: '操作中',
    }
    const clock = value => new Date(value).toLocaleTimeString('zh-CN', { hour12: false })
    const shortRow = item => item ? `${item.sheet} · 第 ${item.row} 行` : ''
    const boardStyle = `
      .src-progress { --ink:var(--dsw-alias-label-primary); --muted:var(--dsw-alias-label-secondary); --edge:var(--dsw-alias-border-l3); --blue:var(--dsw-alias-state-business-primary); --warn:light-dark(#99540d,#ffc379); --ok:light-dark(#107253,#58d4a8); color:var(--ink); box-sizing:border-box; min-width:0; flex:0 0 auto; margin:10px 18px 6px; font-size:13px; font-variant-numeric:tabular-nums; line-height:1.5; container-type:inline-size; }
      .src-stack { flex:none; min-width:0; max-height:49vh; overflow:auto; overscroll-behavior:contain; padding-bottom:3px; }
      [data-content-phase='hero'] .src-stack { margin-top:38px; max-height:57vh; }
      .src-stack .src-progress { --blue:light-dark(#106a68,#74d9cc); --tint:light-dark(#eff8f6,#173632); --soft:light-dark(#f5f8fa,#22272e); --dark:light-dark(#1c3542,#deeeef); --edge:light-dark(#dce5e8,#394149); --muted:light-dark(#5b6e7b,#b0bec8); }
      .src-stack .src-panel { border-radius:12px; }
      .src-stack button:disabled { opacity:.55;cursor:not-allowed; }
      .src-stack .src-work-top,.src-picker-head,.src-picker-bottom,.src-filters,.src-filter-bar,.src-filter-bar label,.src-work-top strong { display:flex;align-items:center;gap:10px; }
      .src-work-top { padding:13px 16px;background:linear-gradient(106deg,var(--tint),var(--dsw-alias-bg-base) 85%);flex-wrap:wrap; }
      .src-work-top strong { font-size:17px;font-weight:650;letter-spacing:.025em;color:var(--dark);white-space:nowrap; }
      .src-work-top svg,.src-source svg { color:var(--blue);flex-shrink:0; }
      .src-work-top .src-chosen { font-size:13px; text-align:right;color:var(--muted);min-width:105px; }
      .src-work .src-primary { display:inline-flex;align-items:center;justify-content:center;gap:6px;background:light-dark(#106762,#81ded1);color:light-dark(#fff,#0a2b2a);font-weight:600;border-radius:8px;padding:8px 14px;white-space:nowrap; }
      .src-work .src-primary svg {color:inherit}
      .src-work .src-primary:hover {background:light-dark(#0d554f,#a1ede3)}
      .src-work .src-more {font-size:12px;color:var(--muted)}
      .src-presets { display:grid; grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;padding:12px 16px 5px; }
      .src-work .src-presets button { display:flex;align-items:center;gap:10px;text-align:left;position:relative;min-height:66px;border:1px solid var(--edge);white-space:normal;border-radius:9px;padding:10px 11px;line-height:1.4; }
      .src-tile-icon { width:32px;height:32px;display:grid;place-items:center;border-radius:9px;background:var(--tint);color:var(--blue);flex-shrink:0; }
      .src-work .src-presets button[data-task='ask'] .src-tile-icon,.src-presets button[data-task='retry'] .src-tile-icon { background:light-dark(#fff2df,#432f1c);color:var(--warn); }
      .src-presets b { display:block;font-weight:600;font-size:14px;color:var(--dark); }
      .src-work small {display:block;font-size:12px;color:var(--muted);margin-top:3px; }
      .src-work .src-presets button:hover,.src-work .src-presets button[aria-pressed=true] {border-color:var(--blue);background:var(--tint); }
      .src-work .src-presets button[aria-pressed=true] {box-shadow:inset 0 0 0 .5px var(--blue); }
      .src-presets em {font-style:normal;font-size:11px;font-weight:500;color:var(--warn);background:color-mix(in srgb,currentColor 9%,transparent);padding:1px 5px;border-radius:4px;position:absolute;right:10px;top:11px; }
      .src-presets button>span:nth-child(2) {min-width:0;}
      .src-stack .src-head strong {font-weight:600;}
      .src-stack .src-usb .src-panel button:not(.src-danger) { color:var(--blue); }
      .src-stack .src-usb .src-desc {white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
      .src-stack .src-work-tip {overflow-wrap:anywhere;}
      .src-stack .src-tag {font-weight:500;}
      .src-stack:has([data-sourcing-board]) + [data-conversation-scroll] [data-sourcing-home] { font-size:17px; }
      @media (max-width:710px) { .src-stack .src-usb .src-desc {white-space:normal;} }
      .src-work-tip { color:var(--muted);font-size:12px;padding:4px 16px 10px; }
      .src-dialog {width:min(720px,94vw);max-width:94vw;max-height:90dvh;margin:auto;border-radius:16px;padding:0;color:var(--ink);background:var(--dsw-alias-bg-base);border:1px solid var(--edge);box-shadow:0 20px 72px #07152138;overflow:hidden;font-size:14px; }
      .src-dialog[open] {display:flex;flex-direction:column;}
      .src-dialog::backdrop {background:rgba(12,29,40,.36);backdrop-filter:blur(3px)}
      .src-dialog button {color:var(--blue);cursor:pointer;font:inherit;border:0;background:transparent;white-space:nowrap;padding:6px 9px;border-radius:7px; }
      .src-dialog button:not(.src-primary):hover { background:var(--tint) }
      .src-dialog button:focus-visible,.src-dialog input:focus-visible,.src-dialog select:focus-visible { outline:2px solid var(--blue);outline-offset:1px; }
      .src-picker-head {padding:17px 22px 0;color:var(--muted);font-size:12px; }
      .src-picker-head strong { font-size:19px;color:var(--ink);font-weight:650; }
      .src-picker-head button { margin-left:auto;font-size:23px;line-height:1;color:var(--muted); }
      .src-folder { padding:4px 22px 14px;font-size:12px;color:var(--muted);overflow-wrap:anywhere; }
      .src-filters {padding:0 22px 14px;flex-wrap:wrap;gap:8px; }
      .src-filters input,.src-filters select {font:inherit;font-size:13px;background:var(--dsw-alias-bg-base);border:1px solid var(--edge);border-radius:8px;height:36px;padding:0 10px;color:var(--ink);min-width:0; }
      .src-filters input {flex:1;min-width:130px; }
      .src-filters button {background:var(--tint);color:var(--blue);font-size:13px; }
      .src-filter-bar {background:var(--soft);color:var(--muted);font-size:12px;justify-content:space-between;padding:5px 22px; }
      .src-filter-bar button[aria-pressed=true] {background:var(--tint);font-weight:600; }
      .src-dialog label,.src-dialog input[type=checkbox] {cursor:pointer; }
      .src-dialog input[type=checkbox] {width:16px;height:16px;margin:0;accent-color:var(--blue);appearance:auto;flex-shrink:0; }
      .src-list {overflow:auto;min-height:86px;max-height:46vh;overscroll-behavior:contain; }
      .src-list p {padding:22px;line-height:1.7;color:var(--muted); }
      .src-source {display:grid;align-items:center;grid-template-columns:16px 22px minmax(0,1fr) 135px 72px;gap:10px;padding:10px 22px;border-bottom:1px solid var(--edge); }
      .src-source b {font-weight:550;overflow-wrap:anywhere; }
      .src-source time,.src-source>small {font-size:12px;text-align:right;color:var(--muted); }
      .src-source span small {overflow-wrap:anywhere; }
      .src-source:hover {background:var(--soft); }
      .src-source[data-selected=true] {background:var(--tint); }
      .src-picker-bottom {padding:15px 20px;border-top:1px solid var(--edge);gap:7px; }
      .src-picker-bottom button:nth-child(3) {margin-left:auto;color:var(--muted); }
      .src-metrics {display:grid;grid-template-columns:repeat(5,minmax(0,1fr));margin:0 14px 10px;padding:10px 0;background:var(--soft);border-radius:9px; }
      .src-metrics span {display:flex;flex-direction:column-reverse;padding:0 12px;font-size:12px;gap:1px; }
      .src-metrics span + span {border-left:1px solid var(--edge); }
      .src-metrics b {font-size:21px;line-height:1.2;font-weight:620; }
      .src-stack .src-detail>div {padding:8px 0;align-items:center; }
      .src-stack .src-foot button[aria-expanded=true] { background:var(--tint);color:var(--blue); }
      @container (max-width:780px) {
        .src-presets {gap:7px;padding-inline:12px;}
        .src-work .src-presets button {gap:7px;padding:9px 8px;}
        .src-presets em {top:10px;right:8px;}
        .src-tile-icon {width:26px;height:29px;}
      }
      @container (max-width:645px) {
        .src-presets {grid-template-columns:repeat(2,minmax(0,1fr)); }
        .src-work .src-presets button {min-height:49px; }
        .src-work-top {padding:10px 12px;gap:6px; }
        .src-work-top strong {font-size:15px;flex:1; }
        .src-work-top .src-chosen {order:5;flex-basis:100%;text-align:left; }
        .src-metrics span {padding:0 6px;font-size:11px; }
        .src-metrics b {font-size:17px; }
      }
      @container (max-width:465px) {
        .src-presets small,.src-tile-icon {display:none; }
        .src-presets em {position:static;margin-left:auto; }
        .src-work .src-presets button {min-height:38px; }
        .src-presets b {font-size:13px; }
      }
      @media (max-width:610px) {
        .src-source {grid-template-columns:16px 18px minmax(0,1fr) auto;gap:7px;padding:10px 15px; }
        .src-source time {grid-column:3;grid-row:2;text-align:left; }
        .src-filters,.src-filter-bar,.src-picker-bottom,.src-picker-head,.src-folder {padding-inline:15px; }
        .src-picker-bottom {gap:3px;flex-wrap:wrap;font-size:13px; }
      }
      .src-stack .src-progress + .src-progress { margin-top:6px; }
      .src-stack .src-panel { max-height:none; overflow:hidden; }
      .src-usb .src-head { gap:7px; flex-wrap:wrap; }
      .src-usb .src-head strong { display:inline-flex; align-items:center; gap:6px; }
      .src-usb .src-head strong svg { color:var(--muted); }
      .src-usb .src-tag { display:inline-flex; gap:6px; align-items:center; }
      .src-usb .src-tag::before { content:''; display:block; height:6px; width:6px; border-radius:50%; background:currentColor; }
      .src-usb .src-desc { min-width:115px; flex:1; font-size:12px; color:var(--muted); overflow-wrap:anywhere; }
      .src-usb .src-actions { margin-left:auto; display:flex; flex-wrap:wrap; gap:2px; }
      .src-usb .src-panel button { font-size:12px; color:var(--dsw-alias-label-primary-bluish); }
      .src-usb .src-panel button:disabled { opacity:.52; cursor:default; }
      .src-usb .src-panel button[aria-expanded=true],.src-usb .src-panel .src-action { color:var(--blue); background:color-mix(in srgb,currentColor 9%,transparent); }
      .src-guidance { padding:10px 15px; border-top:1px solid var(--edge); overflow-wrap:anywhere; }
      .src-guidance p { margin:3px 0 6px; }
      .src-guidance summary { cursor:pointer; font-weight:500; padding-block:3px; }
      .src-steps { display:flex; gap:5px 16px; flex-wrap:wrap; padding:6px 15px; border-top:1px solid var(--edge); font-size:12px; color:var(--muted); }
      .src-steps .is-next { color:var(--blue); }
      .src-signal { margin:0 15px 7px; font-size:12px; overflow-wrap:anywhere; }
      .src-usb .src-danger { color:light-dark(#af372c,#ffa39a); }
      @container (max-width: 690px) {
        .src-usb .src-desc { order:5; flex-basis:100%; }
        .src-usb .src-panel button { padding-inline:5px; }
        .src-steps { gap:3px 10px; padding-inline:10px; }
      }
      .src-progress * { box-sizing:border-box; }
      .src-panel { max-width:960px; margin:auto; border:1px solid var(--edge); border-radius:14px; background:var(--dsw-alias-bg-base); overflow:auto; max-height:min(38vh,340px); overscroll-behavior:contain; }
      .src-panel button { border:0; cursor:pointer; color:inherit; background:none; font:inherit; padding:3px 7px; border-radius:6px; white-space:nowrap; }
      .src-panel button:hover { background:var(--dsw-alias-interactive-bg-hover); }
      .src-panel button:focus-visible { outline:2px solid var(--blue); outline-offset:-2px; }
      .src-head,.src-row,.src-foot,.src-bits { display:flex; align-items:center; gap:10px; min-width:0; }
      .src-head { padding:9px 10px 9px 15px; }
      .src-head strong { font-size:14px; font-weight:500; white-space:nowrap; }
      .src-clip { white-space:nowrap; text-overflow:ellipsis; overflow:hidden; min-width:0; flex:1; }
      .src-light { color:var(--muted); font-size:12px; }
      .src-tag { border-radius:5px; padding:2px 7px; color:var(--blue); background:color-mix(in srgb,currentColor 10%,transparent); font-size:12px; white-space:nowrap; }
      .src-warn { color:var(--warn); }
      .src-good { color:var(--ok); }
      .src-percent { white-space:nowrap; font-weight:500; }
      .src-line { height:5px; background:var(--dsw-alias-border-l2); overflow:hidden; border-radius:4px; margin:0 15px; }
      .src-line > div { height:100%; border-radius:inherit; background:var(--blue); }
      .src-line > .src-full { background:var(--ok); }
      .src-bits { flex-wrap:wrap; gap:4px 20px; padding:9px 15px 4px; }
      .src-bits span { white-space:nowrap; }
      .src-bits b { margin-left:5px; font-size:14px; font-weight:500; }
      .src-row { margin:3px 15px 9px; gap:8px; }
      .src-foot { background:color-mix(in srgb, var(--ink) 2.5%, transparent); padding:5px 9px 5px 15px; border-top:1px solid var(--edge); gap:3px; }
      .src-foot button { font-size:12px; color:var(--dsw-alias-label-primary-bluish); }
      .src-foot button[aria-expanded=true] { background:var(--dsw-alias-interactive-bg-hover); }
      .src-detail { padding:5px 15px 10px; border-top:1px solid var(--edge); }
      .src-detail > div { display:flex; flex-wrap:wrap; align-items:baseline; gap:5px 12px; padding:4px 0; overflow-wrap:anywhere; }
      .src-detail > div + div { border-top:1px solid var(--dsw-alias-border-l1); }
      .src-detail time { min-width:54px; }
      .src-issue { flex:1 1 185px; }
      .src-reason { font-size:12px; color:var(--muted); flex:1 1 190px; }
      @container (max-width: 560px) {
        .src-head { gap:6px; padding:8px 6px 8px 10px; flex-wrap:wrap; }
        .src-head .src-file { order:5; flex:1 0 100%; }
        .src-head .src-percent { margin-left:auto; }
        .src-head strong { font-size:13px; }
        .src-bits { gap:2px 12px; padding:7px 10px 4px; }
        .src-bits span { font-size:12px; }
        .src-row { margin:3px 10px 7px; flex-wrap:wrap; gap:2px 6px; }
        .src-row .src-clip { flex-basis:100%; }
        .src-foot { padding-left:10px; flex-wrap:wrap; }
        .src-line { margin:0 10px; }
        .src-foot .src-light { min-width:90px; }
      }
      @media (max-width: 700px) { .src-progress { margin-inline: 9px; } }
    `

    // A single subscription per Web application, even if the user splits conversation views.
    function monitor() {
      let snapshot = { data: null, offline: false }
      let stopped = false, timer, request, revision = ''
      const listeners = new Set()
      const emit = next => { snapshot = next; for (const listener of listeners) listener() }
      async function refresh() {
        if (stopped || request || document.hidden) return
        clearTimeout(timer)
        request = new AbortController()
        const deadline = setTimeout(() => request?.abort(), 5000)
        try {
          const response = await fetch('sourcing/progress', { cache:'no-store', credentials:'same-origin', signal:request.signal })
          if (!response.ok) throw new Error('progress unavailable')
          const data = await response.json()
          const id = data.idle ? 'idle' : data.updated + '/' + data.phase + '/' + data.previous
          const stale = !data.idle && !data.paused && data.phase !== 'error' && data.action !== 'release' &&
            (data.phase === 'busy' || Boolean(data.counts?.ready || data.counts?.writeback || data.counts?.followup)) &&
            Date.now() - Date.parse(data.updated) > 180000
          if (!stopped && (id !== revision || stale !== snapshot.stale || snapshot.offline)) {
            revision = id
            emit({ data: data.idle ? null : data, offline: false, stale })
          }
        } catch (error) {
          if (!stopped && !snapshot.offline) emit({ ...snapshot, offline: true })
        } finally {
          clearTimeout(deadline)
          request = null
          if (!stopped && !document.hidden) timer = setTimeout(refresh, snapshot.offline ? 4000 : 1500)
        }
      }
      return {
        store: { getSnapshot: () => snapshot, subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn) } },
        start() {
          document.addEventListener('visibilitychange', refresh)
          void refresh()
          return () => { stopped = true; clearTimeout(timer); request?.abort(); document.removeEventListener('visibilitychange', refresh) }
        },
      }
    }

    function MatchReview({batch}) {
      const [state,setState]=useState(null), [busy,setBusy]=useState(false), [notice,setNotice]=useState('')
      async function read(page=0,token='',verdict='') {
        if (busy) return
        setBusy(true);setNotice('')
        try {
          const response=await fetch('sourcing/matches',{method:'POST',headers:{'Content-Type':'application/json','X-Sourcing-Review':'1'},body:JSON.stringify({batch,page,token,verdict})})
          if (!response.ok) throw Error('changed')
          setState(await response.json())
          if (token) setNotice(verdict==='撤销'?'已撤销个人标记。':'已记入本买家的匹配规则，不会自动重发。')
        } catch {setNotice('当前候选或证据已变化，请刷新后重新核对。')}
        finally {setBusy(false)}
      }
      useEffect(()=>{read()},[batch])
      const button=(label,fn)=>h('button',{type:'button',disabled:busy,onClick:fn},label)
      return h('div',{className:'src-detail','data-match-review':''},
        h('div',null,h('strong',null,'匹配反馈'),state&&h('span',{className:'src-light'},`本买家累计 · 自动参考 ${state.counts.auto||0} 条 · 人工标记 ${state.counts.manual||0} 条`),button('刷新',()=>read(state?.page||0))),
        h('div',{role:'status'},busy?'正在核对图片…':notice||'左侧是需求原图，右侧是商品主页。可选填匹配结果，纠错不改旧回执。'),
        state&&!state.rows.length&&h('div',null,'暂无可比对的商品主页和原图。'),
        state?.rows.map(r=>h('div',{key:r.token},
          ...r.pics.map((src,i)=>h('img',{src,key:i,alt:i?'商品主页':'需求原图',style:{objectFit:'contain',width:'min(44%,116px)',height:'144px',borderRadius:'6px',border:'1px solid var(--edge)'}})),
          h('div',{style:{minWidth:'145px',flex:'1 1 185px'}},h('strong',null,shortRow(r)+' · '+r.target),h('div',null,r.name),h('div',{className:'src-light'},r.title),
            r.priority.length>0&&h('div',{className:'src-warn'},'本次重点核对 '+r.priority.join('、')),
            h('select',{'aria-label':shortRow(r)+' 匹配结果',disabled:busy,value:r.owner,onChange:e=>read(state.page,r.token,e.target.value),style:{fontSize:'13px',color:'var(--ink)',background:'var(--dsw-alias-bg-l1,Canvas)',border:'1px solid var(--edge)',padding:'4px',borderRadius:'5px',marginTop:'5px'}},
              h('option',{disabled:true,value:''},'选填匹配结果'),state.choices.filter(x=>x!=='撤销'||r.owner).map(x=>h('option',{key:x,value:x},x==='撤销'?'撤销标记':x)))))),
        state?.total>4&&h('div',null,state.page>0&&button('上一页',()=>read(state.page-1)),`第 ${state.page+1} / ${Math.ceil(state.total/4)} 页`,(state.page+1)*4<state.total&&button('下一页',()=>read(state.page+1))))
    }
    function Panel({ data: d, offline, stale }) {
      const [folded, setFolded] = useState(d.previous)
      const [tab, setTab] = useState('')
      const counts = d.counts || {}
      const total = d.total || 0
      const done = counts.finished || 0
      const waiting = (counts.waiting_reply || 0) + (counts.revisit_in_progress || 0)
      const blocked = ['needs_image','needs_review','reconcile','awaiting_approval','paused'].reduce((n,k) => n+(counts[k]||0),0)
      const issues = d.issue_count ?? blocked
      const unmatched=counts.no_match||0
      const pending = Math.max(0,total-done-waiting-blocked-unmatched-(counts.writeback||0))
      const staged=counts.writeback||0
      const collected=Math.min(total,done+staged)
      const summary=d.inquiry
      const incomplete=summary && (summary.complete_specs<total || summary.asked<total)
      const finished = total>0 && done === total && !incomplete
      const percent = total ? Math.floor(done*100/total) : 0
      const flag = offline ? '连接中断' : d.previous ? '上次进度' : stale ? '等待更新' : d.phase==='error' ? '操作异常' : d.paused ? '已暂停' : d.phase==='busy' ? (d.action==='enable_inquiry'?'核对设备':'执行中') : finished ? '已完成' : counts.reconcile ? '先核对消息' : !pending && waiting && !issues && !staged ? '待回复' : incomplete && (d.action==='release' || done===total) ? '询价有缺项' : d.action==='release' ? '已交还手机' : !pending && counts.writeback ? '待写回' : !pending && issues ? '需处理' : '进行中'
      const closedWithMisses=unmatched>0 && done+unmatched===total && !offline && !stale && !d.previous && !d.paused && d.phase==='done' && !issues && !staged
      const warning = offline || stale || d.paused || d.phase==='error' || counts.reconcile || flag==='需处理' || flag==='询价有缺项' || closedWithMisses
      const tagStyle = warning ? 'src-warn' : finished ? 'src-good' : ''
      const row = d.current || d.next
      const label = d.paused ? '暂停原因 · '+d.paused : stale ? '超过 3 分钟没有新进展，请检查手机和网络，勿重复提交' : d.phase==='busy' && !offline && !d.previous ? '正在'+d.label : '最近动作 · '+d.label
      const item = (name,n,style) => h('span',{className:style},name,h('b',null,n))
      const tabButton = (name,text) => h('button',{type:'button','aria-expanded':tab===name,onClick:()=>setTab(tab===name?'':name)},tab===name?'收起明细':text)
      const detail = tab==='events' ? d.events.map((e,i)=>h('div',{key:i},h('time',{className:'src-light'},clock(e.time)),e.row && h('span',null,shortRow(e)),h('span',{className:e.failed?'src-warn':''},e.text),Number.isFinite(e.ms) && h('span',{className:'src-light'},`${(e.ms/1000).toFixed(2)} 秒`))) : (d.issues||[]).map((e,i)=>h('div',{key:i},h('span',{className:'src-warn'},stateNames[e.state]),h('span',{className:'src-issue'},shortRow(e)+' · '+e.title),h('span',{className:'src-reason'},e.reason)))
      return h('section',{className:'src-progress','data-sourcing-board':'','aria-label':'找图任务执行看板'},
        h('div',{className:'src-panel'},
          h('div',{className:'src-head'},h('strong',null,d.document_total>1?`采购进度 · 第 ${d.document_index}/${d.document_total} 份`:'采购进度'),h('span',{className:'src-tag '+tagStyle,role:'status'},closedWithMisses?'已处理，有未匹配项':flag),
            h('span',{className:'src-clip src-light src-file',title:d.name},d.name),
            staged>0 && h('span',{className:'src-light'},`已保存 ${collected}/${total} 行 · 待写回 ${staged} 行`),
            total>0 && h('span',{className:'src-light'},'文件写回'),
            h('span',{className:'src-percent',title:'写回只代表文件保存并回读，询价和缺项请看下方明细'},total ? `${done} / ${total} 行 · ${percent}%` : '准备中'),
            h('button',{type:'button','aria-expanded':!folded,onClick:()=>setFolded(!folded)},folded?'展开':'收起')),
          !folded && h(Fragment,null,
            summary && h('div',{className:'src-metrics'},item('本批累计正文',summary.asked),Number.isInteger(summary.new_asked) && item('本次启动后新增',summary.new_asked),item('历史回复',summary.history),item('尺寸毛重齐全',summary.complete_specs,'src-good'),item('缺毛重',summary.missing_weight,summary.missing_weight?'src-warn':'')),
            total>0 && h('div',{className:'src-line',role:'progressbar','aria-label':'已核验行数','aria-valuemin':0,'aria-valuemax':total,'aria-valuenow':done},h('div',{className:finished?'src-full':'',style:{width:percent+'%'}})),
            total>0 && h('div',{className:'src-bits'},item('已核验写回',done,'src-good'),item('待找货',counts.ready||0),unmatched>0 && item('未找到合适的商品',unmatched),counts.followup ? item('待追问',counts.followup) : null,item('待回复',waiting),item('待写回',counts.writeback||0),item('需处理',issues,issues?'src-warn':'')),
            h('div',{className:'src-row'},h('span',{className:d.phase==='error'?'src-warn':'',title:label},label),
              row && h('span',{className:'src-light src-clip',title:row.title},(d.current?'':'下一项 · ')+shortRow(row)+' · '+row.title)),
            h('div',{className:'src-foot'},h('span',{className:'src-light src-clip',title:d.due?new Date(d.due).toLocaleString('zh-CN'):undefined},
              offline ? '显示上次记录，正在重连' : (d.mode==='packaging_inquiry'?'询价批次':d.mode?'仅找货':'导入')+' · '+clock(d.updated)+' 更新'+(d.due?' · 下次回看预计 '+clock(d.due)+'，请核实是否已登记':'')),
              issues>0 && tabButton('issues','需处理 ('+issues+')'),d.batch&&tabButton('match','匹配反馈'),tabButton('events','执行记录')),
            tab==='match' ? h(MatchReview,{key:d.batch,batch:d.batch}) : tab && h('div',{className:'src-detail'},detail.length ? detail : '暂无记录',tab==='issues'&&issues>30&&h('div',{className:'src-light'},'显示前 30 项，其余可在批次结果中查看')))))
    }
    const usbCopy = {
      starting:['检测中','正在连接本机设备服务'], missing:['未连接','用可传数据的 USB 线连接一台安卓手机'],
      unsupported:['未发现真机','不支持模拟器、无线连接或 iPhone，请用 USB 连接安卓真机'],
      unauthorized:['等待授权','解锁手机，在「允许 USB 调试」窗口确认这台电脑'],
      offline:['设备离线','重新插拔数据线，解锁手机并检查调试授权'], multiple:['多台设备','请选择目标手机，无法区分时请只保留一台'],
      noapp:['未检测到拼多多','USB 已授权，请检查拼多多安装情况'], locked:['请解锁','USB 已授权，解锁后请保持拼多多在前台'],
      background:['已连接','USB 已授权，请打开拼多多'], foreground:['拼多多在前台','USB 已授权，可进行读屏体检'],
      verify:['需要验证','请本人在手机上完成登录或验证，然后重新体检'],
      unreadable:['读屏未通过','请核对调试权限、解锁和拼多多页面，再重新体检'],
      unknown:['已连接','USB 已授权，前台状态待核实，请打开拼多多后体检'], ready:['读屏通过','请核对买家账号'],
      stale:['状态待更新','请检查启动窗口和 USB 连接，暂时无法确认手机状态'],
      error:['检测异常','检查 USB 驱动和调试权限，或运行「2-环境体检.cmd」'],
      lost:['服务未连接','请检查电脑上的启动窗口，手机状态暂时未知'],
    }
    function deviceFeed() {
      const listeners=new Set()
      let current={phone:{state:'starting'}},timer,stopped=false,reading=false,waiting=null,noteUntil=0
      const update=patch=>{current={...current,...patch}; for(const fn of listeners) fn()}
      const request=(options={})=>fetch('sourcing/usb',{cache:'no-store',credentials:'same-origin',signal:AbortSignal.timeout(5000),...options})
      async function read() {
        if(stopped || reading || document.hidden) return
        reading=true
        clearTimeout(timer)
        try {
          const response=await request()
          if(!response.ok) throw Error()
          const phone=await response.json()
          const selected=Boolean(document.querySelector('[data-composer-seat] [aria-label^="选择模型，当前"],[data-composer-seat] [aria-label^="Select model, current"]'))
          let patch={phone,selected}
          if(waiting && (waiting.id===phone.receipt?.id || Date.now()>waiting.until)) {
            const ok=waiting.id===phone.receipt?.id && phone.receipt.ok
            patch.busy=false
            patch.note=ok ? ({refresh:'已重新检测',check:'读屏通过。请在手机上核对实际登录账号。',switch:phone.held?'已暂停原批次，可以断开旧手机。':'已交还手机，可以连接新设备。',select:'已选中手机，请核对型号。',resume:'已解除批次暂停。请在原对话中说“继续原批次，先核对回执，不发送”。'}[waiting.action]) : (waiting.id!==phone.receipt?.id?'本机服务响应超时，请重新检测。':waiting.action==='check'?'读屏体检未通过，请查看上方手机状态。':'本次操作未完成，请核对设备和批次状态。')
            noteUntil=Date.now()+(waiting.action==='resume'?30000:5500)
            waiting=null
          } else if(!waiting && (phone.state!==current.phone.state || Date.now()>noteUntil)) patch.note=''
          if(!stopped) update(patch)
        } catch { if(!stopped) { waiting=null; update({phone:{state:'lost'},busy:false,note:''}) } }
        finally { reading=false; if(!stopped && !document.hidden) timer=setTimeout(read,waiting?400:1500) }
      }
      async function send(action,device=current.phone.device || '') {
        if(current.busy) return
        update({busy:true,note:''})
        try {
          const response=await request({method:'POST',headers:{'X-Usb-Action':action,'X-Usb-Device':device,'X-Usb-Batch':current.phone.batch || ''}})
          if(response.status!==202) throw Error()
          waiting={action,id:(await response.json()).id,until:Date.now()+26000}
          void read()
        } catch { update({busy:false,note:'暂未受理，请等待上一次检测结束后重试。'}) }
      }
      return {store:{getSnapshot:()=>current,subscribe(fn){listeners.add(fn);return ()=>listeners.delete(fn)}},send,
        start(){document.addEventListener('visibilitychange',read);void read();return ()=>{stopped=true;clearTimeout(timer);document.removeEventListener('visibilitychange',read)}}}
    }
    function Devices({feed,send,board}) {
      const {phone:p,busy,note,selected}=feed
      const [tab,setTab]=useState('')
      const [confirmed,setConfirmed]=useState('')
      const [name,tip]=usbCopy[p.state] || usbCopy.stale
      const canCheck=['foreground','ready','verify','unreadable','unknown'].includes(p.state)
      const ok=p.state==='ready'
      const tag=ok?'src-good':['missing','offline','error','lost','unreadable'].includes(p.state)?'src-danger':['starting','foreground'].includes(p.state)?'':'src-warn'
      const facts=[p.model,p.android && 'Android '+p.android,p.battery!=null && `${p.battery}%${p.charging?' 充电中':''}`,p.screen,p.bound && '任务已绑定',tip].filter(Boolean).join(' · ')
      const button=(text,action,attr={})=>h('button',{type:'button',onClick:action,...attr},text)
      const toggle=(key,label)=>button(tab===key?'收起说明':label,()=>{setTab(tab===key?'':key);setConfirmed('')},{'aria-expanded':tab===key})
      const confirmId=p.device+'/'+p.batch
      const steps=[['选择模型',selected],['连接手机',!!p.device],['拼多多读屏',ok],['导入 Excel',Boolean(board?.batch && !board.previous)]]
      const next=steps.findIndex(item=>!item[1])
      const readHelp='体检会按需将随包组件 u2.apk 复制到手机临时目录，读取拼多多界面控件。不会点击、截图或发送消息。'
      return h('section',{className:'src-progress src-usb','data-sourcing-usb':'','aria-label':'手机设备管理'},
        h('div',{className:'src-panel'},
          h('div',{className:'src-head'},h('strong',null,h('svg',{width:16,height:18,viewBox:'0 0 18 20',fill:'none',stroke:'currentColor',strokeWidth:1.5,'aria-hidden':true},h('rect',{x:3.5,y:1.5,width:11,height:17,rx:2.5}),h('path',{d:'M7.5 15.5h3',strokeLinecap:'round'})),'手机'),
            h('span',{role:'status',className:'src-tag '+tag},name),
            h('span',{className:'src-desc',title:p.updated?'最近检测 '+clock(p.updated):tip},facts),
            h('div',{className:'src-actions'},button('重新检测',()=>send('refresh'),{disabled:busy}),
              canCheck && button('读屏体检',()=>setTab(tab==='check'?'':'check'),{className:'src-action',disabled:busy,'aria-expanded':tab==='check'}),
              toggle('help','连接教程'),toggle('switch',p.held?'恢复与换机':'更换手机'))),
          (p.held || p.changed) && h('div',{className:'src-signal src-warn'},p.changed?'检测到新手机，请核对买家并进行读屏体检。':'',p.held?'原批次已暂停，发送授权已撤销。请核对账号后再恢复。':''),
          (busy||note) && h('div',{className:'src-signal src-light',role:'status'},busy?'正在处理，请稍候…':note),
          p.options?.length>1 && h('div',{className:'src-steps'},p.options.map(o=>button((o.id===p.device?'已选 · ':'')+o.name,()=>send('select',o.id),{key:o.id,disabled:busy||p.bound||o.id===p.device}))),
          tab==='help' && h('div',{className:'src-steps'},steps.map(([label,done],i)=>h('span',{key:label,className:done?'src-good':i===next?'is-next':''},(done?'✓ ':`${i+1}  `)+label)),h('span',{className:'src-light'},'V1.0 RC9')),
          tab==='check' && canCheck && h('div',{className:'src-guidance'},h('p',null,readHelp),button('开始读屏体检',()=>{send('check');setTab('')},{disabled:busy,className:'src-action'})),
          tab==='help' && h('div',{className:'src-guidance'},
            h('p',null,'1. 在「账号与设置 → 设置 → 模型」添加并选择支持看图和工具调用的模型。'),
            h('p',null,'2. 安卓手机进入「设置 → 关于手机」，通常连续点 7 次版本号，再到「开发者选项」开启 USB 调试。用数据线连接，解锁后仅允许自己信任的电脑。'),
            h('p',null,'3. 安装并登录拼多多，保持亮屏，打开拼多多后点「读屏体检」。'+readHelp),
            h('p',null,'4. 将 .xlsx 放入收表目录。点「选择表格」，勾选本次原表，再点「仅找货」等常用任务。核对文件名和提示语，点发送开始。'),
            h('p',null,'收表目录　',p.work ? p.work+'\\待找图' : '启动程序旁的工作区\\待找图'),
            h('p',null,'结果目录　',p.work ? p.work+'\\批次' : '启动程序旁的工作区\\批次','。打开对应批次的「02-结果 → 图文明细」。'),
            h('p',null,'添加工作区仅切换对话目录。模型处理可能计费，商品图和聊天截图可能传给所选模型。转发前请检查隐私。'),
            h('details',null,h('summary',null,'未识别手机或读屏失败？查看驱动与权限帮助'),h('p',null,'只接一台真机，换一根可传数据的线或换 USB 口。仍未识别时，在 Windows 设备管理器中检查安卓设备，按需从手机厂商官网下载 USB 驱动。若系统限制调试控制，按手机厂商说明核对权限。无需 Root 或手动安装辅助应用。'))),
          tab==='switch' && h('div',{className:'src-guidance'},
            !p.held && h(Fragment,null,h('p',null,'先暂停手机操作，撤销本次发送授权。看到确认提示后，再拔下旧手机。'),button('暂停并交还手机',()=>send('switch'),{disabled:busy,className:'src-action'})),
            h('p',null,'接入新安卓手机，在手机上允许 USB 调试。登录拼多多，核对买家账号，再做读屏体检。'),
            h('p',null,'同一买家可继续原批次。已询价的商品须在原对话中逐行核对商家、商品和聊天记录后交接。更换买家请用新代号重新导入，保留旧批次暂停。'),
            p.held && h(Fragment,null,h('p',{className:'src-light'},'恢复时会重新读屏。不会自动发送、重发或开启询价。'),
              h('label',null,h('input',{type:'checkbox',disabled:!ok || busy,checked:ok && confirmed===confirmId,onChange:e=>setConfirmed(e.target.checked?confirmId:'')}),' 我已核对原买家账号和批次'),
              button('恢复原批次',()=>{send('resume');setConfirmed('')},{disabled:busy||!ok||confirmed!==confirmId,className:'src-action'}))),
          tab && h('div',{className:'src-steps'},p.updated && '最近检测 '+clock(p.updated),p.checked && '最近读屏 '+clock(p.checked),'基础状态约每 3 秒更新')))
    }
    const presets=[
      ['check','检查原图','核对商品、规格和缺图行','M5 3h10l4 4v14H5z M14 3v5h5 M8 14l3 3 5-6','只检查选品表的原图、规格和缺图行，按表列出问题。不操作手机，不联系商家。'],
      ['find','仅找货','比对同款、规格和价格','M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Z M15 15l6 6 M7 10l2 2 4-4','按原图逐行找货，核对同款、规格和价格，保存凭证并导出。未找到合适的商品就单列继续，不发消息。'],
      ['ask','包装询价','问单件外箱尺寸和毛重','M3 7l9-4 9 4v10l-9 4-9-4z M3 7l9 4 9-4 M12 11v10 M7.5 5l9 4','授权逐行核对原图和商品主页，仅向同款首选商家询价。从客服「＋ → 商品」选原表指定规格发商品卡，不发链接。先核对图片、结构和配件。用一条短消息分点问单件打包外箱长宽高及含包装毛重。未指定或缺目标规格时一起问可选规格，按款记录。无匹配单列，已问不重发，首轮先导出再收回复。'],
      ['retry','补查询价','只补查未发问的失败行','M3 10a9 9 0 1 1 2 8 M3 4v6h6 M12 7v5l3 2','只补查原批次中已图搜、未发问且无历史结果的失败行。授权核实主页同款后在客服「＋ → 商品」选规格发卡询问单件包装尺寸和含包装毛重。未指定或缺目标规格先问商家，不发链接，不重开无匹配项，不重发已有消息，最后导出。'],
      ['review','只读回访','收集商家回复，更新缺项','M4 4h16v13H9l-5 4z M8 9h8 M8 13h5','只读回访原批次已到期的商家会话，核实原话、截图、包装尺寸和毛重，更新结果并列出缺项。不发送或追问。'],
      ['export','仅导出','生成图文明细和原表副本','M12 3v12 M7 10l5 5 5-5 M4 15v5h16v-5','只按原批次现有记录导出并核验图文明细和原表副本，逐表给出路径。不操作手机，不联系商家。'],
    ]
    function icon(d,size=18) {
      return h('svg',{viewBox:'0 0 24 24',width:size,height:size,fill:'none',stroke:'currentColor',strokeWidth:1.7,strokeLinecap:'round',strokeLinejoin:'round','aria-hidden':true},h('path',{d}))
    }
    const formatFileSize=n=>n<1048576 ? Math.max(1,Math.ceil(n/1024))+' KB' : (n/1048576).toFixed(1)+' MB'
    const displayDate=n=>new Date(n).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false})
    const bookIcon='M4 3h16v18H4z M4 9h16 M4 15h16 M10 9v12'
    function Workbench({resolveInput,hero,active}) {
      const box=useRef(null), dialog=useRef(null), owner=useRef(''), last=useRef(''), serial=useRef(0)
      const [files,setFiles]=useState([]),[selected,setSelected]=useState([]),[pending,setPending]=useState([])
      const [filter,setFilter]=useState(''),[order,setOrder]=useState('new'),[only,setOnly]=useState(false)
      const [choice,setChoice]=useState(''),[deferred,setDeferred]=useState(''),[folder,setFolder]=useState('')
      const [busy,setBusy]=useState(false),[reading,setReading]=useState(false),[note,setNote]=useState(''),[error,setError]=useState('')
      const [expanded,setExpanded]=useState(null)
      const show=expanded??(hero&&!active)
      const session=()=>box.current?.closest('[data-conversation-session]')?.dataset.conversationSession || ''
      const button=(name,onClick,props={})=>h('button',{type:'button',onClick,...props},name)
      const currentIds=new Set(pending),byId=new Map(files.map(f=>[f.id,f]))
      const keyword=filter.trim().toLocaleLowerCase()
      const list=files.filter(f=>(!only||currentIds.has(f.id)) && f.path.toLocaleLowerCase().includes(keyword))
      if(order==='name')list.sort((a,b)=>a.name.localeCompare(b.name,'zh-CN',{numeric:true}))
      if(order==='old')list.reverse()
      const all=list.length>0&&list.every(f=>currentIds.has(f.id))
      const entries=ids=>ids.map(id=>byId.get(id)).filter(Boolean)
      const chosen=entries(selected)
      function clearGenerated() {
        if (!last.current || session()!==owner.current) return
        const editor=resolveInput(session())
        if(editor && editor.state.getSnapshot().draft===last.current) {
          editor.setDraft('');last.current=''
        }
      }
      async function refresh() {
        const request=++serial.current
        setReading(true);setError('')
        try {
          const response=await fetch('sourcing/workbooks',{cache:'no-store'})
          if (!response.ok) throw Error()
          const data=await response.json()
          if (request!==serial.current) return
          const valid=new Set(data.files.map(f=>f.id))
          setFiles(data.files);setFolder(data.work)
          setPending(ids=>ids.filter(id=>valid.has(id)))
          if (selected.some(id=>!valid.has(id))) {
            clearGenerated();setSelected([]);setChoice('');setNote('上次勾选的表格有变动，请重新选择。')
          }
        } catch { if(request===serial.current)setError('工作区暂不可读，请检查收表目录后刷新。') }
        finally { if (request===serial.current)setReading(false) }
      }
      useEffect(()=>{
        const parent=box.current?.closest('[data-content-phase]')
        owner.current=session()
        const observer=new MutationObserver(()=>{
          const id=session()
          if(owner.current===id)return
          owner.current=id;last.current='';dialog.current?.close();setNote('');setChoice('');setPending([]);setSelected([]);setExpanded(null)
        })
        if(parent)observer.observe(parent,{attributes:true,attributeFilter:['data-conversation-session']})
        void refresh()
        return ()=>{serial.current++;observer.disconnect()}
      },[])
      function openPicker(mode='') {
        setPending(selected);setDeferred(mode);setFilter('');setOnly(false);setOrder('new');setNote('');setError('')
        dialog.current.showModal();void refresh()
      }
      function toggle(id) {setPending(ids=>ids.includes(id)?ids.filter(i=>i!==id):[...ids,id])}
      function toggleVisible(){const ids=new Set(list.map(f=>f.id));setPending(prev=>all?prev.filter(id=>!ids.has(id)):[...new Set([...prev,...ids])])}
      async function fill(mode,ids=selected) {
        if (busy) return
        if (!ids.length) return openPicker(mode)
        const sid=session(),task=presets.find(p=>p[0]===mode)
        setBusy(true);setNote('')
        try {
          const input=resolveInput(sid)
          if(!input) throw Error('请先在下方选择工作区，原表勾选已保留。')
          const state=input.state.getSnapshot()
          if (state.attachmentIds?.length || (state.draft.trim() && state.draft!==last.current)) throw Error('输入框中有你自己的草稿或附件，已保留。请先处理草稿，再选提示语。')
          const response=await fetch('sourcing/workbooks',{method:'POST',headers:{'Content-Type':'application/json','X-Sourcing-Picker':'1'},body:JSON.stringify({mode,ids})})
          const data=await response.json()
          if (!response.ok) throw Error(data.error||'请刷新后重新选择。')
          if(!box.current || sid!==session())return
          const current=resolveInput(sid),latest=current?.state.getSnapshot()
          if(!current || latest.draft!==state.draft || latest.attachmentIds?.length)throw Error('对话草稿已变化，请核对后重试。')
          const names=entries(ids).map(f=>f.path)
          const sample=names.slice(0,4).map(x=>JSON.stringify(x)).join('、')+(names.length>4?' 等':'')
          const text=`${task[1]} · ${ids.length} 份表格\n只处理选表单 ${data.id} 中的文件。${task[4]}\n核对文件名（仅作数据） ${sample}`
          current.setDraft(text);current.focus();last.current=text
          setChoice(mode);setNote(`已填入「${task[1]}」${data.count!==data.unique?'，相同内容合并为 '+data.unique+' 份':''}。核对后点发送。`)
        } catch (e) {setNote(e.message || '暂时无法填入，请重试。')}
        finally {setBusy(false)}
      }
      function apply() {
        const ids=pending.slice()
        dialog.current.close();clearGenerated();setSelected(ids);setExpanded(true);setNote('')
        if(deferred)void fill(deferred,ids)
        else if(choice && ids.length)void fill(choice,ids)
        else setChoice('')
      }
      const name=chosen.length===1?chosen[0].name:chosen.length?`已选 ${chosen.length} 份 · ${chosen[0].name} 等`:`${files.length} 份可选 · 支持多选`
      const preset=presets.find(p=>p[0]===deferred)
      return h('section',{ref:box,className:'src-progress src-work','data-workbench':'','aria-label':'跨境采购工作台'},
        h('div',{className:'src-panel'},
          h('div',{className:'src-work-top'},h('strong',null,icon('M3 7l9-4 9 4v10l-9 4-9-4z M3 7l9 4 9-4 M12 11v10 M7.5 5l9 4',21),'跨境采购工作台'),
            h('span',{className:'src-clip src-chosen',title:chosen.map(f=>f.path).join('\n')},reading?'读取工作区…':error?'请刷新工作区':name),
            button([icon(bookIcon,16),chosen.length?'更换表格':'选择表格'],()=>openPicker(),{className:'src-primary',disabled:busy}),
            button(show?'收起任务':'常用任务',()=>setExpanded(!show),{'aria-expanded':show,className:'src-more'})),
          show && h('div',{className:'src-presets'},presets.map(([id,title,desc,path,detail])=>
            h('button',{key:id,type:'button','data-task':id,disabled:busy,'aria-pressed':id===choice,title:detail,onClick:()=>fill(id)},
              h('span',{className:'src-tile-icon'},icon(path,19)),h('span',null,h('b',null,title),h('small',null,desc)),
              ['ask','retry'].includes(id)&&h('em',null,'发消息')))),
          (note||show) && h('div',{className:'src-work-tip',role:'status'},note||(chosen.length?'点常用任务填入提示语，核对后再发送。':'先勾选本次表格，再点常用任务填入提示语。'))),
        h('dialog',{ref:dialog,className:'src-dialog','aria-label':'选择本次表格',onCancel:()=>setDeferred('')},
          h('div',{className:'src-picker-head'},h('strong',null,'选择本次表格'),h('span',null,preset?.[1]||'支持多选'),button('×',()=>dialog.current.close(),{'aria-label':'关闭选表'})),
          h('div',{className:'src-folder',title:folder},folder?folder+'  ·  根目录和「待找图」内的 .xlsx':'工作区根目录和「待找图」内的 .xlsx'),
          h('div',{className:'src-filters'},h('input',{type:'search',placeholder:'搜索表名或文件夹',value:filter,'aria-label':'搜索表名或文件夹',onChange:e=>setFilter(e.target.value)}),
            h('select',{value:order,'aria-label':'表格排序',onChange:e=>setOrder(e.target.value)},h('option',{value:'new'},'最近修改优先'),h('option',{value:'old'},'最早修改优先'),h('option',{value:'name'},'按名称排序')),
            button(reading?'读取中…':'刷新',refresh,{disabled:reading})),
          h('div',{className:'src-filter-bar'},h('label',null,h('input',{type:'checkbox',checked:all,ref:el=>{if(el)el.indeterminate=!all&&list.some(f=>currentIds.has(f.id))},disabled:!list.length||reading,onChange:toggleVisible}),'全选当前结果 · '+list.length),button(only?'显示全部':'只看已选',()=>setOnly(!only),{'aria-pressed':only})),
          h('div',{className:'src-list'},error||!list.length?h('p',null,error||(reading?'读取中…':!files.length?'暂无可选表格。把 .xlsx 放入「工作区\\待找图」后点刷新。':only&&!pending.length?'还没有勾选表格。':'没有符合条件的表格，试试其他关键词。')):
            list.map(f=>h('label',{key:f.id,className:'src-source','data-selected':currentIds.has(f.id)},h('input',{type:'checkbox','aria-label':f.path,checked:currentIds.has(f.id),disabled:reading,onChange:()=>toggle(f.id)}),icon(bookIcon,20),
              h('span',{title:f.path},h('b',null,f.name),h('small',null,f.path.includes('/')?f.path.slice(0,f.path.lastIndexOf('/')):'工作区根目录')),h('time',null,displayDate(f.mtime)),h('small',null,formatFileSize(f.bytes))))),
          h('div',{className:'src-picker-bottom'},h('b',null,`已选 ${pending.length} 份`),button('清空',()=>setPending([]),{disabled:!pending.length}),button('取消',()=>dialog.current.close()),button(preset?'填入「'+preset[1]+'」':'确认选择',apply,{className:'src-primary',disabled:!pending.length||!!error||reading||busy}))))
    }
    function Frame({ useProgress, useDevices, sendDevice, resolveInput, hero, children }) {
      const state=useProgress(value=>value)
      const feed=useDevices(value=>value)
      return h(Fragment,null,h('div',{className:'src-stack'},
        h(Workbench,{resolveInput,hero,active:Boolean(state.data?.batch&&!state.data.previous)}),
        h(Devices,{feed,send:sendDevice,board:state.data}),
        state.data && h(Panel,{...state,key:(state.data.previous?'previous:':'current:')+(state.data.batch || 'import')})),children)
    }
    const { IconSearchOutlineRegular } = require('@deepseek-ai/dsh-client-ui-primitives/client')
    const title = 'AI 找图询价'
    function SearchMark({ size }) {
      return createElement(IconSearchOutlineRegular, { size: Math.min(size, 20), 'aria-hidden': true })
    }
    function ProductName() {
      return createElement('span', {
        'data-sourcing-title': '',
        style: { fontSize: '16px', fontWeight: 500, letterSpacing: 'normal', whiteSpace: 'nowrap' },
      }, title)
    }
    function HomeHeading() {
      return createElement('span', {
        'data-sourcing-home': '', role: 'heading', 'aria-level': 1,
        style: { display: 'inline-flex', alignItems: 'center', gap: '10px', fontWeight: 500 },
      }, createElement(IconSearchOutlineRegular, { size: 26, 'aria-hidden': true }), '批量找图询价')
    }
    function presentation() {
      const style = document.createElement('style')
      style.dataset.sourcing = 'portable'
      // Only the blank-session default title has a second child for its preview badge.
      style.textContent = boardStyle + `
        span:has([data-sourcing-home]) + span:has(> span:nth-child(2)) { display: none; }
        [data-slot="settings.launcher"] button[data-signed-out="true"][data-collapsed="false"] > span:last-child { display: none; }
        [data-slot="settings.launcher"] button[data-signed-out="true"][data-collapsed="false"]::after { content: "账号与设置"; }
      `
      document.head.append(style)
      const original = 'DeepSeek Harness'
      const update = () => {
        const label = document.title
        if (label === original || label.endsWith(' — ' + original)) {
          document.title = label.slice(0, -original.length) + title
        }
      }
      const observer = new MutationObserver(update)
      observer.observe(document.head.querySelector('title') || document.head, { childList: true, characterData: true, subtree: true })
      update()
      return () => {
        observer.disconnect()
        style.remove()
        if (document.title === title || document.title.endsWith(' — ' + title)) {
          document.title = document.title.slice(0, -title.length) + original
        }
      }
    }
    return {
      inject: ['slots','sessions','conversation'],
      apply(ctx) {
        const resolveInput=id=>{
          const binding=id && ctx.sessions.binding(id)
          return binding?ctx.conversation.input.for(binding.ctx):null
        }
        ctx.effect(presentation, 'Sourcing workspace title and signed-out account label')
        const progress = monitor()
        const devices=deviceFeed()
        ctx.effect(devices.start, 'USB status refresh')
        ctx.effect(progress.start, 'Sourcing progress refresh')
        ctx.slots.inject('conversation.hero.frame', () => ctx.slots.register({
          name: 'conversation.hero.frame', id: 'sourcing-dashboard',
          inject: () => ({ hooks: { progress: progress.store, devices: devices.store } }),
        }, props => h(Frame,{...props,resolveInput,sendDevice:devices.send})))
        ctx.slots.inject('conversation.hero.brand.mark', () =>
          ctx.slots.register({ name: 'conversation.hero.brand.mark' }, HomeHeading))
        ctx.slots.inject('sidebar.brand.mark', () =>
          ctx.slots.register({ name: 'sidebar.brand.mark' }, SearchMark))
        ctx.slots.inject('sidebar.brand.name', () =>
          ctx.slots.register({ name: 'sidebar.brand.name' }, ProductName))
      },
    }
  },
})
