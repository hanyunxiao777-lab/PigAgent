<script setup>
import { onMounted, ref } from 'vue'
import { X } from '@lucide/vue'
defineProps({ title:String })
const emit = defineEmits(['close'])
const dialog = ref()
// 原生对话框负责聚焦、键盘导航和背景交互隔离，关闭后由父页面清理草稿。
onMounted(() => dialog.value.showModal())
</script>
<template>
  <dialog ref="dialog" :aria-label="title" @cancel.prevent="emit('close')">
    <header class="row between"><h2>{{ title }}</h2>
      <button class="icon" aria-label="关闭" type="button" @click="emit('close')"><X/></button>
    </header>
    <div class="modal-body"><slot/></div>
  </dialog>
</template>
