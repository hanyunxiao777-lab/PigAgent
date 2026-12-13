<script setup>
import { computed, ref, shallowRef } from 'vue'
import { ArrowLeft, ArrowUpRight, Library, Database, Dna } from '@lucide/vue'
import { api, steps } from '../api'
import { samples } from '../data'
import Details from '../components/Details.vue'

const props=defineProps({demo:Boolean,datasets:Array})
const emit=defineEmits(['imported','login','bind'])
const chosen=shallowRef(null), report=ref(null), busy=ref(false), error=ref('')
const groups=[['业务场景',false],['入门示例',true]]
const imported=computed(()=>new Map(props.datasets.filter(d=>d.sample_id).map(d=>[d.sample_id,d])))
/** 打开时只预检，离开时通过对象身份丢弃迟到的响应，不在浏览阶段建立用户副本。 */
async function preview(row) {
  // 长列表底部的卡片切换成详情后，确保手机先显示标题和第一张表。
  document.querySelector('.page')?.scrollTo({top:0})
  chosen.value=row
  report.value=null
  error.value=''
  if(props.demo || !row) return
  busy.value=true
  try {
    const result=await api('samples/'+row.id+'/')
    if(chosen.value===row) report.value=result
  } catch(e) {if(chosen.value===row) error.value=e.message}
  finally {if(chosen.value===row) busy.value=false}
}
/** 用户核对后用服务端预检凭据换取自己的固定版本，同一份材料可重复打开。 */
async function useSample() {
  if(!report.value || busy.value) return
  busy.value=true
  error.value=''
  try {
    const detail=await api('samples/'+chosen.value.id+'/','POST',{preflight_id:report.value.preflight_id})
    emit('imported',detail)
  } catch(e) {error.value=e.message}
  finally {busy.value=false}
}
</script>
<template>
  <template v-if="!chosen">
    <p>以下均为合成材料。{{demo?'可查看样行，登录后可导入个人空间。':'确认导入后才会写入个人档案，重复使用会打开已有版本。'}}</p>
    <section class="stack" v-for="[name,small] in groups" :key="name">
      <h3 class="row"><Library/>{{ name }} <small>{{samples.filter(s=>s.tutorial===small).length}} 套</small></h3>
      <div class="grid library-grid">
        <button class="list-item stack sample-card" v-for="row in samples.filter(s=>s.tutorial===small)" :key="row.id" @click="preview(row)">
          <span class="row"><span class="tag">{{small?'入门':row.id.slice(0,2)}}</span><b class="grow">{{row.title}}</b><ArrowUpRight/></span>
          <span class="desc">{{row.description}}</span>
          <span class="row wrap"><small><Database/> {{row.animals}} 头 · {{row.tables.length}} 张表</small>
            <small v-if="row.chips"><Dna/> {{row.chips}} 组芯片</small>
            <small v-if="!demo && imported.has(row.id)" class="good">已导入</small></span>
        </button>
      </div>
    </section>
  </template>
  <template v-else>
    <div class="row wrap between"><h2>{{chosen.title}}</h2>
      <button class="text" :disabled="busy" @click="preview(null)"><ArrowLeft/>所有示例</button>
    </div>
    <p>{{chosen.description}} · {{chosen.animals}} 头 · {{chosen.chips}} 组芯片</p>
    <div class="box stack" v-for="table in chosen.tables" :key="table.name">
      <div class="row wrap"><b>{{table.name}}</b><small>共 {{table.count}} 行，展示前 3 行</small></div>
      <div class="table-scroll"><table><thead><tr><th v-for="cell in table.rows[0]">{{cell}}</th></tr></thead>
        <tbody><tr v-for="row in table.rows.slice(1)"><td v-for="cell in row">{{cell || '—'}}</td></tr></tbody>
      </table></div>
    </div>
    <p v-if="busy" role="status">正在核对示例材料…</p>
    <div v-if="error" class="notice">{{error}} <button class="text" @click="preview(chosen)">重新预检</button></div>
    <div v-if="demo" class="row wrap">
      <button class="soft" @click="emit('bind',datasets.find(d=>d.sample_id===chosen.id))">关联演示对话</button>
      <button class="primary" @click="emit('login')">登录后导入</button>
    </div>
    <section v-else-if="report" class="box stack">
      <h3>材料预检与配套方案</h3>
      <div class="row wrap"><span v-for="s in report.steps" :key="s" class="pill">{{steps[s] || s}}</span></div>
      <p v-for="msg in report.issues" class="notice">{{msg}}</p>
      <Details :value="report" caption="查看字段映射、性状单位和质量明细"/>
      <p>仅创建或打开当前账号的示例档案。你可以另行确认分析，或绑定对话后调整方案。</p>
      <button class="primary" :disabled="busy" @click="useSample">{{imported.has(chosen.id)?'打开示例档案':'确认导入我的档案'}}</button>
    </section>
  </template>
</template>
<style scoped>
.library-grid{gap:13px}
.sample-card{gap:10px;justify-content:flex-start;transition:border-color .15s}
.sample-card:hover{border-color:#a299ef;background:#fafaff}
.sample-card .desc{font-weight:400;font-size:14px;color:#64697e;flex:1}
.tag{padding:3px 8px;background:#f1eeff;color:#6252cc;border-radius:7px;font-weight:650;font-size:13px}
.sample-card small{display:inline-flex;align-items:center;gap:5px}
.sample-card small svg{width:15px;height:15px}
.table-scroll{overflow-x:auto}
table{width:100%;font-size:13px;white-space:nowrap;text-align:left;border-collapse:collapse}
th,td{padding:9px 12px;border-bottom:1px solid var(--border)}
th{background:#f7f7fc;color:#565875}
</style>
