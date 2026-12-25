<script setup>
import { computed, reactive } from 'vue'
const props=defineProps({facts:Object,seq:Number,latest:Boolean,disabled:Boolean})
const emit=defineEmits(['command'])
const trace=computed(()=>props.facts?.supervisor)
function taskName(id){
  const role=trace.value?.roles?.[id] || id
  const label=labels[role] || role
  return role===id ? label : label+' · '+id
}
const patch=computed(()=>props.facts?.correction)
const values=reactive({})
const labels={ANSWER:'直接回答',CLARIFY:'补充信息',INSPECT:'档案检查',CREATE:'新建分析',REVIEW:'解读结果',
  EXTEND:'追加任务',MODIFY:'修订方案',COMPARE:'方案比较',REPLAN:'重新规划',RESUME:'续跑',
  knowledge:'育种问答',quality:'数据质控',genomics:'基因分析',modeling:'模型优化',breeding:'遗传评估与选配',
  ok:'复核通过',warning:'警告，可继续',partial:'部分可用',unverified:'未复核',blocked:'必须阻断',checked:'已检查',needs_input:'待补件',unavailable:'不可用',replan:'请求重规划',
  pending:'待批准',approved:'已发布',rejected:'已驳回',run:'专业检查',context:'读取摘要',verify:'补充核验',
  direct:'直接查询',COMPLETED:'已交付',WAITING_APPROVAL:'等待确认',NEEDS_INPUT:'待补充信息',
  PARTIAL:'部分交付',NEEDS_ACTION:'缺少交付物',BLOCKED:'受阻',BUDGET_EXHAUSTED:'预算已用完',NEEDS_REPLAN:'需要重规划',
  ADD_TASK:'增加检查',ADD_DEPENDENCY:'增加前置条件',RETRY_TASK:'重新核验',
  llm:'模型规划',rules:'规则分发',fallback:'规则回退'}
function preview(i){
  if(values[i] === '' || !Number.isFinite(values[i])) return
  emit('command','/correct '+props.seq+' '+(i+1)+' '+values[i])
}
</script>

