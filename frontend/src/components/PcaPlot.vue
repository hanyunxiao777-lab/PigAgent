<script setup>
import { computed } from 'vue'

const props=defineProps({ report:{type:Object,required:true} })
// 缺少第二个主成分的个体无法放在二维图中，保留在原始报告里。
const plot=computed(()=>{
  const rows=Object.entries(props.report.pc_scores || {})
    .filter(([,v])=>Array.isArray(v) && Number.isFinite(v[0]) && Number.isFinite(v[1]))
  if(!rows.length) return null
  const projected=new Set(props.report.project_ids)
  const flagged=new Set(props.report.outliers)
  let x=0,y=0
  for(const [,v] of rows) {
    x=Math.max(x,Math.abs(v[0]))
    y=Math.max(y,Math.abs(v[1]))
  }
  // 两轴共用缩放比例和原点，避免人为拉伸一个方向。大量样本仅抽取等间隔点绘图。
  const scale=Math.max(x/240,y/104)||1
  const stride=Math.ceil(rows.length/3000)
  const points=[]
  for(let i=0;i<rows.length;i+=stride) {
    const [id,[a,b]]=rows[i]
    points.push({id,a,b,x:300+a/scale,y:134-b/scale,
      color:flagged.has(id)?'#db8038':projected.has(id)?'#099e88':'#7463e6'})
  }
  return {points,count:rows.length,stride,scale}
})
/** 解释方差由拟合报告给出，若旧报告缺失该值只显示轴名。 */
function axis(i) {
  const ratio=props.report.variance_explained?.[i]
  return 'PC'+(i+1)+(Number.isFinite(ratio)?' ('+(ratio*100).toFixed(1)+'%)':'')
}
</script>
<template>
  <section class="stack" v-if="plot">
    <div class="row between wrap"><b>群体结构 · {{plot.count}} 头</b><small>紫色为拟合，绿色为投影，橙色为离群标记</small></div>
    <svg viewBox="0 0 600 288" role="img" aria-label="前两个主成分得分散点图">
      <path d="M44 134H556M300 16V252" stroke="#c3c3db" stroke-dasharray="4 4"/>
      <text x="12" y="23">{{axis(1)}}</text><text x="585" y="279" text-anchor="end">{{axis(0)}}</text>
      <text x="310" y="152">0</text>
      <text x="60" y="160" text-anchor="middle">{{(-240*plot.scale).toFixed(2)}}</text>
      <text x="540" y="160" text-anchor="middle">{{(240*plot.scale).toFixed(2)}}</text>
      <text x="314" y="30">{{(104*plot.scale).toFixed(2)}}</text>
      <text x="314" y="244">{{(-104*plot.scale).toFixed(2)}}</text>
      <circle v-for="p in plot.points" :key="p.id" :cx="p.x" :cy="p.y" :r="plot.count>300?3:5" :fill="p.color">
        <title>{{p.id}} · PC1 {{p.a.toFixed(3)}} · PC2 {{p.b.toFixed(3)}}</title>
      </circle>
    </svg>
    <small v-if="plot.stride>1">图中仅抽取 {{plot.points.length}} 个点，全部坐标见报告。</small>
  </section>
</template>
<style scoped>
svg{width:100%;background:#fafafe;border-radius:14px}
text{font:15px system-ui;fill:#656683}
circle{opacity:.77;stroke:white;stroke-width:1px}
circle:hover{opacity:1;stroke:#3d3879}
</style>
