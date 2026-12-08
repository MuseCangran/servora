<template><div class="operations-page">
  <div class="section-top"><div><h1>{{ principal.role==='operator'?'运营工作台':'客服工作台' }}</h1><p>案件、接管事项与运行证据来自服务端。</p></div><button @click="load">刷新工作台</button></div>
  <p v-if="error" role="alert" class="error-box">{{ error }}</p>
  <section v-if="monitor" class="work-card"><h2>服务监控</h2><p>{{ monitor.runs }} 个运行 · 已核验目标 {{ monitor.goals_completed }}/{{ monitor.goals_total }} · 模型调用 {{ monitor.model_calls }} 次 · {{ monitor.tokens }} tokens · 总费用 {{ monitor.cost ?? '未知（用量或价格未完整）' }}</p><p>基础设施异常 {{ monitor.infrastructure_errors }} · 合法业务拒绝 {{ monitor.business_rejections }}。业务拒绝不作为故障降权依据。</p></section>
  <div class="operations-grid"><section class="work-card"><h2>案件队列</h2><p v-if="!cases.length">暂无案件。客户发起会话后将在这里出现。</p><button class="case-choice" v-for="s in cases" :key="s.run_id" @click="select(s)"><strong>{{ s.case_id }}</strong><span>{{ statusLabel(s.status) }}</span><small>{{ s.goals.length }} 个目标 · {{ s.handoffs.length }} 条交接</small></button></section>
  <div><template v-if="selected"><section class="work-card"><h2>案件 {{ selected.case_id }}</h2><p>run {{ selected.run_id }}</p><div class="button-row"><button @click="download">导出脱敏轨迹</button><button @click="replay">只读回放</button></div><p v-if="replayed" role="status">只读回放已加载，没有调用模型或写工具。</p><h3>人工交接</h3><p v-if="!selected.handoffs.length">暂无交接记录。</p><pre v-else>{{ JSON.stringify(selected.handoffs,null,2) }}</pre>
  <details v-if="principal.role==='operator'"><summary>新建沙箱分支重跑</summary><p>创建全新零售沙箱，不继承确认或身份核验；新模型调用单独计费。</p><input v-model="branchMessage" aria-label="分支初始消息" placeholder="新沙箱初始消息"/><label><input type="checkbox" v-model="branchConsent"/>明确新建沙箱并记录新费用</label><button :disabled="!branchConsent||!branchMessage" @click="branch">创建沙箱并运行</button><pre v-if="branchResult">{{ JSON.stringify(branchResult,null,2) }}</pre></details>
  </section><GoalList :goals="selected.goals" readonly/><RunTimeline :trace="trace"/></template><section v-else class="work-card"><p>选择案件查看目标、失败原因、span、版本及费用。</p></section></div></div>
  <section class="work-card"><h2>技能版本</h2><p>技能由版本化文件部署；已开始的 run 固定原版本，不在线覆盖。</p><div v-for="skill in skills" :key="skill.name" class="skill-row"><strong>{{ skill.name }} · v{{ skill.version }}</strong><p>{{ skill.description }}</p><code>{{ skill.content_hash }}</code></div></section>
  <template v-if="principal.role==='operator'">
  <section class="work-card"><h2>知识发布</h2><p>发布使用后端当前版本校验。索引失败不会覆盖已发布版本。</p><form class="knowledge-form" @submit.prevent="ingest"><input v-model="doc.id" placeholder="文档 ID" aria-label="文档 ID" required/><select v-model="doc.locale" aria-label="文档语言"><option value="zh">中文</option><option value="en">English</option></select><input v-model="doc.version" placeholder="版本" aria-label="文档版本" required/><input v-model="doc.source" placeholder="来源文件 / URL" aria-label="文档来源" required/><textarea v-model="doc.content" placeholder="粘贴文档正文，或选择 UTF-8 文本文件" aria-label="文档正文" required></textarea><input type="file" accept=".txt,.md" aria-label="上传文本知识" @change="file"/><button class="primary">导入并索引</button></form>
  <p v-if="knowledgeJob">索引任务 {{ knowledgeJob.job_id || knowledgeJob.job }} · {{ knowledgeJob.status || '已提交' }}</p>
  <p v-if="!documents.length">暂无知识版本。</p><article v-for="d in documents" :key="`${d.id}:${d.version}`" class="document-row"><strong>{{ d.id }} · {{ d.version }} · {{ d.status }}</strong><p v-if="d.error" class="error-box">{{ d.error }}</p><div class="button-row"><button v-if="d.status==='indexed'" @click="publish(d)">发布此版本</button><button v-if="d.status==='published'" @click="retire(d)">退役此版本</button><button v-if="d.status==='failed'" @click="retryKnowledge(d)">重试索引</button></div></article>
  </section><EvalReport :report="evaluations"/></template>
