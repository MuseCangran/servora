<template><div class="service-grid">
  <section class="work-card chat-card"><div class="section-top"><h1>客户服务</h1><button @click="fresh" :disabled="busy">新建会话</button></div>
    <p class="connection-line" role="status">{{ connection }}</p>
    <p v-if="state" class="run-status" :data-state="state.status">{{ statusLabel(state.status) }}<small>案件 {{ state.case_id }} · 状态版本 {{ state.state_version }}</small></p>
    <div v-if="error" class="error-box" role="alert">{{ error }} <button v-if="attempt" @click="retry">重试原请求</button></div>
    <div class="service-messages" ref="messageList" role="log" aria-label="对话消息">
      <div v-if="!chat.length" class="welcome"><h2>今天，需要解决什么？</h2><p>咨询商品、核验身份，再办理订单或售后。</p></div>
      <article v-for="item in chat" :key="`${item.run_id}:${item.seq}`" :class="['service-message',item.kind==='input'?'user':'assistant']"><strong>{{ item.kind==='input'?'你':'务行 · 已验证发布' }}</strong><p>{{ item.payload.text }}</p></article>
    </div>
    <form class="composer" @submit.prevent="send"><textarea v-model="draft" aria-label="客户问题" placeholder="输入问题、订单编号或需要补充的信息" @keydown.ctrl.enter.prevent="send"></textarea><div class="composer-bottom"><small>{{ busy?'后台处理中，刷新不会取消任务':'正式回复经过发布校验后展示' }}</small><button class="primary" :disabled="busy || !draft.trim()">发送</button></div></form>
    <div class="button-row"><button v-if="state" @click="refresh">刷新状态</button><button v-if="state && ['unknown','error','waiting_tool','running'].includes(state.status)" @click="action('resume')" :disabled="busy">核实结果</button><button v-if="state" @click="action('cancel')">停止后续处理</button></div>
    <p class="muted">关闭页面只停止观察。停止后续处理不能撤销已提交的业务操作。</p>
    <details v-if="scripted"><summary>三条脚本模型演示指引（执行真实沙箱操作）</summary><ol><li>查询商品目录 shirt → alice@example.com → A101 shirt-m 换成 shirt-l，使用 credit_card，有货就换 → 确认。</li><li>A101 shirt-m 退货，使用 credit_card；A100 修改配送地址 → 第一笔先别退货，有货就换 shirt-m 到 shirt-l，使用 credit_card；第二笔先不改地址。</li><li>独立故障演示沙箱：取消 A100 不再需要 → 确认 → 结果未知 → 刷新 / 核实结果。</li></ol><p>各旅程使用独立新沙箱，启动命令见阶段交接；这不是开放域模型能力评测。</p></details>
  </section>
  <aside class="service-sidebar"><GoalList :goals="state?.goals" @withdraw="goal=>action('cancel',{goal_id:goal})"/><ProposalCard :state="state" :busy="busy" @approve="p=>action('approvals',{proposal:p})" @withdraw="goal=>action('cancel',{goal_id:goal})"/><EvidencePanel :state="state" :api="api"/><section v-if="state?.handoffs?.length" class="work-card"><h2>人工接管</h2><p>已登记接管事项，问题尚未解决。</p><pre>{{ JSON.stringify(state.handoffs,null,2) }}</pre></section></aside>
</div></template>
<script setup>
import {ref,computed,onMounted,onBeforeUnmount,watch,nextTick} from 'vue'
import {mergeEvents,statusLabel,latestSnapshot,retainAttempt} from '../lib/runState.js'
import GoalList from '../components/GoalList.vue'
import ProposalCard from '../components/ProposalCard.vue'
import EvidencePanel from '../components/EvidencePanel.vue'
const props=defineProps({api:Object,principal:Object,scripted:Boolean})
const key=`servora:${props.principal.tenant_id}:${props.principal.actor_id}`
let saved;try{saved=JSON.parse(sessionStorage.getItem(key)||'{}')}catch{saved={}}
const state=ref(null),run=ref(saved.run||''),events=ref(saved.events||[]),attempt=ref(saved.attempt||null),draft=ref(''),error=ref(''),connection=ref('尚未连接'),busy=ref(false)
const messageList=ref(null)
watch(events,async()=>{await nextTick();if(messageList.value)messageList.value.scrollTop=messageList.value.scrollHeight})
const chat=computed(()=>events.value.filter(e=>e.kind==='input'||e.kind==='published'))
let controller,timer,closed=false
function persist(){sessionStorage.setItem(key,JSON.stringify({run:run.value,events:events.value,attempt:attempt.value}))}
async function refresh(){const id=run.value;if(!id)return;const incoming=await props.api.get(`/runs/${id}`);if(run.value===id&&!closed)state.value=latestSnapshot(state.value,incoming)}
function connect(){controller?.abort();if(!run.value)return;controller=new AbortController();const current=run.value
 props.api.stream(current,Math.max(0,...events.value.map(e=>e.seq)),async incoming=>{if(current!==run.value)return;events.value=mergeEvents(events.value,incoming);persist();await refresh()},text=>connection.value=text,controller.signal)
}
async function ensureRun(){if(run.value)return
 const createKey=key+':creating';let id=sessionStorage.getItem(createKey);if(!id){id=crypto.randomUUID();sessionStorage.setItem(createKey,id)}
 const response=await props.api.post('/runs',{client_request_id:id});state.value=response.data;run.value=state.value.run_id;persist();sessionStorage.removeItem(createKey);connect()
}
async function settle(req){
 while(!closed && attempt.value?.body.client_request_id===req){
   const result=await props.api.api(`/runs/${run.value}/requests/${encodeURIComponent(req)}`)
   await refresh()
   if(result.status!==202){attempt.value=null;busy.value=false;persist();return}
   await new Promise(resolve=>setTimeout(resolve,350))
 }
}
async function retry(){if(!attempt.value)return;busy.value=true;error.value=''
 try{const pending=attempt.value;await props.api.post(`/runs/${run.value}/${pending.endpoint}`,pending.body,true);await settle(pending.body.client_request_id)}
 catch(e){error.value=`${e.status===409?'请求冲突或方案已过期，请刷新后核对：':e.status===403?'权限拒绝：':'请求未完成：'}${e.message}`;busy.value=false;if(!retainAttempt(e)){attempt.value=null;persist()}await refresh().catch(()=>{})}
}
async function submit(endpoint,payload={}){
 if(attempt.value && endpoint!=='cancel'){error.value='上个请求仍待确认回执，请先重试原请求。';return}
 try{await ensureRun();attempt.value={endpoint,body:{...payload,client_request_id:crypto.randomUUID(),expected_version:state.value.state_version}};persist();await retry()}catch(e){error.value=e.message;busy.value=false}
}
async function send(){if(busy.value||!draft.value.trim())return;const text=draft.value;draft.value='';await submit('messages',{message:text})}
async function action(endpoint,payload={}){await submit(endpoint,payload)}
function fresh(){controller?.abort();run.value='';state.value=null;events.value=[];attempt.value=null;error.value='';connection.value='尚未连接';persist()}
onMounted(async()=>{try{await refresh();connect();if(attempt.value)retry()}catch(e){error.value=e.message}timer=setInterval(()=>{if(run.value)refresh().catch(e=>{connection.value=`连接中断 · ${e.message}`})},2000)})
onBeforeUnmount(()=>{closed=true;controller?.abort();clearInterval(timer)})
</script>
