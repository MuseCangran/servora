<template><section class="work-card"><h2>正式评测</h2>
<p v-if="!report?.items?.length">未运行 / 待完成。尚无正式评测数据；脚本演示和组件开发集不作为正式成绩。</p>
<article v-for="job in report?.items || []" :key="job.id"><h3>{{ job.id }} · {{ job.status }}</h3><p v-if="job.error" role="alert">{{ job.error }}</p><details><summary>版本清单与真实报告</summary><pre>{{ JSON.stringify(job,null,2) }}</pre></details></article>
</section></template><script setup>defineProps({report:Object})</script>
