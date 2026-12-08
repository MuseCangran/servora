<template><section class="work-card"><h2>证据与结果</h2>
  <p v-if="!state?.result && !state?.evidence_refs?.length" class="muted">尚无已发布的证据或业务结果。</p>
  <div v-for="ref in state?.evidence_refs || []" :key="ref.evidence_id" class="evidence-row"><button @click="read(ref)">{{ ref.source_id }} · {{ ref.version }} · {{ ref.location }}</button></div>
  <p v-if="error" role="alert" class="error-box">{{ error }}</p><pre v-if="content">{{ JSON.stringify(content,null,2) }}</pre>
  <details v-if="state?.result"><summary>已记录的业务结果与操作回执</summary><pre>{{ JSON.stringify(state.result,null,2) }}</pre></details>
  <p v-if="state?.result?.receipt?.result?.settlement === 'requested_not_settled'">退换货申请已提交；这不表示退款到账或换货已经送达。</p>
</section></template>
<script setup>
import {ref} from 'vue'
const props=defineProps({state:Object,api:Object});const content=ref(null),error=ref('')
async function read(evidence){error.value='';try{content.value=(await props.api.post(`/runs/${props.state.run_id}/evidence/read`,evidence)).data}catch(e){content.value=null;error.value=`证据不可用或已退役：${e.message}`}}
</script>
