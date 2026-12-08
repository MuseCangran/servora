export function mergeEvents(current, incoming) {
  const map = new Map(current.map(e=>[`${e.run_id}:${e.seq}`,e]))
  for (const event of incoming) map.set(`${event.run_id}:${event.seq}`,event)
  return [...map.values()].sort((a,b)=>a.seq-b.seq)
}
const labels = {
  waiting_user:'等待补充信息', running:'正在处理', waiting_tool:'正在调用服务',
  waiting_confirmation:'等待你确认方案', completed:'目标已核验完成', unknown:'结果未知 · 尚未核实，请查询操作回执',
  error:'服务异常 · 可查看失败详情', rejected:'业务拒绝 · 未执行操作', budget_exhausted:'预算已耗尽',
  cancelled:'已停止后续处理', handed_off:'已登记人工接管 · 尚未解决', pending:'待处理',
  awaiting_confirmation:'待确认', needs_clarification:'待补充信息', needs_revalidation:'需重新生成方案',
  executing:'执行中', verifying:'核验中', withdrawn:'已撤回', succeeded:'操作已核验', dispatching:'已派发 · 等待结果'
}
export const statusLabel = s => labels[s] || s || '尚未开始'
export const canApprove = (state, now=Date.now()/1000) => state?.status === 'waiting_confirmation' && state.proposal?.status === 'displayed' && state.proposal.expires_at > now
export function parseSSE(buffer) {
  const blocks=buffer.replace(/\r\n/g,'\n').split('\n\n'), rest=blocks.pop(), events=[]
  for (const block of blocks) {
    const data=block.split('\n').filter(x=>x.startsWith('data:')).map(x=>x.slice(5).trimStart()).join('\n')
    if (data) events.push(JSON.parse(data))
  }
  return {events,rest}
}
export const actionLabel = action => ({cancel_order:'取消订单',exchange_delivered_order_items:'换货申请',return_delivered_order_items:'退货申请',modify_pending_order_address:'修改配送地址',modify_pending_order_items:'修改订单商品',modify_pending_order_payment:'修改付款方式',modify_user_address:'修改默认地址'})[action] || action
export function latestSnapshot(current, incoming) {
  return current?.run_id===incoming.run_id && current.state_version>incoming.state_version ? current : incoming
}
export function proposalRows(proposal) {
  const rows=[]
  function walk(before,after,path='') {
    if(JSON.stringify(before)===JSON.stringify(after))return
    if(before && after && typeof before==='object' && typeof after==='object' && !Array.isArray(before) && !Array.isArray(after)) {
      for(const key of new Set([...Object.keys(before),...Object.keys(after)]))walk(before[key],after[key],path?`${path}.${key}`:key)
    } else rows.push({field:path||'status',before,after})
  }
  walk(proposal.before,proposal.after)
  return rows
}
export const fieldLabel = field => ({status:'业务状态',amount:'订单金额',items:'商品',return_items:'退货商品',exchange_items:'原商品',exchange_new_items:'换货商品',payment_method_id:'付款方式',address:'配送地址',version:'对象版本'})[field] || field.replace('address.','地址 · ')
export function displayValue(value) {
  const translated={pending:'待履约',delivered:'已送达',cancelled:'已取消','exchange requested':'已提交换货申请','return requested':'已提交退货申请'}
  return value===undefined?'无':typeof value==='object'?JSON.stringify(value):translated[value]||String(value)
}

export const retainAttempt = error => !error.terminal && (!error.status || error.status >= 500)
