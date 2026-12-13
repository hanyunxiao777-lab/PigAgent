<script setup>
import { ref, onUnmounted } from 'vue'
import { Search, BookOpen, Upload } from '@lucide/vue'
import { api, upload } from '../api'
import { documents } from '../data'
const props=defineProps({demo:Boolean})
const emit=defineEmits(['error','login'])
const query=ref(''),hits=ref(null),version=ref(''),files=ref([]),allow=ref(false),busy=ref(false),summary=ref('')
const selected=ref([]), building=ref(false), seconds=ref(0), problem=ref('')
let timer
// 离开页面时只释放计时器。索引是否发布始终以服务端结果为准。
onUnmounted(()=>clearInterval(timer))
// 将公开原文拆为按章节阅读的纯文本。上传的私有文件不会进入离线目录。
const articles=documents.map(doc=>({
  ...doc,sections:doc.text.trim().split(/^## /m).filter(s=>s.trim()).map(section=>{
    const [heading,...body]=section.split('\n')
    return {section:heading.replace(/^# /,''),text:body.join('\n').trim(),source:doc.name}
  })
}))
/** 全量重建前明确说明替换范围；未授权的资料只能在个人空间中检索。 */
async function build() {
  if(busy.value || !(files.value.length || selected.value.length)) return
  if(!confirm('将使用 '+selected.value.length+' 份内置资料和 '+files.value.length+' 份上传文档替换当前知识索引，是否继续？')) return
  busy.value=true
  building.value=true
  summary.value=''
  problem.value=''
  seconds.value=0
  // 按实际等待时间显示反馈，不虚构嵌入模型的完成比例。
  const start=Date.now()
  timer=setInterval(()=>{seconds.value=Math.floor((Date.now()-start)/1000)},1000)
  try {
    const ids=[]
    for(const file of files.value) ids.push(await upload(file))
    const result=await api('knowledge/build/','POST',{file_ids:ids,knowledge_ids:selected.value,allow_llm:allow.value})
    summary.value='已建库 · '+result.parents+' 个父块 / '+result.children+' 个子块'
    hits.value=null
    version.value=result.version
  } catch(e) {problem.value=e.message}
  finally {clearInterval(timer);building.value=false;busy.value=false}
}
/** 直接搜索只读当前账号的知识索引。演示模式匹配三份公开原文。 */
async function search() {
  if(busy.value || !query.value.trim()) return
  busy.value=true
  try {
    if(props.demo) {
      hits.value=articles.flatMap(doc=>doc.sections).filter(item=>(item.section+item.text).toLowerCase().includes(query.value.trim().toLowerCase()))
      return
    }
    const result=await api('knowledge/search/','POST',{query:query.value})
    hits.value=result.hits
    version.value=result.index_version
  } catch(e){emit('error',e)}
  finally {busy.value=false}
}
</script>
<template>
  <div class="content stack">
    <h1>个人知识库</h1>
    <div class="box stack">
      <h3>检索育种资料</h3>
      <p>{{demo?'在下方三份公开资料中匹配关键词，可搜索「背膘」或「料重比」。':'先在下方选择资料建库，再使用 BGE-M3 与 BM25 混合检索。直接搜索不会调用对话模型。'}}</p>
      <form class="row" @submit.prevent="search"><input v-model="query" placeholder="输入性状、术语或问题" maxlength="2000" required><button class="primary" :disabled="busy"><Search/>搜索</button></form>
      <p v-if="busy && !building" role="status">正在检索资料…</p>
      <small v-if="version">索引版本 {{version}}</small>
      <p v-if="hits && !hits.length">没有匹配的知识片段。</p>
      <div v-for="hit in hits" class="step stack">
        <div class="row"><BookOpen/><b>{{hit.section}}</b></div>
        <p class="multiline">{{hit.text}}</p><small>{{hit.source}}　{{hit.score!=null?'融合分 '+hit.score.toFixed(4):''}}</small>
      </div>
    </div>
    <div class="box stack">
      <h3>内置育种资料</h3>
      <p>点击标题可阅读原文。{{demo?'登录后可使用这些资料建立个人索引。':'勾选要纳入个人索引的材料，也可以同时上传自己的文档。'}}</p>
      <div v-for="doc in articles" :key="doc.id" class="step document">
        <input v-if="!demo" type="checkbox" :aria-label="'选择'+doc.name" v-model="selected" :value="doc.id" :disabled="busy">
        <details>
          <summary>{{doc.name}}　<small>{{doc.id==='cases'?'20 篇公开研究摘要':'原创教学材料'}}</small></summary>
          <div class="reader">
            <section v-for="part in doc.sections" :key="part.section">
              <b>{{part.section}}</b>
              <p class="multiline">{{part.text}}</p>
            </section>
          </div>
        </details>
      </div>
      <template v-if="!demo">
        <label>上传个人资料（可选）<input type="file" multiple accept=".txt,.md" :disabled="busy" @change="files=Array.from($event.target.files);summary=''"></label>
        <small>本次选择 {{selected.length}} 份内置资料和 {{files.length}} 份上传文档。重建将替换已有索引。</small>
        <label class="check"><input type="checkbox" v-model="allow" :disabled="busy">允许在对话中将检索命中的片段发送给 LLM</label>
        <button class="soft" :disabled="busy || !(files.length || selected.length)" @click="build"><Upload/>重建个人知识库</button>
        <span class="good" role="status">{{summary}}</span>
      </template>
      <button v-else class="soft" @click="emit('login')">登录后建立个人知识库</button>
      <p class="notice" v-if="building">正在读取文档并构建索引，已等待 {{seconds}} 秒。首次加载模型可能需要几分钟，请保持页面打开。</p>
      <p class="notice" v-if="problem" role="alert">{{problem}}</p>
    </div>
  </div>
</template>
<style scoped>
.document{display:flex;align-items:flex-start;gap:12px}
.document input{margin-top:4px}
.document details{flex:1}
.reader{margin-top:14px;max-height:360px;overflow:auto;border-radius:12px;background:#f8f9fe;padding:15px}
.reader p{margin:5px 0 19px}
</style>