<template>
  <section v-if="trace" class="tracebox">
    <div v-if="facts.decision_report?.schema_version===1" class="report">
      <b>预检结论</b>
      <div v-for="item in facts.decision_report.findings" :key="item.task_id || item.agent">
        <strong>{{taskName(item.task_id || item.agent)}}</strong> · {{item.reason}}
        <small v-if="item.usable_goals.length">可继续 {{item.usable_goals.join('、')}}</small>
        <small v-if="item.blocked_goals.length">暂缓 {{item.blocked_goals.join('、')}}</small>
      </div>
    </div>
    <details open>
      <summary>执行过程 · {{labels[trace.planner] || '主管'}} · {{trace.waves?.length || 0}} 批
        <span v-if="trace.resumed">已恢复</span><span v-if="trace.replans">调整 {{trace.replans}} 次</span>
      </summary>
      <div v-if="trace.intent">
        {{labels[trace.intent] || trace.intent}}
        <span v-if="trace.base_status"> · 原任务 {{trace.base_status}}</span>
        <span v-if="trace.route==='review'"> · 只读</span>
        <span v-if="facts.delivery"> · {{labels[facts.delivery.status] || facts.delivery.status}}</span>
        <span v-else-if="trace.status==='drafted'"> · 草案待确认</span>
        <span v-if="facts.delivery?.repairs && Object.keys(facts.delivery.repairs).length">
          · 补救 {{Object.values(facts.delivery.repairs).reduce((total,n)=>total+n,0)}} 次
        </span>
      </div>
      <div v-if="facts.delivery?.approval_pending && facts.delivery.status !== 'WAITING_APPROVAL'">草案仍需确认</div>
      <div v-if="facts.delivery?.failed_tasks?.length">未通过 {{facts.delivery.failed_tasks.map(taskName).join('、')}}</div>
      <div v-for="(change,i) in trace.amendments" :key="'change-'+i">
        {{labels[change.op] || change.op}} · {{taskName(change.task)}}
        <span v-if="change.after?.length"> ← {{change.after.map(taskName).join('、')}}</span>
      </div>
      <div v-if="trace.review_required?.length">需复核 {{trace.review_required.join('、')}}</div>
      <div v-if="trace.plan_diff?.reuse" class="report">
        <small v-for="(label,key) in {reuse:'复用',recompute:'重算',add:'新增',removed:'移除',blocked:'受阻'}" :key="key">
          <template v-if="trace.plan_diff[key]?.length">{{label}} {{trace.plan_diff[key].join('、')}}</template>
        </small>
      </div>
      <div v-for="(group,i) in trace.waves" :key="i" class="wave">
        <small>第 {{i+1}} 批 {{group.length>1?'· 并行':''}}</small>
        <details v-for="name in group" :key="name">
          <summary>{{taskName(name)}} · {{labels[trace.results[name]?.verdict || trace.tasks[name]]}}
            <small>{{trace.results[name]?.elapsed_ms}} ms</small>
          </summary>
          <div v-if="trace.dependencies[name]?.length">依赖 {{trace.dependencies[name].map(taskName).join('、')}}</div>
          <div>{{trace.results[name]?.actions?.map(n=>labels[n]).join(' → ')}}</div>
          <div>{{trace.results[name]?.review}}</div>
        </details>
      </div>
      <div v-if="trace.blocked?.length">等待前置条件 · {{trace.blocked.map(taskName).join('、')}}</div>
    </details>
    <details v-if="facts.quality_examples?.length">
      <summary>质控问题 · 展示 {{facts.quality_examples.length}} 条</summary>
      <div v-for="(item,i) in facts.quality_examples" :key="i" class="wave">
        <b>{{item.animal}} · {{item.trait}}</b> 表 {{item.table ?? '—'}} 第 {{item.row ?? '—'}} 行 · 原值 {{item.raw || '空'}}
        <div>{{item.advice}}</div>
        <template v-if="facts.quality_source && ['missing','outlier'].includes(item.kind)">
          <input type="number" step="any" v-model.number="values[i]" aria-label="校正值" placeholder="核实后的数值"/>
          <button :disabled="disabled || !Number.isFinite(values[i])" @click="preview(i)">预览校正</button>
        </template>
      </div>
    </details>
  </section>
  <section v-if="patch" class="tracebox">
    <b>{{labels[patch.status]}} · {{patch.base.version_id}} {{patch.published}}</b>
    <div>{{patch.issue.animal}} · {{patch.issue.trait}}　{{patch.old ?? '空'}} → {{patch.value}}</div>
    <div>复检问题数 {{Object.values(patch.review).reduce((a,b)=>a+b,0)}}</div>
    <template v-if="latest && patch.status==='pending'">
      <button :disabled="disabled" @click="emit('command','/approve '+patch.id)">批准并发布新版</button>
      <button :disabled="disabled" @click="emit('command','/reject '+patch.id)">驳回</button>
    </template>
  </section>
</template>

<style scoped>
.report{padding-bottom:10px;border-bottom:1px solid #cddfd8;margin-bottom:10px}
.report div{margin-top:6px}
.report small{display:block;margin:0}
.tracebox{border:1px solid #cddfd8;border-radius:12px;background:#f6fbf9;color:#214d45;padding:12px 16px;margin:12px 0;font-size:14px;line-height:1.8;overflow-wrap:anywhere}
summary{cursor:pointer;font-weight:600}small,span{font-weight:400;color:#516c65;margin-left:6px}
.wave{border-left:2px solid #78b3a3;padding-left:12px;margin:10px 0}
button,input{border:1px solid #a3c3b9;background:white;padding:6px 10px;border-radius:7px;margin:5px 6px 0 0;max-width:100%}
button{color:#145e50;cursor:pointer}button:disabled{opacity:.5;cursor:default}
</style>
