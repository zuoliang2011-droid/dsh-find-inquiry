import { open, readFile, writeFile, rename, unlink, readdir, lstat, realpath, mkdir } from 'node:fs/promises'
import { isAbsolute, dirname, join, relative, sep } from 'node:path'
import { randomUUID, createHash } from 'node:crypto'
import { registerHooks } from 'node:module'
import { pathToFileURL } from 'node:url'
import { existsSync } from 'node:fs'
import { execFile } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

// The packaged host can load JS from its snapshot but native Sharp needs a real file.
// Resolve only the locked Windows x64 addon, using the host directory, never the workspace.
const addon=join(dirname(process.execPath),'sharp-win32-x64-0.35.5.node')
if (process.platform==='win32' && process.arch==='x64' && existsSync(addon)) {
  registerHooks({resolve(specifier,context,nextResolve) {
    if (specifier==='@img/sharp-win32-x64/sharp.node') {
      return {url:pathToFileURL(addon).href,format:'addon',shortCircuit:true}
    }
    return nextResolve(specifier,context)
  }})
}

export const inject = ['webServer']

const hash = data => createHash('sha256').update(data).digest('hex')
const modes = new Set(['check','find','ask','retry','review','export'])
const fileId = (name,stat) => hash([name,stat.size,stat.mtimeNs,stat.ctimeNs,stat.ino].join('\0')).slice(0,24)

// Directory listings use metadata only. Old batches and output copies never enter the picker.
async function listSources(work) {
  const base = await realpath(work)
  const files = []
  async function scan(folder) {
    for (const entry of await readdir(folder,{withFileTypes:true})) {
      if (entry.isSymbolicLink() || entry.name.startsWith('.') || entry.name.startsWith('~$')) continue
      const path=join(folder,entry.name)
      if (entry.isDirectory() && (folder!==base || entry.name==='待找图')) {
        if (await realpath(path)===path) await scan(path)
        continue
      }
      if (!entry.isFile() || !/\.xlsx$/i.test(entry.name)) continue
      try {
        const stat=await lstat(path,{bigint:true})
        if (!stat.isFile() || stat.isSymbolicLink()) continue
        const name=relative(base,path).split(sep).join('/')
        files.push({id:fileId(name,stat),name:entry.name,path:name,bytes:Number(stat.size),mtime:Number(stat.mtimeMs)})
      } catch(err) { if (err.code!=='ENOENT') throw err }
    }
  }
  await scan(base)
  return files.sort((a,b)=>b.mtime-a.mtime || a.path.localeCompare(b.path,'zh-CN',{numeric:true}))
}

async function captureSelection(work,root,items,mode) {
  const base=await realpath(work)
  const chosen=[]
  for (const item of items) {
    const path=join(base,item.path)
    if ((await realpath(path))!==path) throw Error('changed')
    const handle=await open(path,'r')
    try {
      const before=await handle.stat({bigint:true})
      if (!before.isFile() || fileId(item.path,before)!==item.id) throw Error('changed')
      const digest=createHash('sha256')
      for await (const chunk of handle.createReadStream({autoClose:false})) digest.update(chunk)
      if (fileId(item.path,await handle.stat({bigint:true}))!==item.id) throw Error('changed')
      chosen.push({path:item.path,sha256:digest.digest('hex')})
    } finally { await handle.close() }
  }
  const body=JSON.stringify({mode,files:chosen})
  if (Buffer.byteLength(body)>4*1024*1024) throw Error('too many files')
  const id=hash(body).slice(0,20)
  const folder=join(root,'选表记录')
  await mkdir(folder,{recursive:true})
  if ((await lstat(folder)).isSymbolicLink()) throw Error('invalid profile')
  const target=join(folder,id+'.json')
  try { await writeFile(target,body,{flag:'wx'}) }
  catch (err) { if (err.code!=='EEXIST' || await readFile(target,'utf8')!==body) throw err }
  return {id,count:chosen.length,unique:new Set(chosen.map(x=>x.sha256)).size}
}

