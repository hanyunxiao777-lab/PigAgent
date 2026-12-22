<script setup>
import { nextTick, onMounted, onUnmounted, ref, computed } from 'vue'
import { Plus, ArrowLeft, ArrowUpRight, Download, FileText, ListChecks, RefreshCw, CircleStop } from '@lucide/vue'
import { api, subscribe, labels, modes, goals, steps, active, objectText, download } from '../api'
import PcaPlot from '../components/PcaPlot.vue'
import { examplePlot, sampleTitle } from '../data'
import Details from '../components/Details.vue'
import PolicyCenter from '../components/PolicyCenter.vue'
import { watch } from 'vue'

const props=defineProps({ demo:Boolean, target:Object, datasets:Array, catalog:Array })
const emit=defineEmits(['error','login','discuss','import'])
const tab=ref('runs'), view=ref('list'), rows=ref([]), card=ref(null), busy=ref(false), more=ref(false)
const dataset=ref(null), mode=ref('recommended'), goal=ref('pca'), grant=ref(false), settings=ref('{}')
const policy=ref(null)
function selectPolicy(value){policy.value=value;preflight.value=null;grant.value=false}
watch([dataset, mode, goal, view],()=>selectPolicy(null))
const patch=ref('{}'), newer=ref(''), report=ref(null), node=ref(''), offline=ref(false)
const preset=ref(null), preflight=ref(null)
const hasSupplement=computed(()=>props.datasets.some(d=>d.dataset_id===card.value?.dataset_id &&
  d.version_id===card.value?.version_id && ['02_sows','10_full_chain','partial'].includes(d.sample_id)))
const demoJob={run_id:'示例 · PCA 预览',dataset_id:'生长测定',version_id:'V001',status:'SUCCEEDED'}
const running=computed(()=>active.includes(card.value?.status))
const reviewed=ref(null)
const center=ref(null)
/** @type {import('vue').Ref<{runId:string,items:import('../protocol').RunEvent[],after:number}|null>} */
const timeline=ref(null)
async function loadTimeline(){
  const id=card.value.run_id
  const previous=timeline.value?.runId===id ? timeline.value : {runId:id,items:[],after:0}
  const page=await api('runs/'+id+'/timeline/?after='+previous.after)
  if(card.value?.run_id===id){
    timeline.value={runId:id,items:[...previous.items,...page.items],after:page.next_after}
  }
}
const objective=ref('correlation'), remembered=ref('')
const metricNames={correlation:'相关系数',mae:'MAE',rmse:'RMSE'}
const metricText=n=>n==null?'不可用':Number(n).toPrecision(5)
async function startTrials(){
  const draft=await api('runs/'+center.value.run_id+'/trials/','POST',{
    evidence_id:center.value.id,objective:objective.value
  })
  await openPlan(draft.plan_id)
}
async function rememberCase(){
  const id=center.value.run_id
  const row=await api('runs/'+id+'/remember/','POST',{})
  if(center.value?.run_id===id) remembered.value=row.id
}
const lineageLabels={direct:'本次直接验证',refit:'同方案扩群重训',same_protocol:'同方案 · 训练群未变',unvalidated:'未匹配验证证据'}
async function loadEvidence(){
  const id=card.value.run_id
  const result=await api('runs/'+id+'/evidence/')
  if(card.value?.run_id===id){
    center.value=result
    objective.value=result.preferred_metric || result.trial?.objective || 'correlation'
  }
}
async function useStrategy(item){
  const data=await api('runs/'+center.value.run_id+'/strategy/','POST',{
    evidence_id:center.value.id,strategy_id:item.id
  })
  await openPlan(data.plan_id)
}
const decision=computed(()=>reviewed.value?.run_id===card.value?.run_id && reviewed.value
  ? reviewed.value : card.value?.facts?.execution_report)
