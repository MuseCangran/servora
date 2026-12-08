<template>
  <template v-if="legacy"><button class="legacy-back" @click="legacy=false">返回务行工作台</button><LegacyApp/></template>
  <div v-else class="app-shell product-shell"><aside class="navigation-rail"><a class="brand" href="#"><span class="brand-mark">S</span><span class="brand-name">Servora 务行</span></a><span class="nav-caption">服务工作空间</span><nav class="view-nav"><button class="active">{{ principal?.role==='customer'?'客户服务':'客服 / 运营' }}</button></nav><div class="rail-bottom"><p>Python · FastAPI · Vue</p><button @click="legacy=true">原界面兼容入口</button><button @click="logout" v-if="principal">切换账号</button></div></aside>
  <main class="workspace product-workspace"><header class="topbar"><strong>让每个诉求都有明确状态</strong><span>{{ principal?.actor_id || '未登录' }} · {{ principal?.role || '身份验证' }}</span></header>
  <div class="product-content"><p class="demo-banner" v-if="health?.provider?.includes('scripted')">脚本模型演示 · 操作真实零售沙箱 · 不代表真实模型评测成绩</p><p class="demo-banner" v-else-if="health">模型 {{ health.provider }} · 调用按已授权配置计费</p>
  <section v-if="!principal" class="work-card login-card"><h1>进入务行工作台</h1><p>权限由服务端验证，客户、客服与运营使用不同账号。</p><form @submit.prevent="login"><label>访问令牌<input v-model="token" type="password" aria-label="访问令牌" autocomplete="off"/></label><button class="primary">登录</button></form><div v-if="health?.mode==='demo'" class="button-row"><button v-for="role in ['alice','bob','support','operator']" :key="role" @click="demoLogin(role)">演示 {{ role }}</button></div><p v-if="error" class="error-box" role="alert">{{ error }}</p></section>
  <CustomerService v-else-if="principal.role==='customer'" :key="identity" :api="api" :principal="principal" :scripted="health?.provider?.includes('scripted')"/>
  <Operations v-else :key="identity" :api="api" :principal="principal"/>
  </div></main></div>
</template>
<script setup>
import {ref,computed,onMounted,defineAsyncComponent} from 'vue'
import {client} from './api/runs.js'
import CustomerService from './views/CustomerService.vue'
import Operations from './views/Operations.vue'
import './product.css'
const LegacyApp=defineAsyncComponent(()=>import('./LegacyApp.vue'))
const legacy=ref(false),token=ref(sessionStorage.getItem('servora-token')||''),principal=ref(null),health=ref(null),error=ref(''),api=ref(null)
const identity=computed(()=>principal.value?`${principal.value.tenant_id}:${principal.value.actor_id}:${principal.value.role}`:'')
async function login(){error.value='';try{const c=client(token.value);principal.value=await c.get('/me');api.value=c;sessionStorage.setItem('servora-token',token.value)}catch(e){principal.value=null;error.value=`登录失败：${e.message}`}}
function logout(){principal.value=null;api.value=null;token.value='';sessionStorage.removeItem('servora-token')}
async function demoLogin(role){token.value=`servora-demo-${role}-token`;await login()}
onMounted(async()=>{try{health.value=await client('').get('/health');if(token.value)await login()}catch(e){error.value=`连接失败：${e.message}`}})
</script>
