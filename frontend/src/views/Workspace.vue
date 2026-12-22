<script setup>
import AgentTrace from '../components/AgentTrace.vue'
import { computed, nextTick, onMounted, onUnmounted, reactive, ref } from 'vue'
import { Plus, Database, BookOpen, ListChecks, Menu, PanelLeftClose, CircleHelp, ChevronDown,
  Search, X, ArrowUp, ArrowUpRight, Paperclip, Sparkles, SlidersHorizontal, Dna, ChartScatter,
  Sprout, ScanLine, HeartPulse, RefreshCw, MessageSquare, LogIn, Ellipsis, LoaderCircle, CircleStop, Activity } from '@lucide/vue'
import { api, active, goals, labels, modes, objectText } from '../api'
import { samples, exampleChats, exampleReply } from '../data'
import Modal from '../components/Modal.vue'
import Archive from './Archive.vue'
import Jobs from './Jobs.vue'
import Knowledge from './Knowledge.vue'
import Observability from './Observability.vue'

const props = defineProps({ user:Object, online:Boolean })
const emit = defineEmits(['account'])
const demo = !props.user
const nav = [
  { name:'archive',text:'数据档案',icon:Database },
  { name:'jobs',text:'分析任务',icon:ListChecks },
  { name:'knowledge',text:'知识库',icon:BookOpen },
  { name:'observability',text:'运行监控',icon:Activity }
]
const page = ref('chat'), mobile = ref(false), collapsed = ref(false), panel = ref('')
const notice = ref(''), chats = ref(demo ? exampleChats() : []), query = ref(''), searching = ref(false)
// 访客关联的是临时示例标签。登录账号的列表全部由后端返回。
const datasets = ref(demo ? samples.map(s=>({
  dataset_id:'示例 · '+s.title,version_id:'V001',sample_id:s.id
})) : []), catalog = ref(Object.keys(goals)), selected = ref('')
const mode = ref('recommended'), goal = ref('pca'), advanced = ref('{}'), authorized = ref(false)
const id = ref(''), busy = ref(false), more = ref(false), job = ref(null), archiveTab = ref(null)
const input = ref(), feed = ref(), threads = reactive({}), drafts = reactive({}), sending = reactive({})
const prompts = [
  [Dna,'基因型质控','检查芯片数据质量与缺失情况','请对本批次开展基因型质控，检查样本和位点的缺失情况。'],
  [ChartScatter,'群体结构分析','用 PCA 探索群体遗传差异','请对当前种猪群体进行主成分分析（PCA），并解释群体结构。'],
  [Sprout,'综合选育','评估育种值，辅助选留决策','请起草综合选育方案，列出评估育种值和选留前需要确认的条件。'],
  [HeartPulse,'核心群管理','统计存栏与后备更新需求','如何统计核心群存栏并计算后备更新需求？'],
  [ScanLine,'性状评估','梳理表型和芯片匹配情况','请检查本批次料重比评估需要的数据和参考群条件。'],
  [BookOpen,'育种知识问答','结合知识库查找育种依据','请结合知识库解释基因型填充的适用条件和局限。']
]
const group = ref(0)
const starter = computed(() => prompts.slice(group.value*3,group.value*3+3))
const current = computed(() => chats.value.find(c => c.id === id.value))
const turns = computed(() => threads[id.value] || [])
const title = computed(() => page.value === 'chat' ? current.value?.title || '新对话' : nav.find(n=>n.name===page.value)?.text)
const bound = computed(() => datasets.value.find(d=>key(d)===selected.value))
const writing = computed(() => !!sending[id.value])
const progress = reactive({})
const roleNames = {knowledge:'育种问答', quality:'质控', genomics:'基因分析', modeling:'模型筛选', breeding:'评估选配'}
const phases = {planning:'正在拆解需求', running:'执行专业检查', replan:'正在调整计划', aggregate:'正在汇总复核结果'}
const polls = new Set()
onUnmounted(()=>{ for(const timer of polls) clearInterval(timer); polls.clear() })
const text = computed({get:()=>drafts[id.value] || '',set:v=>{ drafts[id.value]=v }})
const available = computed(() => chats.value.filter(c=>c.title.toLowerCase().includes(query.value.trim().toLowerCase())))
const display = computed(() => props.user?.display_name || props.user?.username || '演示访客')
const day = new Date().setHours(0,0,0,0)
const groups = computed(() => [
  ['今天',available.value.filter(c=>c.updated>=day)],
  ['昨天',available.value.filter(c=>c.updated>=day-86400000 && c.updated<day)],
  ['更早',available.value.filter(c=>c.updated<day-86400000)]
])
let timer, route = 0
/** 导航只有在窄屏上才覆盖工作台。 */
function windowSmall() { return window.matchMedia('(max-width:840px)').matches }
/** 档案绑定必须携带版本，避免用户上传补件后悄然改变分析范围。 */
function key(d) { return d.dataset_id+' / '+d.version_id }
/** 将异步失败显示在当前工作台，保留未成功发送的输入。 */
function warn(error) {
  notice.value = error.message || String(error)
  clearTimeout(timer)
  timer = setTimeout(()=>{ notice.value='' },6000)
}
/** 目录按账号读取。初始访客使用单独的合成材料。 */
async function refreshData() {
  if (!demo) datasets.value = (await api('datasets/')).items.reverse()
}
/** 分页合并对话，按编号去重，保留仍在处理中的会话。 */
async function loadChats() {
  if (demo) return
  const {items} = await api('chats/?limit=50&offset='+chats.value.length)
  more.value = items.length === 50
  chats.value.push(...items.filter(c=>!chats.value.some(old=>old.id===c.id)))
}
/** 进入独立功能页时关闭移动导航，深链接目标会交给对应组件。 */
function navigate(name, target=null) {
  route++
  page.value=name
  job.value=target
  archiveTab.value=name==='archive' ? target : null
  mobile.value=false
  panel.value=''
  busy.value=false
}
/** 新对话在第一条消息发出时才写入数据库，减少空会话。 */
function start(data=null, plan=null) {
  navigate('chat')
  if (data && !datasets.value.some(d=>key(d)===key(data))) datasets.value.unshift(data)
  id.value=''
  selected.value=data ? key(data) : ''
  query.value=''
  searching.value=false
  drafts['']=''
  goal.value='pca'
  mode.value='recommended'
  advanced.value='{}'
  authorized.value=false
  // 从示例档案打开时沿用该版本的完整参数。用户可在发送前继续调整。
  if (data?.sample) {
    mode.value='manual'
    advanced.value=JSON.stringify(data.sample.settings,null,2)
    drafts['']='/plan'
  }
  if (plan) create({plan_id:plan,title:'方案讨论 · '+plan.slice(0,8)}).catch(warn)
  nextTick(()=>input.value?.focus())
}
/** 读取准确修订号。用户在请求期间切换会话时不覆盖新会话的内容。 */
async function openChat(c,older=false) {
  if (busy.value && !id.value) return
  navigate('chat')
  const visit = route
  id.value = c.id
  if (demo) { threads[c.id] = c.turns; scrollEnd(); return }
  if (sending[c.id]) { scrollEnd(); return }
  busy.value=true
  try {
    const offset=older ? turns.value.length : 0
    const history=await api('chats/'+c.id+'/messages/?limit=30&offset='+offset)
    if (visit!==route) return
    Object.assign(c, history.chat)
    threads[c.id] = older ? [...history.turns,...turns.value] : history.turns
    if (!older) scrollEnd()
  } catch (e) { if (visit===route) warn(e) }
  finally { if (visit===route) busy.value=false }
}
/** 创建时固定模式、材料和参数，已有对话的绑定不会被设置弹窗覆盖。 */
async function create(payload) {
  const visit=route
  busy.value=true
  try {
    const chat= demo ? {...payload,id:crypto.randomUUID(),updated:Date.now(),revision:0,turns:[]} : await api('chats/','POST',payload)
    chats.value.unshift(chat)
    threads[chat.id]=[]
    if (visit!==route) return null
    id.value=chat.id
    return chat
  } finally { if (visit===route) busy.value=false }
}
/** 每个对话独立持有发送中状态。迟到的响应只更新所属对话。 */
async function send() {
  const message=text.value.trim()
  if (!message || writing.value || busy.value || (id.value && !threads[id.value])) return
  let chat=current.value
  try {
    const payload={ text:message }
    if (!chat) {
      if (message.startsWith('/') && message!=='/plan' && !demo) throw new Error('请先打开已有方案的对话，或关联档案并使用 /plan 起草。')
      const suffix=message.startsWith('/') && bound.value ? ' · '+key(bound.value) : ''
      const body={title:(message+suffix).slice(0,38),mode:mode.value}
      if (bound.value) {
        Object.assign(body,{dataset_id:bound.value.dataset_id,version_id:bound.value.version_id})
        const settings=objectText(advanced.value)
        if (mode.value==='auto') {
          if (!authorized.value) { configure('settings'); return }
          Object.assign(settings,{goal:goal.value,preview:true})
          payload.authorization={dataset_id:body.dataset_id,version_id:body.version_id,goal:goal.value,preview:true}
        }
        body.settings=settings
      } else if (mode.value!=='recommended') {
        configure('settings')
        return
      }
      chat=await create(body)
      if (!chat) return
      drafts['']=''
      authorized.value=false
    }
    // 自动模式只在起草这一轮传授权，重试或先前只做了问答时必须重新取得用户同意。
    if (!demo && chat.mode==='auto' && !chat.plan_id && !payload.authorization &&
        (!message.startsWith('/') || message==='/plan')) {
      const target=chat.settings?.goal
      if (!target || !confirm('授权本轮在 '+chat.dataset_id+' / '+chat.version_id+' 预览“'+(goals[target] || target)+'”？')) return
      payload.authorization={dataset_id:chat.dataset_id,version_id:chat.version_id,goal:target,preview:true}
    }
    const cid=chat.id
    payload.revision=chat.revision
    sending[cid]=message
    let polling=false
    const timer=setInterval(async()=>{
      if (demo || polling || message.startsWith('/')) return
      polling=true
      try {
        const state=await api('chats/'+cid+'/progress/')
        if(polls.has(timer) && state.revision===payload.revision) progress[cid]=state
      } catch { /* 进度不可用不影响提交 */ }
      finally { polling=false }
    },2500)
    polls.add(timer)
    drafts[cid]=''
    scrollEnd()
    try {
      const result=demo ? {chat:{revision:chat.revision+1,updated:Date.now()},turn:{seq:chat.revision+1,text:message,reply:exampleReply(message)}} :
        await api('chats/'+cid+'/messages/','POST',payload)
      const linked=chats.value.find(c=>c.id===cid)
      Object.assign(linked,result.chat)
      threads[cid].push(result.turn)
      if (demo) linked.turns=threads[cid]
      chats.value.sort((a,b)=>b.updated-a.updated)
    } catch (e) {
      drafts[cid]=message
      if ((e.status===409 || e.message.includes('会话已更新')) && cid===id.value && page.value==='chat') {
        delete sending[cid]
        await openChat(current.value)
      }
      warn(e)
    } finally {
      clearInterval(timer); polls.delete(timer); delete progress[cid]
      delete sending[cid]; if (cid===id.value) scrollEnd()
    }
  } catch (e) { warn(e) }
}
/** 新消息到达后滚至底部，不改变其他页面的滚动位置。 */
function scrollEnd() { nextTick(()=>{ if(feed.value) feed.value.scrollTop=feed.value.scrollHeight }) }
/** 中文输入法正在选词时不发送，Shift+Enter 保留换行。 */
function enter(e) {
  if (e.key==='Enter' && !e.shiftKey && !e.isComposing) {e.preventDefault();send()}
}
/** 从运行卡查看最新数据，不把历史回答当作实时运行状态。 */
function inspect(reply) {
  navigate('jobs',reply.run_id ? {run:reply.run_id} : {plan:reply.plan_id})
}
/** 在用户确认停止后只取消指定运行，刷新状态以待后端回收。 */
async function stop(reply) {
  if (!confirm('停止运行 '+reply.run_id+'？已交付的结果将保留。')) return
  try { await api('runs/'+reply.run_id+'/cancel/','POST'); inspect(reply) }
  catch(e) {warn(e)}
}
// 设置弹窗使用可撤销的草稿，点击关闭或按 Esc 都不保留未确认的修改和授权。
const options = [selected,mode,goal,advanced,authorized]
let snapshot = []
/** 保存当前绑定与分析范围。修改后的授权只在点确定后生效。 */
function configure(name) {
  snapshot=options.map(field=>field.value)
  panelError.value=''
  panel.value=name
}
/** 还原打开弹窗前的设置。帮助窗口没有需要恢复的内容。 */
function dismiss() {
  if(panel.value!=='help') options.forEach((field,i)=>{ field.value=snapshot[i] })
  panel.value=''
}
/** 应用配置前核验参数格式，授权只允许用于本次指定目标。 */
function apply() {
  try {
    objectText(advanced.value)
    if(panel.value==='data' && !bound.value) {
      mode.value='recommended'
      advanced.value='{}'
      authorized.value=false
    }
    if(mode.value!=='recommended' && !bound.value) throw new Error('请先选择档案及版本')
    if(mode.value==='auto' && !authorized.value && panel.value==='data') {
      panel.value='settings'
      return
    }
    if(mode.value==='auto' && !authorized.value) throw new Error('请确认此次预览分析的授权范围')
    if(selected.value!==snapshot[0] && text.value==='/plan') text.value=''
    panel.value=''
  } catch(e) {panelError.value=e.message}
}
const panelError=ref('')
/** 新对话切换绑定时，清除原示例的参数与预填命令，避免个体清单跨版本误用。 */
function changeBinding() {
  if (selected.value!==snapshot[0]) {
    advanced.value='{}'
    mode.value='recommended'
    goal.value='pca'
  }
  resetGrant()
}
/** 切换档案、目标或设置后需要重新勾选自动授权。 */
function resetGrant() { authorized.value=false;panelError.value='' }
onMounted(async()=>{
  if(demo) return
  try {
    const [, , result] = await Promise.all([loadChats(), refreshData(), api('modes/')])
    catalog.value=result.goals
  } catch(e) {warn(e)}
})
onUnmounted(()=>clearTimeout(timer))
</script>
<template>
  <div class="layout" :class="{mobile,collapsed}">
    <div v-if="mobile" class="shade" @click="mobile=false"></div>
    <aside>
      <div class="brand row"><img src="/mark.svg" alt="">PigAgent
        <button class="icon" aria-label="收起导航" @click="collapsed=true;mobile=false"><PanelLeftClose/></button>
      </div>
      <button class="primary new" @click="start()"><Plus/>新建对话</button>
      <nav>
        <button v-for="n in nav" :key="n.name" :class="{chosen:page===n.name}" @click="navigate(n.name)"><component :is="n.icon"/>{{n.text}}</button>
      </nav>
      <div class="row between recent"><b>对话历史</b><button class="icon" aria-label="搜索已加载的对话" @click="searching=!searching;query=''"><Search/></button></div>
      <input v-if="searching" v-model="query" placeholder="搜索已加载的对话" aria-label="对话标题">
      <div class="histories">
        <section v-for="[dayName,items] in groups" :key="dayName">
          <small v-if="items.length">{{dayName}}</small>
          <button v-for="c in items" :key="c.id" :title="c.title" :class="{chosen:c.id===id && page==='chat'}" @click="openChat(c)">
            <LoaderCircle v-if="sending[c.id]" class="spin"/><MessageSquare v-else/><span>{{c.title}}</span>
          </button>
        </section>
        <p v-if="!available.length" class="quiet">{{query ? '没有匹配的对话':'还没有对话'}}</p>
        <button v-if="more" class="text" @click="loadChats().catch(warn)">加载更多</button>
      </div>
      <button class="profile row" @click="emit('account')">
        <span class="avatar">{{display[0]}}</span><span class="identity"><b>{{display}}</b><small>{{demo ? '登录个人工作区' : '个人工作区'}}</small></span>
        <LogIn v-if="demo"/><Ellipsis v-else/>
      </button>
    </aside>
    <main>
      <header class="topbar row">
        <button class="icon open-nav" aria-label="展开导航" @click="mobile=windowSmall();collapsed=false"><Menu/></button>
        <span class="crumb">{{title}}</span>
        <span class="spacer"></span>
        <span class="badge" :class="{live:!demo}"><i></i>{{demo?'演示模式':'个人空间'}}</span>
        <button class="icon" aria-label="使用帮助" title="使用帮助" @click="panel='help'"><CircleHelp/></button>
        <button v-if="demo" class="outline login" @click="emit('account')">登录</button>
        <button v-else class="avatar" aria-label="个人资料" @click="emit('account')">{{display[0]}}</button>
      </header>
      <template v-if="page==='chat'">
        <div class="conversation" :class="{home:!current}">
          <div v-if="!current" class="hero">
            <div><div class="kicker"><Sparkles/> 种猪育种智能助手</div>
              <h1>你好，我是 <em>PigAgent</em></h1>
              <p>从数据质控到选育决策，今天想分析什么？</p>
            </div>
            <img src="/assistant.svg" alt="戴着耳机的育种助手小猪">
          </div>
          <div v-else ref="feed" class="feed">
            <div class="inner">
              <button v-if="current.revision>turns.length" class="text center" @click="openChat(current,true)">加载之前的消息</button>
              <p class="subtle center">{{current.dataset_id ? current.dataset_id+' / '+current.version_id : '知识问答'}} · {{modes[current.mode]}}</p>
              <p v-if="busy" class="center">正在恢复对话…</p>
              <button v-if="!busy && !threads[id]" class="soft" @click="openChat(current)">重新加载对话</button>
              <article v-for="{seq,text:question,reply:r} in turns" :key="seq">
                <div class="bubble">{{question}}</div>
                <div class="assistant row"><img src="/mark.svg" alt="PigAgent">
                  <div class="answer">
                    <div class="row"><b>PigAgent</b><small v-if="r.retrieval==='OK'" class="good">已检索知识库</small></div>
                    <p v-if="r.message?.answer">{{ r.message.answer }}</p>
                    <AgentTrace v-if="!demo" :facts="r.facts" :seq="seq" :latest="seq===current.revision"
                      :disabled="writing || busy || !!text.trim()" @command="cmd=>{text=cmd;send()}"/>
                    <small v-for="reason in r.message?.limitations" :key="reason">{{reason}}</small>
                    <div v-for="(item,i) in r.facts?.suggestions" :key="i" class="result-box">
                      <b>调整建议 · {{ item.step }}</b><p>{{item.reason}}</p><p>{{item.proposal}}</p>
                      <small>仅供复核。修改参数后须确认新方案。</small>
                    </div>
                    <div v-if="r.run_id || r.plan_id" class="result-box">
                      <div class="row between"><b>{{r.run_id || '分析方案'}}</b><span class="pill">{{labels[r.status] || r.status}}</span></div>
                      <p v-if="r.facts?.compute">待计算 {{r.facts.compute.length}} 项 · 可复用 {{r.facts.reuse?.length || 0}} 项</p>
                      <p v-if="r.facts?.steps">共 {{Object.keys(r.facts.steps).length}} 个步骤</p>
                      <div class="row wrap"><button class="soft" @click="inspect(r)">{{r.run_id ? '查看最新进度和报告':'核对分析方案'}}<ArrowUpRight/></button>
                        <button v-if="r.run_id && active.includes(r.status) && r.status!=='CANCELLING'" class="text danger" @click="stop(r)"><CircleStop/>停止运行</button></div>
                    </div>
                    <details v-if="r.actions?.length || r.citations?.length">
                      <summary>工具调用 {{r.actions?.length}} · 参考资料 {{r.citations?.length}}</summary>
                      <p v-for="a in r.actions">{{a.action}} · {{labels[a.status] || a.status}}</p>
                      <p v-for="(cite,n) in r.citations">[{{n+1}}] {{cite.section}} · {{cite.source}}</p>
                    </details>
                  </div>
                </div>
              </article>
              <template v-if="writing">
                <div class="bubble">{{sending[id]}}</div>
                <div aria-live="polite" class="result-box">
                  <p class="row"><LoaderCircle class="spin"/>{{phases[progress[id]?.phase] || '正在分析问题'}}…</p>
                  <div v-if="progress[id]?.active.length">进行中 · {{progress[id].active.map(n=>roleNames[n]).join(' + ')}}</div>
                  <small v-if="progress[id]?.done.length">已返回 · {{progress[id].done.map(n=>roleNames[n]).join('、')}}</small>
                </div>
              </template>
            </div>
          </div>
          <div class="composer">
            <textarea ref="input" :value="text" @input="text=$event.target.value" :disabled="writing || busy || (!!current && !threads[id])" @keydown="enter" aria-label="发送消息" maxlength="8000" :placeholder="current ? '继续提问…' : '向 PigAgent 提问，或关联档案开始分析…'"></textarea>
            <div class="row tools">
              <button v-if="!current" class="soft attach" @click="configure('data')"><Paperclip/><span>{{ selected || '关联档案' }}</span></button>
              <button v-else class="soft" @click="start()"><Plus/>新对话</button>
              <button class="mode" :disabled="!!current" @click="configure('settings')"><SlidersHorizontal/>{{modes[current?.mode || mode]}}<ChevronDown v-if="!current"/></button>
              <span class="spacer"></span>
              <button v-if="current?.plan_id && !demo" class="text view-plan" @click="navigate('jobs',{plan:current.plan_id})">方案</button>
              <button class="send" :disabled="!text.trim() || writing || busy || (!!current && !threads[id])" aria-label="发送" @click="send"><LoaderCircle v-if="writing" class="spin"/><ArrowUp v-else/></button>
            </div>
          </div>
          <section v-if="!current" class="starters">
            <div class="row between"><h3>快捷开始</h3><span class="spacer"></span>
              <button class="text" @click="navigate('archive','samples')"><Database/>示例数据</button><button class="text muted" @click="group=1-group"><RefreshCw/>换一组</button></div>
            <div class="suggestions">
              <button v-for="[icon,name,desc,prompt] in starter" :key="name" @click="text=prompt;input?.focus()">
                <div class="row between"><span class="tile"><component :is="icon"/></span><ArrowUpRight/></div>
                <b>{{name}}</b><span>{{desc}}</span>
              </button>
            </div>
          </section>
        </div>
        <footer>{{demo ? '演示模式仅使用本地示例，登录后可使用真实分析服务' : '分析结果仅供辅助决策，正式选育前请复核数据和业务规则'}}</footer>
      </template>
      <div v-else class="page" :key="page">
        <Archive v-if="page==='archive'" :demo="demo" :datasets="datasets" :initial="archiveTab" @refresh="refreshData().catch(warn)" @bind="start" @plan="d=>navigate('jobs',{draft:d})" @error="warn" @login="emit('account')"/>
        <Jobs v-if="page==='jobs'" :demo="demo" :datasets="datasets" :target="job" :catalog="catalog" @discuss="plan=>start(null,plan)" @error="warn" @login="emit('account')" @import="navigate('archive','import')"/>
        <Knowledge v-if="page==='knowledge'" :demo="demo" @error="warn" @login="emit('account')"/>
        <Observability v-if="page==='observability'" :demo="demo" :admin="user?.is_superuser" @error="warn" @login="emit('account')"/>
      </div>
    </main>
    <div class="toast" v-if="notice" role="alert" @click="notice=''">{{notice}} <X/></div>
    <Modal v-if="panel" :title="panel==='help'?'如何开始':panel==='data'?'关联数据档案':'对话设置'" @close="dismiss">
      <div class="stack" v-if="panel==='help'">
        <p v-if="demo" class="notice">{{online?'当前为访客演示。':'尚未连接网站服务。'}} 本地示例仅保留到页面刷新，登录后使用真实账号。</p>
        <b>1　导入数据</b><p>可先选用合成示例，也可在数据档案中上传表格和芯片，确认字段映射并预检。</p>
        <b>2　发起对话</b><p>新建对话时绑定一个档案版本。发送前可选择分析模式。不同对话独立保存，切换对话不会停止任务。</p>
        <b>3　核对方案与报告</b><p>在分析任务中确认运行、停止或补件。对话可输入 /plan、/show、/status 或 /cancel。Shift + Enter 换行。</p>
      </div>
      <div v-else class="stack">
        <label>档案版本<select v-model="selected" @change="changeBinding">
          <option value="">不关联 · 仅知识问答</option><option v-for="d in datasets" :key="key(d)" :value="key(d)">{{key(d)}}</option>
        </select></label>
        <button v-if="panel==='data'" class="soft" @click="demo ? (panel='',emit('account')) : navigate('archive','import')"><Plus/>{{demo?'登录后导入档案':'导入新档案'}}</button>
        <template v-if="panel==='settings'">
          <label>分析模式<select v-model="mode" @change="resetGrant"><option v-for="(v,k) in modes" :value="k">{{v}}</option></select></label>
          <p>{{mode==='manual'?'由你填写具体步骤，确认方案后再运行。':mode==='auto'?'本次授权仅覆盖选定档案和分析目标。':'模型可以建议技术参数，运行前需要你确认。'}}</p>
          <label v-if="mode==='auto'">授权目标<select v-model="goal" @change="resetGrant"><option v-for="g in catalog" :value="g">{{goals[g] || g}}</option></select></label>
          <label v-if="bound">附加步骤参数（可选 JSON）<textarea v-model="advanced" @input="resetGrant" class="codebox"></textarea></label>
          <label class="check" v-if="mode==='auto'"><input type="checkbox" v-model="authorized">允许本次发送后自动运行预览分析</label>
        </template>
        <p v-if="panelError" class="notice">{{panelError}}</p>
        <button class="primary" @click="apply">确定</button>
      </div>
    </Modal>
  </div>
</template>
