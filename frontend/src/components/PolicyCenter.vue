<script setup>
import {computed, onMounted, ref} from 'vue'
import {api} from '../api'

const props=defineProps({dataset:String, goal:String})
const emit=defineEmits(['select'])
const items=ref([]), rules=ref([]), history=ref([]), id=ref(''), key=ref('')
const farm=ref(''), line=ref(''), limits=ref({}), reason=ref(''), error=ref(''), busy=ref(false)
const current=computed(()=>items.value.find(p=>p.id===id.value))
const severity={blocked:'阻断',partial:'部分可用',warning:'警告'}
async function load(){
  const data=await api('policies/')
  items.value=data.items.filter(p=>p.scope.dataset_id===props.dataset && p.scope.goal===props.goal)
  rules.value=data.rules
}
async function edit(){
  const p=current.value
  farm.value=p?.scope.farm||''
  line.value=p?.scope.line||''
  limits.value={...p?.review}
  reason.value=''
  history.value=[]
  if(p) history.value=(await api('policies/'+p.id+'/')).items
}
async function run(fn){
  if(busy.value) return
  busy.value=true
  error.value=''
  try {await fn()} catch(e){error.value=e.message} finally {busy.value=false}
}
async function change(action,source){
  const name=id.value||key.value.trim()
  if(!/^[a-z][a-z0-9_-]{0,63}$/.test(name)) throw new Error('请使用小写字母开头的英文标识')
  if(!reason.value.trim()) throw new Error('请填写变更原因')
  const body={action,expected_version:current.value?.version||0,reason:reason.value,source}
  if(action==='publish'){
    body.scope={farm:farm.value.trim(),line:line.value.trim(),dataset_id:props.dataset,goal:props.goal}
    body.review=Object.fromEntries(Object.entries(limits.value).filter(([,v])=>v!=='' && v!=null))
  }
  if(!window.confirm('确认'+({publish:'发布',disable:'停用',restore:'恢复'})[action]+'策略 '+name+'？已有未确认方案需重新预检。')) return
  await api('policies/'+name+'/','POST',body)
  emit('select',null)
  await load()
  id.value=name
  await edit()
}
onMounted(()=>run(load))
</script>

<template>
  <details @keydown.enter.prevent>
    <summary>业务策略管理 · {{items.length}} 套</summary>
    <fieldset class="stack" :disabled="busy">
      <small>当前档案 {{dataset}} · {{goal}}。发布后请单独选择应用到本方案。</small>
      <label>策略<select v-model="id" @change="run(edit)">
        <option value="">新建策略</option>
        <option v-for="p in items" :key="p.id" :value="p.id">{{p.scope.farm}} / {{p.scope.line}} · {{p.id}} v{{p.version}} {{p.active?'':'已停用'}}</option>
      </select></label>
      <template v-if="current?.active">
        <pre>{{JSON.stringify(current.review,null,2)}}</pre>
        <button type="button" class="soft" @click="emit('select',{id,version:current.version})">采用已发布版本 v{{current.version}}</button>
      </template>
      <label v-if="!current">策略标识<input v-model="key" placeholder="farm-a-line-1" maxlength="64"></label>
      <div class="row wrap">
        <label>猪场<input v-model="farm" :readonly="!!current"></label>
        <label>品系<input v-model="line" :readonly="!!current"></label>
      </div>
      <small>留空表示不启用。比例使用 0 至 1。所选规则必须有对应计算步骤。</small>
      <label v-for="r in rules" :key="r.key">
        {{r.key}} · {{severity[r.severity]}} · {{r.explanation}}
        <input type="number" v-model.number="limits[r.key]" step="any" :placeholder="(r.operator==='ge'?'下限':'上限')+' · '+r.unit">
      </label>
      <label>变更原因<input v-model="reason" maxlength="500"></label>
      <div class="row wrap">
        <button type="button" class="soft" @click="run(()=>change('publish'))">发布新版本</button>
        <button v-if="current?.active" type="button" class="text" @click="run(()=>change('disable'))">停用当前版本</button>
      </div>
      <details v-for="p in history" :key="p.version">
        <summary>v{{p.version}} · {{p.active?'发布':'停用'}} · {{p.reason}}</summary>
        <small>{{p.created}}</small><pre>{{JSON.stringify(p.review,null,2)}}</pre>
        <button v-if="p.active && p.version!==current?.version" type="button" class="text" @click="run(()=>change('restore',p.version))">恢复为新版本</button>
      </details>
      <p v-if="error" role="alert" class="notice">{{error}}</p>
    </fieldset>
  </details>
</template>

<style scoped>
fieldset{border:0;padding:12px 0;min-width:0}
label{overflow-wrap:anywhere}
</style>