// On Windows the packaged CLI boots from C:/snapshot, but the profile editor can
// resolve a second dsh-app-boot under the working drive. Only the first instance
// owns the bootstrap Include WeakMap. Keep the editor's lock, validation, atomic
// write, credential service and rollback; use the original reconciler on that miss.
function bindProfileReload(ctx) {
  if (process.platform !== 'win32') return
  const editor = ctx.configEditor
  const host = ctx[Symbol.for('cordis.root')]
  const anchor = ctx.profileContext.installAnchor
  if (!host || typeof editor.reconcile !== 'function' || !isAbsolute(anchor)) return
  const url = pathToFileURL(join(dirname(anchor), '..', 'dsh-app-boot', 'lib', 'index.js')).href
  const cache = ctx.loader.internal?.loadCache
  // Only reuse the module the packaged host has already loaded. Never resolve
  // plugins from the working directory or load a path supplied by the editor.
  if (!cache?.get(url) || !/^file:\/\/\/[a-z]:\/snapshot\/node\/node_modules\/@deepseek-ai\/dsh-app-boot\/lib\/index\.js$/i.test(url)) return
  const native = editor.reconcile
  const previous = Object.getOwnPropertyDescriptor(editor,'reconcile')
  ctx.effect(() => {
    const reconcile = async (patches, requiredIds = []) => {
      try { return await native.call(editor, patches, requiredIds) }
      catch (error) {
        if (error?.message !== 'dsh: profile reload requires the root Include entry' ||
            host.loader.resolve('include')?.options?.name !== 'cordis:include') throw error
        const boot = await import(url)
        if (typeof boot.reconcileProfilePatches !== 'function') throw error
        await boot.reconcileProfilePatches(host, patches, 'dsh', requiredIds)
      }
    }
    editor.reconcile = reconcile
    return () => {
      if (Object.getOwnPropertyDescriptor(editor,'reconcile')?.value !== reconcile) return
      if (previous) Object.defineProperty(editor,'reconcile',previous)
      else delete editor.reconcile
    }
  }, 'Portable profile reload')
}

