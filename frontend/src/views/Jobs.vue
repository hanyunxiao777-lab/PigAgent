<script setup>
import { nextTick, onMounted, onUnmounted, ref, computed } from 'vue'
import { Plus, ArrowLeft, ArrowUpRight, Download, FileText, ListChecks, RefreshCw, CircleStop } from '@lucide/vue'
import { api, subscribe, labels, modes, goals, steps, active, objectText, download } from '../api'
import PcaPlot from '../components/PcaPlot.vue'
import { examplePlot, sampleTitle } from '../data'
import Details from '../components/Details.vue'

const props=defineProps({ demo:Boolean, target:Object, datasets:Array, catalog:Array })
const emit=defineEmits(['error','login','discuss','import'])
const tab=ref('runs'), view=ref('list'), rows=ref([]), card=ref(null), busy=ref(false), more=ref(false)
const dataset=ref(null), mode=ref('recommended'), goal=ref('pca'), grant=ref(false), settings=ref('{}')
const patch=ref('{}'), newer=ref(''), report=ref(null), node=ref(''), offline=ref(false)
const preset=ref(null), preflight=ref(null)
const hasSupplement=computed(()=>props.datasets.some(d=>d.dataset_id===card.value?.dataset_id &&
  d.version_id===card.value?.version_id && ['02_sows','10_full_chain','partial'].includes(d.sample_id)))