</div></template>
<script setup>
import {ref,onMounted} from 'vue'
import {statusLabel} from '../lib/runState.js'
import GoalList from '../components/GoalList.vue';import RunTimeline from '../components/RunTimeline.vue';import EvalReport from '../components/EvalReport.vue'
const props=defineProps({api:Object,principal:Object})
const monitor=ref(null)
const cases=ref([]),selected=ref(null),trace=ref(null),error=ref(''),skills=ref([]),documents=ref([]),evaluations=ref(null),replayed=ref(false),knowledgeJob=ref(null),branchMessage=ref(''),branchConsent=ref(false),branchResult=ref(null)
const doc=ref({id:'',version:'1',source:'',content:'',locale:'zh'})
async function guard(fn){error.value='';try{await fn()}catch(e){error.value=e.message}}
async function load(){await guard(async()=>{cases.value=(await props.api.get('/cases')).items;monitor.value=await props.api.get('/monitor');skills.value=(await props.api.get('/skills')).skills;if(props.principal.role==='operator'){documents.value=(await props.api.get('/knowledge/documents')).items;evaluations.value=await props.api.get('/eval/jobs')}if(selected.value){const s=cases.value.find(c=>c.run_id===selected.value.run_id);if(s)await select(s)}})}
async function select(s){await guard(async()=>{selected.value=s;trace.value=await props.api.get(`/runs/${s.run_id}/trace`);replayed.value=false})}
async function replay(){await guard(async()=>{trace.value=await props.api.get(`/runs/${selected.value.run_id}/replay`);replayed.value=true})}
async function download(){await guard(async()=>{const data=await props.api.get(`/runs/${selected.value.run_id}/trace/export`);const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download=`servora-${selected.value.run_id}-redacted.json`;a.click();URL.revokeObjectURL(url)})}
async function branch(){await guard(async()=>{const r=await props.api.post(`/runs/${selected.value.run_id}/branches`,{client_request_id:crypto.randomUUID(),new_sandbox:branchConsent.value,message:branchMessage.value});branchResult.value=r.data;for(let i=0;i<120;i++){const data=await props.api.get(`/branches/${r.data.sandbox_id}`);branchResult.value=data;if(['completed','failed'].includes(data.delivery_status))break;await new Promise(r=>setTimeout(r,500))}})}
async function file(e){const f=e.target.files[0];if(f){doc.value.content=await f.text();doc.value.source=f.name}}
async function ingest(){await guard(async()=>{const r=await props.api.post('/knowledge/documents',{...doc.value,tenant_id:props.principal.tenant_id});knowledgeJob.value=await props.api.get(`/knowledge/jobs/${r.data.job_id}`);await load()})}
async function publish(d){await guard(async()=>{const current=documents.value.find(x=>x.id===d.id&&x.status==='published');await props.api.post(`/knowledge/documents/${encodeURIComponent(d.id)}/${encodeURIComponent(d.version)}/publish`,{expected_current:current?.version||null});await load()})}
async function retire(d){await guard(async()=>{await props.api.post(`/knowledge/documents/${encodeURIComponent(d.id)}/${encodeURIComponent(d.version)}/retire`,{});await load()})}
async function retryKnowledge(d){await guard(async()=>{await props.api.post(`/knowledge/jobs/${d.job || d.job_id}/retry`,{});await load()})}
onMounted(load)
</script>
