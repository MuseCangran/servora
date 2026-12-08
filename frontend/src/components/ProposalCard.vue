<template>
  <section v-if="state?.proposal" class="work-card proposal-card" data-testid="proposal">
    <span class="eyebrow">服务端方案 · v{{ p.version }}</span><h2>{{ actionLabel(p.action || 'cancel_order') }}</h2>
    <p>对象 {{ p.arguments.order_id || p.arguments.user_id }} · 政策 {{ p.policy_version }}</p>
    <table class="proposal-table"><thead><tr><th>变更项</th><th>变更前</th><th>确认后</th></tr></thead><tbody><tr v-for="row in proposalRows(p)" :key="row.field"><th>{{ fieldLabel(row.field) }}</th><td>{{ displayValue(row.before) }}</td><td>{{ displayValue(row.after) }}</td></tr></tbody></table>
    <p v-if="p.action?.includes('delivered_order_items')">确认后提交售后申请，不代表退款到账或换货已送达。</p>
    <details><summary>金额、影响及绑定版本</summary><pre>{{ JSON.stringify({effects:p.effects,arguments:p.arguments,dependencies:p.dependencies,object_version:p.object_version},null,2) }}</pre></details>
    <p>有效至 {{ new Date(p.expires_at*1000).toLocaleString() }}。确认仅适用于此版本。</p>
    <div class="button-row"><button class="primary" :disabled="busy || !allowed" @click="$emit('approve',p)">确认此方案</button><button :disabled="busy || !allowed" @click="$emit('withdraw',p.goal_id)">撤回方案</button></div>
    <p v-if="!allowed" role="status">{{ p.expires_at <= now ? '方案已过期，请重新描述诉求以生成新方案。' : '方案已处理、已替换或结果待核实；不能重复确认。' }}</p>
  </section>
</template>
<script setup>
import {computed,onMounted,onBeforeUnmount,ref} from 'vue'
import {canApprove,actionLabel,proposalRows,fieldLabel,displayValue} from '../lib/runState.js'
const props=defineProps({state:Object,busy:Boolean});defineEmits(['approve','withdraw'])
const now=ref(Date.now()/1000),p=computed(()=>props.state.proposal),allowed=computed(()=>canApprove(props.state,now.value));let timer
onMounted(()=>timer=setInterval(()=>now.value=Date.now()/1000,1000));onBeforeUnmount(()=>clearInterval(timer))
</script>