const demoJob={run_id:'示例 · PCA 预览',dataset_id:'生长测定',version_id:'V001',status:'SUCCEEDED'}
const running=computed(()=>active.includes(card.value?.status))
const newerVersions=computed(()=>props.datasets.filter(d=>d.dataset_id===card.value?.dataset_id && Number(d.version_id.slice(1))>Number(card.value.version_id.slice(1))))
let stream=null, retry, disposed=false
/** 多芯片转换步骤带有组号，保留编号以便与报告对应。 */
function stepName(key) {
  const group=/^convert_(\d+)$/.exec(key)
  return group ? steps.convert+' · 第 '+group[1]+' 组' : steps[key] || key
}
/** 切换列表、打开其他运行或离开组件时关闭 SSE，不停止后台任务。 */
function disconnect() { stream?.close();stream=null;clearTimeout(retry);offline.value=false }
/** 同一面板内只允许一个修改请求，防止重复确认或提交补丁。 */
async function act(fn) {
  if(busy.value) return
  busy.value=true
  try { await fn() } catch(e) {emit('error',e)} finally {busy.value=false}
}
/** 按类型分页，不把已确认的历史方案当作新运行。 */
async function listing(kind=tab.value,append=false) {
  disconnect()
  view.value='list'
  tab.value=kind
  if(props.demo){rows.value=[demoJob];return}
  if(!append) rows.value=[]
  const data=await api(kind+'/?limit=30&offset='+rows.value.length)
  rows.value.push(...data.items)
  more.value=data.items.length===30
}
/** 使用单调递增的运行版本丢弃迟到事件。终态自动停订，断线时检查最新快照。 */
function watchRun(id) {
  if(disposed || !running.value) return
  stream=subscribe(id, next=>{
    if(disposed || card.value?.run_id!==id || view.value!=='run') return
    offline.value=false
    if(next.version>=card.value.version) card.value=next
    if(!running.value) disconnect()
  }, ()=>{
    disconnect()
    if(disposed || view.value!=='run' || card.value.run_id!==id) return
    reconnect(id)
  })
}
/** 断网时重复尝试只读快照。重连不重置用户已展开的报告，也不重发写操作。 */
function reconnect(id) {
  if(disposed || view.value!=='run' || card.value?.run_id!==id || !running.value) return
  offline.value=true
  retry=setTimeout(async()=>{
    try {
      const latest=await api('runs/'+id+'/')
      if(disposed || !offline.value || card.value?.run_id!==id) return
      if(latest.version>=card.value.version) card.value=latest
      offline.value=false
      watchRun(id)
    } catch(e) {
      if(!e.status || e.status>=500) reconnect(id)
      else {offline.value=false;emit('error',e)}
    }
  },3000)
}
/** 先取快照再订阅。页面刷新后仍可从后端重新定位同一个运行。 */
async function openRun(id) {
  const latest=await api('runs/'+id+'/')
  disconnect()
  if(disposed) return
  card.value=latest;view.value='run'
  patch.value='{}';newer.value='';report.value=null
  watchRun(id)
}
/** 核对修订号、实际参数和缺项，再允许用户确认具体修订。 */
async function openPlan(id) {
  disconnect()
  card.value=await api('plans/'+id+'/')
  patch.value='{}'
  view.value='plan'
}
/** 初始化可修改的结构化请求。预览默认为真，自动授权限于预览。 */
function prepare(d) {
  if(props.demo) {emit('login');return}
  if(!d) {emit('import');return}
  dataset.value=props.datasets.find(x=>x.dataset_id===d.dataset_id && x.version_id===d.version_id)||d
  preflight.value=null
  preset.value=d.sample || null
  mode.value=preset.value?'manual':'recommended'
  settings.value=preset.value?JSON.stringify(preset.value.settings,null,2):'{}'
  grant.value=false
  view.value='draft'
}
/** 切换档案时清空示例特有的分群和名额，防止套到个人数据上。 */
function changeDataset() {
  preset.value=null
  preflight.value=null
  settings.value='{}'
  grant.value=false
}
/** 补件必须来自当前运行对应的原版示例，显式填入后仍需生成并核对新修订。 */
async function fillSupplement() {
  const {dataset_id,version_id}=card.value
  const detail=await api('datasets/'+dataset_id+'/?version_id='+version_id)
  if(detail.sample?.supplement) patch.value=JSON.stringify(detail.sample.supplement,null,2)
}
/** 绑定服务端档案号和版本，不传入用户可自定义的文件路径。 */
async function draft(checkOnly=false) {
  const {dataset_id,version_id}=dataset.value
  const options={preview:true,...objectText(settings.value)}
  if(mode.value!=='manual') options.goal=goal.value
  const body={dataset_id,version_id,mode:mode.value,settings:options}
  if(checkOnly){
    if(mode.value==='auto') options.preview=true
    const query=JSON.stringify(body)
    preflight.value={query}
    const result=await api('plans/preflight/','POST',body)
    // 用户修改选择后只显示最新表单的检查结果。
    if(view.value==='draft' && query===preflight.value?.query) preflight.value=result
    return
  }
  if(mode.value==='auto'){
    if(!grant.value) throw new Error('请确认本次自动分析授权')
    options.preview=true
    body.authorization={dataset_id,version_id,preview:true,goal:goal.value}
  }
  const result=await api('plans/','POST',body)
  grant.value=false
  if(result.run_id) await openRun(result.run_id)
  else await openPlan(result.plan_id)
}
/** 每次修改生成新修订。补件只能选当前账号同一档案的更新版本。 */
async function revise() {
  const cur=card.value
  const body={patch:objectText(patch.value)}
  if(view.value==='run' && newer.value) body.version_id=newer.value
  const result=view.value==='run' ? await api('runs/'+cur.run_id+'/resume/','POST',body)
    : await api('plans/'+cur.plan_id+'/','PATCH',body)
  await openPlan(result.plan_id)
}
/** 确认始终提交空对象，重复请求由后端返回相同的运行号。 */
async function confirmPlan() {
  const result=await api('plans/'+card.value.plan_id+'/confirm/','POST')
  await openRun(result.run_id)
}
/** 分支控制带上看到的运行版本，防止与调度器领取步骤发生竞争。 */
async function changeBranch(step,action) {
  const {run_id,version}=card.value
  if(action==='defer' && !confirm('本次跳过该分支及其依赖项，其他分支继续。运行结束后可修订续跑。')) return
  const result=await api('runs/'+run_id+'/branch/','POST',{step,action,version})
  if(view.value!=='run'||card.value?.run_id!==run_id) return
  if(result.version>=card.value.version) card.value=result
  if(!running.value) disconnect()
}
/** 用户明确点击停止后等待服务器撤销发布资格。 */
async function stop() {
  if(!confirm('停止本次运行？已交付结果将保留。')) return
  const id=card.value.run_id
  await api('runs/'+id+'/cancel/','POST')
  await openRun(id)
}
/** 只按实际步骤键读取已发布的报告。支持部分交付与带报告的受阻步骤。 */
async function readReport(name) {
  report.value=await api('runs/'+card.value.run_id+'/results/'+encodeURIComponent(name)+'/')
  node.value=name
  await nextTick()
  document.getElementById('report')?.scrollIntoView({behavior:'smooth'})
}
onMounted(()=>act(async()=>{
  const t=props.target
  if(t?.plan) return openPlan(t.plan)
  if(t?.run) return openRun(t.run)
  if(t?.draft) return prepare(t.draft)
  await listing()
}))
onUnmounted(()=>{disposed=true;disconnect()})
</script>
<template>
  <div class="content stack">
    <div class="row between wrap">
      <h1>{{ {list:'分析任务',plan:'核对方案',run:'运行详情',draft:'起草分析方案',example:'示例步骤'}[view] }}</h1>
      <button v-if="view==='list'" :disabled="busy" class="primary" @click="prepare(datasets[0])"><Plus/>起草方案</button>
      <button v-else class="soft" :disabled="busy" @click="act(()=>listing())"><ArrowLeft/>任务列表</button>
    </div>
    <p v-if="busy" class="notice">正在读取任务…</p>
    <template v-if="view==='list'">
      <div class="tabs row"><button :disabled="busy" :class="{on:tab==='runs'}" @click="act(()=>listing('runs'))">运行记录</button>
        <button :disabled="busy" v-if="!demo" :class="{on:tab==='plans'}" @click="act(()=>listing('plans'))">分析方案</button>
        <span class="spacer"></span><button class="icon" :disabled="busy" aria-label="刷新" @click="act(()=>listing())"><RefreshCw/></button>
      </div>
      <p v-if="!rows.length&&!busy" class="empty">还没有记录，可先绑定数据档案并起草方案。</p>
      <button :disabled="busy" v-for="r in rows" class="list-item row" @click="demo?view='example':act(()=>tab==='plans'?openPlan(r.plan_id):openRun(r.run_id))">
        <span class="tile"><ListChecks/></span><span class="grow">{{tab==='plans'?'方案 '+r.plan_id.slice(0,8)+' · 第 '+r.revision+' 版':r.run_id}}
          <small>{{r.dataset_id}} · {{r.version_id}}</small></span><span class="pill">{{labels[r.status]||r.status}}</span><ArrowUpRight/>
      </button>
      <button :disabled="busy" v-if="more" class="text" @click="act(()=>listing(tab,true))">加载更多</button>
    </template>
    <div v-else-if="view==='example'" class="box stack">
      <b>生长测定 · 群体结构分析</b><p>以下散点为合成示意，仅用于展示。</p>
      <PcaPlot :report="examplePlot"/>
      <div v-for="name in ['档案导入','分群','格式转换','基因型质控','主成分分析']" class="row"><FileText/>{{name}}</div>
      <button class="soft" @click="emit('login')">登录后创建任务</button>
    </div>
    <form v-else-if="view==='draft'" class="box stack" @submit.prevent="act(draft)" @input="grant=false;preflight=null">
      <p class="notice" v-if="preset">已填入「{{ sampleTitle(preset.id) }}」的预览参数，可修改后生成方案。</p>
      <label>档案及版本<select v-model="dataset" @change="changeDataset"><option v-for="d in datasets" :value="d">{{d.dataset_id}} · {{d.version_id}}</option></select></label>
      <label>分析模式<select v-model="mode"><option v-for="(v,k) in modes" :value="k">{{v}}</option></select></label>
      <label v-if="mode!=='manual'">目标<select v-model="goal"><option v-for="g in catalog" :value="g">{{goals[g]||g}}</option></select></label>
      <label>步骤参数（JSON）<textarea class="codebox" v-model="settings"></textarea></label>
      <button v-if="!preset" type="button" class="text" @click="settings=JSON.stringify({preview:true,cohorts:{},qc:{population:'all'},pca:{n_components:2}},null,2);goal='pca';grant=false;preflight=null">填入质控 + PCA 示例</button>
      <button type="button" class="soft" :disabled="busy" @click="act(()=>draft(true))">检查工作流与缺件</button>
      <section class="stack" v-if="preflight?.workflows">
        <div class="row wrap"><span class="pill" v-for="flow in preflight.workflows" :key="flow.id">{{flow.title}} · {{flow.steps.length}} 步</span></div>
        <p v-for="issue in preflight.blockers" :key="issue.step" class="notice">{{stepName(issue.step)}} · {{issue.message}}</p>
        <p v-for="(fields,k) in preflight.pending_rules" :key="k">{{stepName(k)}} 待确认 {{fields.join('、')}}</p>
        <details v-if="preflight.models"><summary>按档案初筛的模型</summary>
          <p v-for="(names,trait) in preflight.models" :key="trait">{{trait}} · {{names.join('、') || '暂无符合条件的模型'}}</p>
        </details>
        <small>预检不会创建方案或启动计算。最终可用样本和模型效果以计算结果为准。</small>
      </section>
      <label class="check" v-if="mode==='auto'"><input type="checkbox" v-model="grant" @input.stop>允许按本次指定版本和目标直接运行预览分析</label>
      <button class="primary" :disabled="busy || (mode==='auto'&&!grant)">{{mode==='auto'?'授权并运行':'生成待确认方案'}}</button>
    </form>
    <template v-else-if="card">
      <section class="box stack">
        <div class="row wrap"><b>{{view==='run'?card.run_id:'第 '+card.facts.revision+' 版方案'}}</b>
          <span class="pill">{{labels[card.status]||card.status}}</span>
          <span class="spacer"></span>
          <button class="text" @click="emit('discuss',card.plan_id)">新建关联对话<ArrowUpRight/></button>
        </div>
        <p>{{card.dataset_id}} / {{card.version_id}} · {{card.facts.preview?'预览':'正式分析申请'}}</p>
        <div class="row wrap"><span v-for="flow in card.facts.workflows" :key="flow.id" class="pill">{{flow.title}} · {{flow.steps.length}} 步</span></div>
        <template v-if="view==='plan'">
          <p>需要计算 {{card.facts.compute?.length}} 项　可复用 {{card.facts.reuse?.length}} 项</p>
          <div class="row wrap"><span class="pill" v-for="s in card.facts.compute">{{stepName(s)}}</span></div>
          <p class="notice" v-if="card.facts.blocked?.length">受阻步骤 · {{card.facts.blocked.join('、')}}</p>
          <details open><summary>本次参数</summary><pre>{{JSON.stringify(card.settings,null,2)}}</pre></details>
          <Details :value="card.facts" caption="查看待补规则、复用与质量信息"/>
          <button :disabled="busy" v-if="card.run_id" class="primary" @click="act(()=>openRun(card.run_id))">查看运行</button>
          <button v-if="card.status==='AWAITING_CONFIRMATION'" class="primary" :disabled="busy" @click="act(confirmPlan)">确认运行当前方案</button>
        </template>
        <template v-else>
          <div class="row wrap"><span v-if="running" class="good">{{offline?'正在重新连接':'正在同步进度'}}</span>
            <button :disabled="busy" class="soft" @click="act(()=>openRun(card.run_id))"><RefreshCw/>刷新</button>
            <button v-if="running && card.status!=='CANCELLING'" class="soft danger" :disabled="busy" @click="act(stop)"><CircleStop/>停止运行</button></div>
          <p v-if="card.facts.goal_count">可查看 {{card.facts.delivered_count}} / {{card.facts.goal_count}} 项目标结果<span v-if="card.facts.review_required?.length">，其中 {{card.facts.review_required.length}} 项需复核</span></p>
          <p v-if="card.facts.paused?.length" class="notice">暂停分支会等待你的决定。可以继续原方案，或留待修订，让其他分支先完成。</p>
          <div v-for="d in card.facts.diagnostics" :key="d.step+d.code" class="notice">
            <b>{{stepName(d.step)}} · {{d.category==='technical'?'执行异常':d.category==='input'?'需要补件':'需要复核'}}</b>
            <p>{{d.message}}</p>
            <small v-if="d.evidence?.gap">目标 {{d.evidence.target}}，实际 {{d.evidence.actual}}，缺额 {{d.evidence.gap}} {{d.evidence.unit}}</small>
          </div>
          <div v-for="(s,k) in card.facts.steps" :key="k" class="step">
            <div class="row wrap"><b>{{stepName(k)}}</b><span class="pill">{{labels[s.status]||s.status}}</span>
              <span class="spacer"></span>
              <template v-if="running && card.status!=='CANCELLING'">
                <button v-if="['PENDING','READY'].includes(s.status)" class="text" :disabled="busy" @click="act(()=>changeBranch(k,'pause'))">暂停分支</button>
                <template v-if="s.status==='PAUSED'">
                  <button class="text" :disabled="busy" @click="act(()=>changeBranch(k,'continue'))">继续执行</button>
                  <button class="text" :disabled="busy" @click="act(()=>changeBranch(k,'defer'))">留待修订</button>
                </template>
              </template>
              <button v-if="s.status==='SUCCEEDED'||card.facts.delivered?.includes(k)" class="text" :disabled="busy" @click="act(()=>readReport(k))">查看报告</button></div>
            <p v-if="s.assessment">{{s.assessment.metric==='min_sample_retention'?'样本保留率':'最佳验证相关系数'}} {{s.assessment.actual?.toFixed(4) ?? '不可用'}} · 下限 {{s.assessment.limit}} · {{s.assessment.passed?'通过':'待复核'}}</p>
            <p v-if="s.business">业务状态 {{s.business.business_status}} · {{s.business.can_release?'可发布':'不可正式发布'}}</p>
          </div>
          <Details :value="card.facts" caption="完整进度与质量信息"/>
          <div v-if="report" id="report" class="stack"><b>{{stepName(node)}} · 报告</b>
            <Details :value="report" caption="展开报告正文"/><button class="soft" @click="download(card.run_id+'-'+node,report)"><Download/>下载 JSON</button>
          </div>
        </template>
      </section>
      <section v-if="(view==='plan' && card.status==='AWAITING_CONFIRMATION') || (view==='run' && !running)" class="box stack">
        <h3>{{view==='plan'?'调整方案':'补件续跑'}}</h3>
        <label v-if="view==='run'">补件版本<select v-model="newer"><option value="">沿用当前版本</option><option v-for="d in newerVersions" :value="d.version_id">{{d.version_id}}</option></select></label>
        <button v-if="view==='run' && hasSupplement && !newer" class="text" :disabled="busy" @click="act(fillSupplement)">填入示例补件规则</button>
        <label>参数补丁（JSON）<textarea v-model="patch" class="codebox"></textarea></label>
        <button class="soft" @click="act(revise)" :disabled="busy">生成新修订并复核</button>
      </section>
    </template>
  </div>
</template>