const levels={ok:'通过',warning:'警告',partial:'部分可用',blocked:'受阻'}
async function reviewExecution(){
  const id=card.value.run_id
  const data=await api('runs/'+id+'/review/','POST',{})
  if(card.value?.run_id===id) reviewed.value=data
}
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
  center.value=null
  timeline.value=null
  remembered.value=''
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
  if(policy.value) options.policy=policy.value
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
      <PolicyCenter v-if="dataset && mode!=='auto' && !demo" :key="[dataset.dataset_id,mode,goal].join(':')"
        :dataset="dataset.dataset_id" :goal="mode==='manual'?'manual':goal" @select="selectPolicy"/>
      <p v-if="policy" class="notice">已选策略 {{policy.id}} v{{policy.version}}
        <button type="button" class="text" @click="selectPolicy(null)">移除</button></p>
      <label>步骤参数（JSON）<textarea class="codebox" v-model="settings"></textarea></label>
      <button v-if="!preset" type="button" class="text" @click="settings=JSON.stringify({preview:true,cohorts:{},qc:{population:'all'},pca:{n_components:2}},null,2);goal='pca';grant=false;preflight=null">填入质控 + PCA 示例</button>
      <button type="button" class="soft" :disabled="busy" @click="act(()=>draft(true))">检查工作流与缺件</button>
      <section class="stack" v-if="preflight?.workflows">
        <Details v-if="preflight.business_policy" :value="preflight.business_policy" caption="查看策略与生效阈值"/>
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
        <p v-if="view==='run' && card.facts.business_policy">执行策略 {{card.facts.business_policy.id}} v{{card.facts.business_policy.version}}</p>
        <div class="row wrap"><span v-for="flow in card.facts.workflows" :key="flow.id" class="pill">{{flow.title}} · {{flow.steps.length}} 步</span></div>
        <template v-if="view==='plan'">
          <div v-if="card.facts.business_policy" class="notice">
            {{card.facts.business_policy.scope.farm}} / {{card.facts.business_policy.scope.line}}
            · {{card.facts.business_policy.id}} v{{card.facts.business_policy.version}}
            <pre>{{JSON.stringify(card.facts.business_policy.effective,null,2)}}</pre>
          </div>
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
          <section v-if="decision && !running" class="result-box">
            <h3>{{decision.preview?'预览演练':'运行结果'}} · 决策报告</h3>
            <button class="soft" :disabled="busy" @click="act(loadTimeline)">读取运行审计事件</button>
            <details v-if="timeline?.runId===card.run_id">
              <summary>运行事件 · {{timeline.items.length}} 条</summary>
              <div v-for="item in timeline.items" :key="item.event_id">
                <small>{{new Date(item.occurred_at*1000).toLocaleString()}} · {{item.sequence}}</small>
                {{labels[item.status] || item.status}}
              </div>
            </details>
            <Details v-if="decision.governance" :value="decision.governance" caption="计算预算、执行次数及超限记录"/>
            <p>需复核 {{decision.review_steps.length}} 项 · 已复用 {{Object.values(decision.steps).filter(s=>s.reused).length}} 项</p>
            <div class="row wrap">
              <button class="soft" :disabled="busy" @click="act(reviewExecution)">用模型复核摘要</button>
              <button class="soft" :disabled="busy" @click="act(loadEvidence)">核验证据与调整方案</button>
              <button class="soft" @click="download(card.run_id+'-review',decision)"><Download/>下载报告</button>
            </div>
            <template v-if="center?.run_id===card.run_id">
              <h4>证据中心 · {{center.dataset}} / {{center.version}}</h4>
              <div v-if="center.memory_enabled && card.status==='SUCCEEDED'" class="row wrap">
                <button class="soft" :disabled="busy || !!remembered" @click="act(rememberCase)">保存为{{center.preview?'预览':'正式'}}案例</button>
                <small v-if="remembered">已保存，可在会话中用 /memory list 查看</small>
              </div>
              <template v-if="center.trial?.rows">
                <h4>模型择优 · {{metricNames[center.trial.objective]}}</h4>
                <p>验证目标 · {{center.trial.target}}</p>
                <p>共同验证集 {{center.trial.common}} 头 · {{center.trial.winner?'推荐 '+stepName(center.trial.winner):'暂无唯一推荐'}}</p>
                <p v-for="warning in center.trial.warnings" :key="warning">{{warning}}</p>
                <div v-for="row in center.trial.rows" :key="row.step" class="notice">
                  <b>{{row.model}} · {{stepName(row.step)}} {{row.eligible?'':'· 未达标'}}</b>
                  <p>相关系数 {{metricText(row.metrics.correlation)}} · MAE {{metricText(row.metrics.mae)}} · RMSE {{metricText(row.metrics.rmse)}} {{center.trial.unit}}</p>
                  <small>覆盖率 {{(row.metrics.coverage*100).toFixed(1)}}% · {{row.compute_ms==null?'复用或未计时':row.compute_ms+' ms'}}</small>
                  <p v-if="row.sensitivity">删除部分验证观测后的相关范围 {{row.sensitivity.map(metricText).join(' 至 ')}}</p>
                  <Details :value="row.parameters" caption="候选参数"/>
                </div>
              </template>
                <div v-if="center.trial?.additional?.length">
                  <p v-if="center.trial.holdout">仅限演练。将留出 {{center.trial.holdout}} 头，以表型相对训练群均值的偏差为目标，不能替代家系或时间外验证。</p>
                  <p>共用同一验证集，追加 {{center.trial.additional.length}} 个候选。确认后按可用并发名额运行。</p>
                  <label>主指标<select v-model="objective"><option v-for="(label,key) in metricNames" :key="key" :value="key">{{label}}</option></select></label>
                  <button class="soft" :disabled="busy || !!newer || patch.trim()!=='{}'" @click="act(startTrials)">生成并行试算草案</button>
                </div>
              <p>方案第 {{center.revision}} 版 · {{center.confirmation==='authorized'?'已预授权':'已确认'}}</p>
              <small v-if="center.parent">上次运行 {{center.parent}}</small>
              <button v-if="center.parent" class="soft" :disabled="busy" @click="act(()=>openRun(center.parent))">查看上次运行</button>
              <p v-if="center.strategy">采用方案 · {{center.strategy.title}}</p>
              <details v-for="(m,k) in center.lineage" :key="k">
                <summary>{{m.trait}} · {{m.model}} · {{lineageLabels[m.status]}}</summary>
                <p>{{stepName(k)}} · 训练 {{m.training}} 头 · {{m.pca?'使用 PCA':'未使用 PCA'}}</p>
                <p v-for="link in m.links" :key="link.step">验证来源 {{link.step}} · 新增 {{link.added}} 头。原验证成绩不代表重训模型的直接表现。</p>
                <Details :value="m" caption="模型运行与验证依据"/>
              </details>
              <div v-for="item in center.strategies" :key="item.id" class="notice">
                <strong>{{item.title}}</strong>
                <p>{{item.reason}}</p><p>{{item.risk}}</p>
                <p>涉及 {{item.affected.map(stepName).join('、')}}</p>
                <Details :value="item.patch" caption="查看建议参数"/>
                <button v-if="Object.keys(item.patch).length" class="soft"
                  :disabled="busy || !!newer || patch.trim()!=='{}'" @click="act(()=>useStrategy(item))">生成待确认草案</button>
              </div>
              <Details :value="center.nodes" caption="逐步查看参数摘要、依赖与产物"/>
              <button class="soft" @click="download(card.run_id+'-evidence',center)">下载证据清单</button>
            </template>
            <template v-if="decision.interpretation">
              <p>{{decision.interpretation.summary}}</p>
              <small>{{decision.interpretation.source==='verified_metrics'?'指标汇总':'模型解读'}} · {{decision.interpretation.evidence.map(stepName).join('、')}}</small>
            </template>
            <p v-else-if="decision.trace">模型解读未通过校验，请以步骤报告为准。</p>
            <div v-for="(event,i) in decision.consistency_events" :key="i" class="notice">
              <strong>{{stepName(event.step)}} · {{event.action==='recompute'?'已触发重算':'复核仍有矛盾，已阻断'}}</strong>
              <p>{{event.code}} · {{event.message}}</p>
              <p>上游 {{Object.keys(event.sources).map(stepName).join('、')}} · 影响 {{event.affected.map(stepName).join('、')}}</p>
              <Details :value="event" caption="查看溯源摘要"/>
            </div>
            <div v-if="decision.amendment?.roots.length" class="notice">
              <p>建议复核 {{decision.amendment.roots.map(stepName).join('、')}}</p>
              <p>可能影响 {{decision.amendment.affected.map(stepName).join('、')}}</p>
              <div v-for="(fields,k) in decision.amendment.missing" :key="k">{{stepName(k)}} 待补 {{fields.join('、')}}</div>
              <button v-if="decision.amendment.patch.replacements && !newer" class="soft"
                :disabled="busy || patch.trim()!=='{}'" @click="patch=JSON.stringify(decision.amendment.patch,null,2)">
                将示例补件填入下方修订草案
              </button>
            </div>
            <details v-for="(item,key) in decision.steps" :key="key">
              <summary>{{stepName(key)}} · {{levels[item.verdict]}} {{item.reused?'· 复用':''}}</summary>
              <p>{{item.note}}</p>
              <p v-if="item.conclusion">{{item.conclusion}}</p>
              <Details :value="item.metrics" caption="查看核验指标"/>
            </details>
            <small v-for="ref in decision.references" :key="ref.source+ref.section">{{ref.source}} · {{ref.section}} </small>
          </section>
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
