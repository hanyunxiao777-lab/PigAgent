<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { LogOut, KeyRound, UserRound } from '@lucide/vue'
import { api, invalidate } from './api'
import Modal from './components/Modal.vue'
import Workspace from './views/Workspace.vue'

// 离线副本永远不会尝试访问账号服务，即使被放在同一个网站下。
const offline = document.documentElement.hasAttribute('data-offline')
const user = ref(null), pending = ref(true), panel = ref(''), busy = ref(false)
const fields = ref({}), warning = ref(''), signup = ref(false), online = ref(false)
const headings = { login:'登录 PigAgent', register:'创建账号', profile:'个人资料', password:'修改密码' }
// 同一浏览器切换账号时让其他标签同步销毁原账号内存，避免新旧会话混用。
const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('pigagent-session') : null

/** 打开账号表单时按需复制可修改字段，关闭后清空所有密码。 */
async function show(name) {
  panel.value = name
  warning.value = ''
  fields.value = name === 'profile' ? {display_name:user.value.display_name,email:user.value.email} : {}
  if (name === 'login' && !offline) {
    try {
      signup.value = (await api('auth/csrf/')).signup_allowed
      online.value = true
    } catch (e) { warning.value = e.message; online.value = false; signup.value=false }
  }
}

/** 恢复已有登录。后端关闭时提供单独标识的只读示例和本地对话，不冒充真实计算。 */
async function restore() {
  invalidate()
  if (offline) { pending.value=false; return }
  pending.value = true
  user.value = null
  panel.value = ''
  try {
    signup.value = (await api('auth/csrf/')).signup_allowed
    online.value = true
    user.value = await api('auth/me/')
  } catch (e) {
    online.value = e.status === 403
  } finally { pending.value = false }
}

/** 注册不会自动登录。密码和账号信息只发送给 Django，不写入浏览器存储。 */
async function save() {
  if (busy.value || !online.value) return
  busy.value = true
  warning.value = ''
  try {
    const form = { ...fields.value }
    if (panel.value === 'register') {
      await api('auth/register/', 'POST', form)
      await show('login')
      fields.value.username = form.username
      warning.value = '账号已创建，请登录。'
      return
    }
    if (panel.value === 'login') {
      user.value = (await api('auth/login/', 'POST', form)).user
      channel?.postMessage('login')
    } else if (panel.value === 'profile') {
      user.value = await api('auth/me/', 'PATCH', form)
    } else {
      await api('auth/password/', 'POST', form)
      channel?.postMessage('password')
    }
    show('')
  } catch (e) { warning.value = e.message }
  finally { busy.value = false }
}

/** 退出不会停止服务器任务，清空工作台后再显示本地示例。 */
async function logout() {
  try {
    await api('auth/logout/', 'POST')
    channel?.postMessage('logout')
    await restore()
  } catch (e) { warning.value = e.message }
}

/** 服务端拒绝会话后清空旧用户的数据并提示重新登录。 */
async function reauth() {
  await restore()
  if (!user.value) show('login')
}
onMounted(() => {
  if (channel) channel.onmessage = restore
  window.addEventListener('pig:reauth', reauth)
  restore()
})
onUnmounted(() => {
  window.removeEventListener('pig:reauth', reauth)
  channel?.close()
})
</script>

<template>
  <div v-if="pending" class="splash"><img src="/mark.svg" width="42" alt="PigAgent"> 正在打开工作台…</div>
  <Workspace v-else :key="user ? 'account:'+user.username : 'guest'" :user="user" :online="online" @account="show(user ? 'profile' : 'login')" />
  <Modal v-if="panel" :title="headings[panel]" @close="!busy && show('')">
    <div v-if="offline" class="stack">
      <p>当前打开的是离线演示文件。请在网站版连接 Django 后登录，才能使用个人档案、真实任务和Agent 对话。</p>
      <button class="primary" @click="show('')">继续演示</button>
    </div>
    <form v-else class="stack" @submit.prevent="save">
      <template v-if="panel === 'profile'">
        <div class="row"><UserRound/>{{ user.username }}</div>
        <label>显示名称<input v-model="fields.display_name" maxlength="64"></label>
        <label>邮箱<input type="email" v-model="fields.email"></label>
        <div class="row wrap"><button type="button" class="soft" @click="show('password')"><KeyRound/>修改密码</button>
          <button type="button" class="soft danger" @click="logout"><LogOut/>退出登录</button>
        </div>
        <div class="row wrap"><a href="/api/v1/schema/?format=json" target="_blank" rel="noopener">OpenAPI 接口文档</a>
          <a v-if="user.is_staff" href="/admin/" target="_blank" rel="noopener">管理后台</a></div>
      </template>
      <template v-else-if="panel === 'password'">
        <label>当前密码<input type="password" v-model="fields.old_password" autocomplete="current-password" required></label>
        <label>新密码<input type="password" v-model="fields.new_password" autocomplete="new-password" required></label>
      </template>
      <template v-else>
        <p>登录后可使用个人档案、持续对话和服务器分析服务。</p>
        <label>用户名<input v-model.trim="fields.username" autocomplete="username" required maxlength="150"></label>
        <label>密码<input v-model="fields.password" :autocomplete="panel === 'login' ? 'current-password' : 'new-password'" type="password" required></label>
      </template>
      <p class="notice" v-if="warning" role="status">{{ warning }}</p>
      <button type="submit" class="primary" :disabled="busy || !online">{{ busy ? '正在提交…' : panel === 'login' ? '登录' : panel === 'register' ? '注册' : '保存修改' }}</button>
      <button v-if="panel === 'login' && signup" type="button" @click="show('register')">还没有账号？注册</button>
      <button v-if="panel === 'register'" type="button" @click="show('login')">已有账号，去登录</button>
      <button v-if="panel === 'login' && !online" type="button" @click="show('login')">重新连接网站服务</button>
    </form>
  </Modal>
</template>
