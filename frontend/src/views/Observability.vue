<script setup>
import { ref, onMounted } from 'vue'
import { api } from '../api'
const props=defineProps({demo:Boolean,admin:Boolean})
const emit=defineEmits(['error','login'])
const scope=ref('account'), summary=ref(null), loading=ref(false)
const kinds={tokens:'当日 Token',worker:'活动工作进程',gpu:'活动 GPU 名额'}
async function refresh(){
  if(props.demo || loading.value)return
  loading.value=true
  try{summary.value=await api('observability/?scope='+scope.value)}
  catch(error){emit('error',error)}
  finally{loading.value=false}
}
function date(v){return new Date(typeof v==='number'?v*1000:v).toLocaleString()}
onMounted(refresh)
</script>

<template>
  <section class="monitor">
    <header class="monitor-head">
      <div><h2>运行监控</h2><p v-if="summary">统计日 {{summary.period}} (UTC)</p></div>
      <div class="row">
        <select v-if="admin" v-model="scope" @change="refresh" :disabled="loading"><option value="account">当前账号</option><option value="deployment">部署全局</option></select>
        <button class="soft" @click="refresh" :disabled="loading||demo">刷新</button>
      </div>
    </header>
    <p v-if="demo" class="notice">登录后查看实际账本和执行记录。<button class="soft" @click="emit('login')">登录</button></p>
    <p v-else-if="loading&&!summary">读取运行记录…</p>
    <template v-if="summary">
      <div class="metrics">
        <article v-for="(label,key) in kinds" :key="key">
          <small>{{label}}</small><strong>{{summary.resources[key]?.used ?? 0}}</strong>
          <small>{{summary.resources[key]?.records ?? 0}} 条资源记录</small>
          <small v-if="key==='tokens'&&summary.token_limit">配置额度 {{summary.token_limit}}</small>
        </article>
      </div>
      <h3>最近 50 条追踪</h3>
      <div v-if="!summary.traces.length" class="notice">暂无运行记录。</div>
      <div class="records" v-else>
        <details v-for="trace in summary.traces" :key="trace.trace_id" class="record">
          <summary>
            <span>{{trace.kind==='run_event'?'运行事件 '+trace.run_id:trace.kind==='worker'?'计算步骤 '+trace.run_id:trace.kind==='model'?'模型请求':'Agent 对话'}}</span>
            <span>{{trace.status || (trace.error?'异常':'完成')}}</span>
            <small>{{trace.started_at?date(trace.started_at):'—'}}</small>
          </summary>
          <p v-if="trace.kind==='run_event'">步骤状态 {{JSON.stringify(trace.step_counts)}} · 版本 {{trace.revision}}</p>
          <p v-else>模型调用 {{trace.llm_calls ?? '—'}} · 工具调用 {{trace.tool_calls ?? '—'}} · 耗时 {{trace.ms ?? '—'}} ms · Token {{trace.input_tokens ?? '—'}} / {{trace.output_tokens ?? '—'}}</p>
          <div v-for="(event,i) in trace.lifecycle" :key="i" class="event"><span>{{event.kind}} · {{event.capability}}</span><span>{{event.phase}}</span><small>{{event.elapsed_ms}} ms</small></div>
        </details>
      </div>
    </template>
  </section>
</template>

<style scoped>
.monitor{max-width:1120px;margin:auto;padding:24px}
.monitor-head{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:16px 0 26px}
.metrics article,.record{border:1px solid #e1e5e9;border-radius:10px;padding:14px}
.metrics article{display:grid;gap:8px}.metrics strong{font-size:28px;font-variant-numeric:tabular-nums}
.records{display:grid;gap:8px}.record summary{display:flex;justify-content:space-between;gap:10px;cursor:pointer;flex-wrap:wrap}
.event{display:grid;grid-template-columns:2fr 1fr 1fr;gap:8px;padding:5px 0;font-size:13px}
</style>
