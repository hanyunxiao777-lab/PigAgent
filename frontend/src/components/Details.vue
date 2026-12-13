<script setup>
// 业务摘要用简短指标展示，任意扩展性状和嵌套报告仍可以查看原始数据。
import { computed } from 'vue'
import PcaPlot from './PcaPlot.vue'
const props = defineProps({ value: [Object,Array], caption:{ type:String,default:'查看完整数据' } })
const names = { animals:'个体数', matched:'匹配数', genotyped:'芯片个体', samples:'样本数', variants:'位点数',
  selected_count:'选留数', components:'主成分数', train_count:'训练样本', allocated:'分配数',
  pairs_count:'候选配对', rejected:'拒绝行', duplicate_rows:'重复行', conflicts:'字段冲突', status:'状态' }
const metrics = computed(() => Object.entries(props.value?.summary || props.value || {})
  .filter(([key,v]) => names[key] && typeof v === 'number').slice(0,6))
</script>
<template>
  <div v-if="metrics.length" class="metrics">
    <div v-for="[key,v] in metrics" :key="key"><small>{{ names[key] }}</small><b>{{ v }}</b></div>
  </div>
  <PcaPlot v-if="value?.pc_scores" :report="value"/>
  <details v-if="value"><summary>{{ caption }}</summary><pre>{{ JSON.stringify(value,null,2) }}</pre></details>
</template>
