<script setup>
import { computed, ref, onMounted } from 'vue'
import { Plus, Database, ArrowLeft, X, Check, Upload, FileSpreadsheet, ArrowUpRight, RotateCw } from '@lucide/vue'
import { api, labels, upload } from '../api'
import Details from '../components/Details.vue'
import Samples from './Samples.vue'
import { sampleTitle } from '../data'

const props = defineProps({datasets:Array,demo:Boolean,initial:String})
const emit = defineEmits(['refresh','bind','plan','error','login'])
const list = ref([]), page = ref(props.initial==='import'?'import':'list')
const tab = ref(props.demo || props.initial==='samples'?'samples':'data')
const busy = ref(false), detail = ref(null), card = ref(null), base = ref(null), hasMore=ref(false)
const reviews = ref([]), chips = ref([]), table = ref(null), registry = ref(null), sheet = ref('')
const allow = ref(false), eventKind = ref(''), before = ref(null), receipt = ref('')
const staged = computed(()=>[...reviews.value,...chips.value])
const changed = computed(()=>card.value?.rows.some(r=>r.input !== (r.target||'') || r.answer || r.define) || (card.value?.event_kind||'')!==eventKind.value)

/** 串行化提交，预检或确认失败时保留已有材料和当前修订。 */
async function act(fn) {
  if (busy.value) return
  busy.value=true
  try { await fn() } catch(e) { emit('error',e) } finally { busy.value=false }
}
/** 读取账号自己的核对池，可以恢复之前未确认的字段。 */
async function pool(more=false) {
  const off=more?list.value.length:0
  const rows=(await api('reviews/?limit=30&offset='+off)).items
  list.value=more?[...list.value,...rows]:rows
  hasMore.value=rows.length===30
}
/** 按版本读取详情。将选中的版本信息与表格绑定，补交时校验基线。 */
async function read(d) {
  detail.value=props.demo ? d : await api('datasets/'+d.dataset_id+'/?version_id='+d.version_id)
  page.value='detail'
}
/** 不复用上次的预检凭据。所有变更均需重新预检后才能提交。 */
function reset(d=null) {
  base.value=d
  reviews.value=[]
  chips.value=[]
  before.value=null
  table.value=null
  registry.value=null
  sheet.value=''
  allow.value=false
  page.value='import'
}
/** 将接口结果投影为可编辑字段副本，用 revision 防止跨标签页误确认。 */
function review(value) {
  card.value={...value,rows:value.rows.map(r=>({...r,input:r.target || '',answer:'',define:false}))}
  eventKind.value=value.event_kind || ''
  page.value='review'
}
/** 分别上传性状字典和表格。默认走本地识别，外发列名必须明确选择。 */
async function recognize() {
  const body={file_id:await upload(table.value),use_llm:allow.value}
  if(registry.value) body.registry_id=await upload(registry.value)
  if(sheet.value.trim()) body.sheet=sheet.value.trim()
  review(await api('reviews/','POST',body))
  table.value=null
  allow.value=false
  await pool()
}
/** 只发送改变过的标准键和用户明确填写的释义；保存后需要核对新版本再确认。 */
async function update() {
  const edits=Object.create(null),answers=Object.create(null),definitions=Object.create(null)
  for(const r of card.value.rows) {
    if(r.input!==(r.target||'')) edits[r.column]=r.input.trim()
    if(r.answer.trim()) answers[r.column]=r.answer.trim()
    if(r.define) definitions[r.input]={unit:r.unit,protocol:r.protocol}
  }
  if(Object.keys(answers).length && !confirm('将填写的字段释义提交给 LLM 继续识别？')) return
  review(await api('reviews/'+card.value.review_id+'/','PATCH',{revision:card.value.revision,edits,answers,definitions,event_kind:eventKind.value}))
  await pool()
}
/** 确认单张表后回到本次批次，继续添加其他表或芯片。 */
async function include() {
  let c=card.value
  if(c.status!=='CONFIRMED') c=await api('reviews/'+c.review_id+'/confirm/','POST',{revision:c.revision})
  if(!reviews.value.some(r=>r.id===c.review_id)) reviews.value.push({id:c.review_id,kind:'tables',name:'表格 · '+c.review_id.slice(0,8)+' · '+c.rows.length+' 列'})
  page.value='import'
  await pool()
}
/** 每对 PED/MAP 使用独立编号，避免删除中间一组时表单控件复用到相邻文件。 */
function addChip() {
  chips.value.push({kind:'genotypes',uid:crypto.randomUUID(),name:'芯片组'})
}
/** 预检时固定文件引用。发布时复用同一批材料和请求键，避免重复点击产生新档案。 */
async function preflight() {
  const payload={reviews:reviews.value.map(r=>r.id),genotypes:[],mappings:{},replacements:{}}
  for(const entry of staged.value) {
    if(entry.kind==='genotypes') {
      if(!entry.ped || !entry.map) throw new Error('请选择配套的 PED 和 MAP 文件')
      entry.id=entry.pedId ||= await upload(entry.ped)
      entry.mapId ||= await upload(entry.map)
      const g={ped:entry.id,map_file:entry.mapId}
      if(entry.assembly) g.assembly=entry.assembly
      if(entry.group) g.dataset=entry.group
      payload.genotypes.push(g)
    }
    if(entry.mapping) payload.mappings[entry.id]=await upload(entry.mapping)
    if(entry.replace) payload.replacements[entry.id]=entry.replace
  }
  if(base.value) payload.base_version=base.value.version_id
  const report=await api('datasets/preflight/','POST',base.value?{...payload,dataset_id:base.value.dataset_id}:payload)
  before.value=report
  receipt.value={...payload,preflight_id:report.preflight_id,idempotency_key:crypto.randomUUID()}
  page.value='preflight'
}
/** 区分新建与发布补件版本，后端会再次核验预检摘要。 */
async function publish() {
  const path=base.value?'datasets/'+base.value.dataset_id+'/versions/':'datasets/'
  detail.value=await api(path,'POST',receipt.value)
  page.value='detail'
  emit('refresh')
}
/** 导入完成后刷新个人档案列表并直接展示该版本，不把示例来源应用到手工上传。 */
function imported(data) {
  document.querySelector('.page')?.scrollTo({top:0})
  detail.value=data
  page.value='detail'
  emit('refresh')
}
/** 核对历史也可以独立进入，不会直接发布档案。 */
async function history(c) {
  if(page.value==='list') reset()
  review(await api('reviews/'+c.review_id+'/'))
}
onMounted(()=>{if(!props.demo) act(()=>pool())})
</script>
<template>
  <div class="content stack">
    <div class="row between wrap">
      <h1>{{ {list:demo?'示例数据':'我的档案', import:base?'补交材料':'导入数据', review:'核对字段映射',preflight:'导入预检',detail:'档案详情'}[page] }}</h1>
      <button v-if="page==='list'" :disabled="busy" class="primary" @click="demo?emit('login'):reset()"><Plus/>导入数据</button>
      <button v-else class="soft" :disabled="busy" @click="page=['review','preflight'].includes(page)?'import':'list'"><ArrowLeft/>返回</button>
    </div>
    <div v-if="busy" role="status" class="notice">正在处理，请稍候…</div>
    <template v-if="page==='list'">
      <div class="tabs row wrap" v-if="!demo">
        <button :class="{on:tab==='data'}" @click="tab='data'">档案版本</button>
        <button :class="{on:tab==='samples'}" @click="tab='samples'">示例数据</button>
        <button :class="{on:tab==='reviews'}" @click="tab='reviews'">字段核对记录</button>
      </div>
      <Samples v-if="tab==='samples'" :demo="demo" :datasets="datasets" @imported="imported" @login="emit('login')" @bind="d=>emit('bind',d)" />
      <template v-else-if="tab==='data'">
        <div v-if="!datasets.length" class="empty">暂无个人档案。<button class="text" @click="tab='samples'">使用内置示例开始</button></div>
        <button :disabled="busy" v-for="d in datasets" class="list-item row" @click="act(()=>read(d))">
          <span class="tile"><Database/></span><span class="grow"><span v-if="d.sample_id">示例 · {{sampleTitle(d.sample_id)}}　</span>{{d.dataset_id}} · {{d.version_id}}<small>{{d.created?new Date(d.created).toLocaleString():d.title}}</small></span><ArrowUpRight/>
        </button>
      </template>
      <template v-else>
        <p v-if="!list.length">没有未过期的核对记录。</p>
        <button :disabled="busy" class="list-item row" v-for="r in list" @click="act(()=>history(r))"><FileSpreadsheet/>{{r.review_id.slice(0,8)}} · {{r.columns}} 列<span class="spacer"></span>{{labels[r.status]}}</button>
        <button v-if="hasMore" :disabled="busy" class="soft" @click="act(()=>pool(true))">加载更多</button>
      </template>
    </template>
    <template v-if="page==='import'">
      <p v-if="base">基于 {{base.dataset_id}} / {{base.version_id}}。旧版本仍可查看。</p>
      <section class="box stack">
        <h3>表型与系谱文件</h3>
        <div class="grid">
          <label>数据表格<input type="file" accept=".csv,.xls,.xlsx" @change="table=$event.target.files[0]"></label>
          <label>性状字典（可选）<input type="file" accept=".json" @change="registry=$event.target.files[0]"><small v-if="registry">已选 {{registry.name}} <button class="text" @click.prevent="registry=null">清除</button></small></label>
        </div>
        <label>Excel 工作表（可选）<input placeholder="工作表名称" v-model="sheet"></label>
        <label class="check"><input type="checkbox" v-model="allow">允许 LLM 读取表头并辅助识别</label>
        <button class="soft" :disabled="!table || busy" @click="act(recognize)"><Upload/>上传并核对字段</button>
        <details v-if="list.length"><summary>继续之前的核对记录</summary><button :disabled="busy" class="text" v-for="r in list" @click="act(()=>history(r))">{{r.review_id.slice(0,8)}} · {{r.columns}} 列 · {{labels[r.status]}}</button><button v-if="hasMore" :disabled="busy" @click="act(()=>pool(true))">更多</button></details>
      </section>
      <h3>本批材料 · {{staged.length}} 份</h3>
      <section class="box stack" v-for="item in staged" :key="item.uid||item.id">
        <div class="row between"><b>{{item.name}}</b><button class="icon" aria-label="移除" @click="reviews=reviews.filter(v=>v!==item);chips=chips.filter(v=>v!==item)"><X/></button></div>
        <div class="grid" v-if="item.kind==='genotypes'">
          <label>PED<input type="file" accept=".ped" @change="item.ped=$event.target.files[0];item.pedId=''"><small v-if="item.ped">已选 {{item.ped.name}}</small></label>
          <label>MAP<input type="file" accept=".map" @change="item.map=$event.target.files[0];item.mapId=''"><small v-if="item.map">已选 {{item.map.name}}</small></label>
          <label>参考组装版本<input v-model.trim="item.assembly" placeholder="例如 SIMULATED-v1"></label>
          <label>芯片组名（可选）<input v-model.trim="item.group"></label>
        </div>
        <label v-if="base">替换原件<select v-model="item.replace"><option :value="undefined">作为新增材料</option><option v-for="s in base.sources.filter(s=>s.kind===item.kind)" :value="s.source_id">第 {{s.number}} 份 · {{s.source_id.slice(0,8)}}</option></select></label>
        <label>编号对照表（可选）<input type="file" accept=".csv" @change="item.mapping=$event.target.files[0]"><small v-if="item.mapping">已选 {{item.mapping.name}} <button class="text" @click.prevent="item.mapping=null">清除</button></small></label>
      </section>
      <div class="row wrap"><button class="soft" @click="addChip"><Plus/>添加芯片组</button>
        <button class="primary" :disabled="busy || !staged.length || !!table" @click="act(preflight)">预检本批材料</button></div>
    </template>
    <template v-if="page==='review'">
      <p>第 {{card.revision}} 版 · {{labels[card.status]}}　标准键可手动修改，填入 ignore 表示忽略。</p>
      <p v-for="issue in card.issues" class="notice">{{issue}}</p>
      <fieldset class="stack" :disabled="busy||card.status==='CONFIRMED'">
        <label>事件类别<select v-model="eventKind"><option value="">无</option><option v-for="(name,k) in {mating:'配种',health:'健康',status:'状态',farrowing:'分娩',inspection:'检查'}" :value="k">{{name}}</option></select></label>
        <div class="box stack" v-for="r in card.rows" :key="r.column">
          <div class="row wrap between"><b>{{r.column}}</b><span>{{r.label}} {{r.unit}}</span></div>
          <p v-if="r.question" class="warning">{{r.question}}</p>
          <div class="grid"><label>标准键<input v-model.trim="r.input" placeholder="标准键或 ignore"></label>
            <label>向模型解释（可选）<input v-model="r.answer" placeholder="解释这一列的含义"></label></div>
          <label class="check"><input type="checkbox" v-model="r.define">补充已登记性状的单位及测定口径</label>
          <div v-if="r.define" class="grid"><input v-model="r.unit" placeholder="单位"><input v-model="r.protocol" placeholder="测定口径"></div>
        </div>
      </fieldset>
      <div class="row wrap"><button class="soft" v-if="card.status!=='CONFIRMED'" :disabled="busy || !changed" @click="act(update)">保存修改并复核</button>
        <button class="primary" :disabled="busy || changed || (!card.can_confirm && card.status!=='CONFIRMED')" @click="act(include)"><Check/>{{card.status==='CONFIRMED'?'加入本批材料':'确认字段并加入本批'}}</button></div>
    </template>
    <template v-if="page==='preflight'">
      <p>个体数量变化 {{before.animal_delta}} 头，请核对质量和来源后发布。</p>
      <Details :value="before" caption="预检明细及质量问题"/>
      <p class="notice" v-for="issue in before.issues">{{issue}}</p>
      <button class="primary" :disabled="busy" @click="act(publish)">确认并发布档案</button>
    </template>
    <template v-if="page==='detail'">
      <h3>{{detail.dataset_id}} / {{detail.version_id}}</h3>
      <p v-if="detail.sample" class="notice">合成示例 · {{sampleTitle(detail.sample.id)}}。起草方案时会填入配套参数，新建关联对话后可发送 /plan 核对。</p>
      <Details :value="detail" caption="性状、质量与来源明细"/>
      <div class="row wrap"><button class="primary" @click="emit('bind',detail)">新建关联对话</button>
        <button v-if="!demo" class="soft" @click="emit('plan',detail)">{{detail.sample?'使用示例方案':'起草方案'}}</button>
        <button v-if="!demo" class="soft" @click="reset(detail)"><RotateCw/>补交新版本</button></div>
    </template>
  </div>
</template>
