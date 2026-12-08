<template>
  <section class="work-card"><h2>目标进度</h2>
    <p v-if="!goals?.length" class="muted">尚无办理目标。可以先咨询商品或核验身份。</p>
    <article v-for="goal in goals" :key="goal.goal_id" class="goal-row" :data-goal="goal.goal_id">
      <strong>{{ actionLabel(goal.action) }} · {{ goal.subject_ref || '待明确对象' }}</strong>
      <span class="state-chip" :data-state="goal.status">{{ statusLabel(goal.status) }}</span>
      <small>目标 {{ goal.goal_id }} · v{{ goal.version }}</small>
      <p v-if="['pending','needs_clarification','needs_revalidation'].includes(goal.status)">请补充此目标的商品、付款方式、完整地址或办理条件。</p>
      <details v-if="Object.keys(goal.constraints || {}).length"><summary>条件与已知信息</summary><pre>{{ JSON.stringify(goal.constraints,null,2) }}</pre></details>
      <button v-if="!readonly && !['completed','withdrawn','rejected'].includes(goal.status)" @click="$emit('withdraw',goal.goal_id)">撤回此目标</button>
    </article>
  </section>
</template>
<script setup>
import {statusLabel,actionLabel} from '../lib/runState.js'
defineProps({goals:Array,readonly:Boolean});defineEmits(['withdraw'])
</script>