/** Only the authenticated local owner can read this launcher's bounded projection. */
export function apply(ctx) {
  ctx.inject(['configEditor','profileContext','loader'], bindProfileReload)
  const file = process.env.SOURCING_PROGRESS_PATH
  if (!file || !isAbsolute(file)) throw new Error('找图看板缺少本机进度文件路径')
  ctx.effect(() => ctx.webServer.register({
    kind: 'exact', auth: 'required', path: '/sourcing/progress',
    async handler(req, res, peer) {
      res.setHeader('Cache-Control', 'no-store')
      res.setHeader('Content-Type', 'application/json; charset=utf-8')
      res.setHeader('X-Content-Type-Options', 'nosniff')
      function send(code, data) {
        res.statusCode = code
        res.end(JSON.stringify(data))
      }
      if (peer?.principal.kind !== 'owner') return send(403, { error: 'owner' })
      if (req.method !== 'GET') return send(405, { error: 'read-only' })
      try {
        const handle = await open(file, 'r')
        let snapshot
        try {
          const stat = await handle.stat()
          if (!stat.isFile() || stat.size > 128 * 1024) throw new Error('invalid progress file')
          snapshot = JSON.parse(await handle.readFile('utf8'))
        } finally {
          await handle.close()
        }
        if (snapshot.schema !== 1 || !Array.isArray(snapshot.events) || !snapshot.updated) {
          throw new Error('invalid progress data')
        }
        const { run, ...data } = snapshot
        return send(200, { ...data, previous: !run || run !== process.env.SOURCING_RUN_ID })
      } catch (error) {
        if (error.code === 'ENOENT') return send(200, { idle: true })
        return send(503, { error: 'unavailable' })
      }
    },
  }), 'Local sourcing progress')

  const root = dirname(file)
  const run = process.env.SOURCING_RUN_ID
  const work=process.env.SOURCING_WORK
  ctx.effect(() => ctx.webServer.register({
    kind:'exact',auth:'required',path:'/sourcing/workbooks',
    async handler(req,res,peer) {
      const send=(code,data)=>{
        res.writeHead(code,{'Cache-Control':'no-store','Content-Type':'application/json; charset=utf-8','X-Content-Type-Options':'nosniff'})
        res.end(JSON.stringify(data))
      }
      if (peer?.principal.kind!=='owner' || !run || !work || !isAbsolute(work)) return send(403,{})
      if (req.method==='GET') {
        try { return send(200,{files:await listSources(work),work}) }
        catch { return send(503,{error:'无法读取工作区，请检查文件夹权限并刷新。'}) }
      }
      if (req.method!=='POST') return send(405,{})
      if (req.headers.origin!=='http://'+req.headers.host || req.headers['x-sourcing-picker']!=='1') return send(403,{})
      try {
        const chunks=[]
        let length=0
        for await (const chunk of req) {
          length+=chunk.length
          if (length>1024*1024) return send(413,{error:'所选文件太多，请分批勾选。'})
          chunks.push(chunk)
        }
        const {ids,mode}=JSON.parse(Buffer.concat(chunks).toString('utf8'))
        if (!modes.has(mode) || !Array.isArray(ids) || ids.length===0 || new Set(ids).size!==ids.length || ids.some(id=>typeof id!=='string' || !/^[a-f0-9]{24}$/.test(id))) return send(400,{error:'请勾选表格并选择提示语。'})
        const available=new Map((await listSources(work)).map(item=>[item.id,item]))
        if (ids.some(id=>!available.has(id))) return send(409,{error:'勾选的文件已被修改、移动或移除。请刷新后重新勾选。'})
        return send(200,await captureSelection(work,root,ids.map(id=>available.get(id)),mode))
      } catch { return send(409,{error:'暂时无法核实所选文件，请确认已保存，再刷新重试。'}) }
    },
  }), 'Workspace workbook selection')
  let reviewing=false
  ctx.effect(()=>ctx.webServer.register({
    kind:'exact',auth:'required',path:'/sourcing/matches',
    async handler(req,res,peer) {
      const send=(code,data)=>{
        res.writeHead(code,{'Cache-Control':'no-store','Content-Type':'application/json; charset=utf-8','X-Content-Type-Options':'nosniff'})
        res.end(JSON.stringify(data))
      }
      if (peer?.principal.kind!=='owner'||!run||!work||req.method!=='POST'||req.headers.origin!=='http://'+req.headers.host||req.headers['x-sourcing-review']!=='1') return send(403,{})
      if (reviewing) return send(409,{})
      reviewing=true
      try {
        let raw=''
        req.setEncoding('utf8')
        for await(const chunk of req){raw+=chunk;if(raw.length>1024)return send(413,{})}
        const {batch,page,token,verdict}=JSON.parse(raw)
        if (typeof batch!=='string'||!/^[a-f0-9]{20}$/.test(batch)||!Number.isInteger(page)||page<0||page>100000||typeof token!=='string'||!/^([a-f0-9]{64})?$/.test(token)||typeof verdict!=='string'||!/^[\u4e00-\u9fff]{0,6}$/.test(verdict))return send(400,{})
        if (JSON.parse(await readFile(file,'utf8')).batch!==batch) return send(409,{})
        const script=fileURLToPath(new URL('../engine/matching.py',import.meta.url))
        const {stdout}=await promisify(execFile)(process.env.SOURCING_PYTHON,['-B','-X','utf8',script,'--review',batch,String(page),token,verdict],{cwd:work,windowsHide:true,timeout:15000,maxBuffer:3*1024*1024})
        return send(200,JSON.parse(stdout))
      } catch {return send(409,{})}
      finally {reviewing=false}
    },
  }),'Owner-only sourcing feedback')
  let pending = false
  ctx.effect(() => ctx.webServer.register({
    kind: 'exact', auth: 'required', path: '/sourcing/usb',
    async handler(req, res, peer) {
      const send = (code, data) => {
        res.writeHead(code, { 'Cache-Control': 'no-store', 'Content-Type': 'application/json; charset=utf-8', 'X-Content-Type-Options': 'nosniff' })
        res.end(JSON.stringify(data))
      }
      if (peer?.principal.kind !== 'owner' || !run) return send(403, {})
      if (req.method === 'GET') {
        const paths = {work: process.env.SOURCING_WORK || ''}
        try {
          const {run: session, ...data} = JSON.parse(await readFile(join(root,'usb-status.json'),'utf8'))
          if (session !== run) return send(200, {...paths,state:'starting'})
          if (!data.updated || Math.abs(Date.now()-data.updated)>12000) return send(200,{...paths,state:'stale'})
          return send(200,{...data,...paths})
        } catch (err) { return send(200,{...paths,state:err.code==='ENOENT'?'starting':'stale'}) }
      }
      if (req.method !== 'POST') return send(405,{})
      const action = req.headers['x-usb-action']
      const device = req.headers['x-usb-device'] || ''
      const batch = req.headers['x-usb-batch'] || ''
      if (req.headers.origin !== 'http://'+req.headers.host || !['refresh','check','switch','select','resume'].includes(action)) return send(403,{})
      if (![device,batch].every(v => typeof v==='string' && (!v || /^[a-f0-9]{20}$/.test(v)))) return send(400,{})
      if (pending) return send(409,{})
      pending=true
      const id=randomUUID()
      const tmp=join(root,`usb-${id}.tmp`)
      try {
        const target=join(root,'usb-request.json')
        const prior=await readFile(target,'utf8').catch(err=>{if(err.code!=='ENOENT') throw err})
        if (prior && Date.now()-JSON.parse(prior).time<20000 && JSON.parse(prior).run===run) return send(409,{})
        await writeFile(tmp,JSON.stringify({run,id,action,device,batch,time:Date.now()}),{flag:'wx'})
        await rename(tmp,target)
        return send(202,{id})
      } catch { return send(503,{}) }
      finally { pending=false; await unlink(tmp).catch(()=>{}) }
    },
  }), 'USB status and local operator requests')
}
