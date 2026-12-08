import {parseSSE} from '../lib/runState.js'
export function client(token, base='/api/python') {
  async function api(path, options={}) {
    const response=await fetch(base+path,{...options,headers:{Authorization:`Bearer ${token}`,'Content-Type':'application/json',...options.headers}})
    const data=await response.json().catch(()=>({detail:'服务响应无法读取'}))
    if (!response.ok) { const error=new Error(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail)); error.status=response.status; error.terminal=data.terminal===true; error.deliveryStatus=data.delivery_status; throw error }
    return {data,status:response.status}
  }
  return {api, get:async path=>(await api(path)).data,
    post:async (path,body,async=false)=>api(path,{method:'POST',body:JSON.stringify(body),headers:async?{Prefer:'respond-async'}:{}}),
    async stream(run,cursor,onEvents,onConnection,signal) {
      while (!signal.aborted) {
        try {
          const response=await fetch(`${base}/runs/${encodeURIComponent(run)}/events`,{headers:{Authorization:`Bearer ${token}`,Accept:'text/event-stream','Last-Event-ID':String(cursor)},signal})
          if (!response.ok) throw new Error(`事件连接拒绝 (${response.status})`)
          onConnection('已连接 · 状态实时更新')
          const reader=response.body.getReader(), decoder=new TextDecoder(); let buffer=''
          while (!signal.aborted) {
            const {done,value}=await reader.read(); if (done) break
            buffer+=decoder.decode(value,{stream:true})
            const parsed=parseSSE(buffer); buffer=parsed.rest
            if (parsed.events.length) {
              await onEvents(parsed.events)
              cursor=Math.max(cursor,...parsed.events.map(x=>x.seq))
            }
          }
        } catch(error) {if(signal.aborted) return; onConnection(`连接中断，正在重连 · ${error.message}`)}
        if (!signal.aborted) await new Promise(resolve=>{const timer=setTimeout(resolve,1000);signal.addEventListener('abort',()=>{clearTimeout(timer);resolve()},{once:true})})
      }
    }
  }
}
