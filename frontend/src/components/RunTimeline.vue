<template><section class="work-card"><h2>运行时间线与失败定位</h2><p>仅展示公开记录的事件与调用信息，不展示模型隐藏思维链。</p>
  <p v-if="!trace">选择案件以读取运行轨迹。</p><template v-else>
  <p>模型调用 {{ trace.billing.calls }} 次 · {{ trace.billing.tokens }} tokens · 费用 {{ trace.billing.cost ?? '未知（缺少价格或用量）' }}</p>
  <p>基础设施异常 {{ trace.metrics.infrastructure_errors }} · 合法业务拒绝 {{ trace.metrics.business_rejections }} · 目标完成 {{ trace.metrics.goals_completed }}/{{ trace.metrics.goals_total }}</p>
  <article v-for="failure in trace.delivery_spans || []" :key="failure.span_id" class="error-box"><strong>后台投递失败 · {{ failure.error.category }}</strong><p>{{ failure.error.detail }}</p><small>span {{ failure.span_id }} · turn {{ failure.turn_id }} · 目标 {{ failure.goal_ids.join(', ') || '此请求未绑定单一目标' }}</small><details><summary>失败时适用版本</summary><pre>{{ JSON.stringify(failure.versions,null,2) }}</pre></details></article>
  <details><summary>固定版本与配置</summary><pre>{{ JSON.stringify({versions:trace.versions,configuration:trace.configuration},null,2) }}</pre></details>
  <details><summary>逐调用费用对账</summary><pre>{{ JSON.stringify(trace.billing_spans,null,2) }}</pre></details>
  <article v-for="e in trace.events.filter(x=>x.kind!=='context_message')" :key="e.event_id" class="timeline-row" :class="{'event-error':e.failure_category}" :data-span="e.span_id">
    <details><summary>#{{ e.seq }} · {{ e.kind }} · {{ e.role }} <strong v-if="e.failure_category">{{ e.failure_category }}</strong></summary>
    <p>case {{ e.case_id }} · turn {{ e.turn_id }} · span {{ e.span_id }} · 目标 {{ e.goal_ids.join(', ') || '无办理目标' }}</p><pre>{{ JSON.stringify({payload:e.payload,versions:e.versions},null,2) }}</pre></details>
  </article></template>
</section></template>
<script setup>defineProps({trace:Object})</script>
