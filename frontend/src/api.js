// 服务地址保持同源。浏览器负责会话 Cookie，轮换的 CSRF 令牌仅保存在内存里。
const base = '/api/v1/'
let csrf = ''
let generation = 0

/** 身份切换后所有旧请求都失效，防止延迟响应写入下一位使用者的界面。 */
export function invalidate() {
  generation += 1
  csrf = ''
}

/** 同时支持 DRF 的字段错误数组和普通 detail 错误，无需显示服务端 HTML。 */
function explain(value) {
  if (Array.isArray(value)) return value.map(explain).join('，')
  if (value && typeof value === 'object') {
    if (value.detail) return String(value.detail)
    return Object.entries(value).map(([field, error]) => field + ' · ' + explain(error)).join('。')
  }
  return String(value || '')
}

/** 统一处理 JSON、multipart、会话失效和登录后令牌轮换。写操作绝不盲目重试。 */
export async function api(path, method = 'GET', data = {}) {
  const stamp = generation
  const options = { method, credentials: 'same-origin', cache: 'no-store', headers: {} }
  if (method !== 'GET') {
    if (!csrf) await api('auth/csrf/')
    if (stamp !== generation) throw new Error('账号已切换')
    options.headers['X-CSRFToken'] = csrf
    if (data instanceof FormData) options.body = data
    else {
      options.headers['Content-Type'] = 'application/json'
      options.body = JSON.stringify(data)
    }
  }
  const response = await fetch(base + path, options)
  const value = await response.json().catch(() => null)
  if (stamp !== generation) throw new Error('账号已切换')
  if (!response.ok || !value) {
    if (response.status === 403 && !path.startsWith('auth/')) {
      window.dispatchEvent(new Event('pig:reauth'))
    }
    if (response.status === 403) csrf = ''
    const message = explain(value) || '无法连接网站服务，请检查 Django 和代理配置'
    throw Object.assign(new Error(message), { status: response.status })
  }
  if (value.csrf_token) csrf = value.csrf_token
  return value
}

/** 只将文件内容提交到服务端，后续分析只使用返回的随机文件编号。 */
export async function upload(file) {
  const form = new FormData()
  form.append('file', file)
  return (await api('uploads/', 'POST', form)).file_id
}

/** 原生 EventSource 负责短暂断线后的重连。离开详情页或到达终态后显式关闭。 */
export function subscribe(id, onCard, onDisconnect) {
  const stream = new EventSource(base + 'runs/' + encodeURIComponent(id) + '/events/')
  stream.addEventListener('progress', e => onCard(JSON.parse(e.data)))
  stream.onerror = onDisconnect
  return stream
}

/** 高级参数只接受 JSON 对象，布尔值、数组和空值不能冒充补丁。 */
export function objectText(input) {
  try {
    const value = JSON.parse(input || '{}')
    if (value && typeof value === 'object' && !Array.isArray(value)) return value
  } catch { /* 给表单提供统一的中文修正提示。 */ }
  throw new Error('请检查 JSON 对象，字段名需用英文双引号包围')
}

/** 仅在用户点击下载时创建临时对象 URL。 */
export function download(name, report) {
  const a = document.createElement('a')
  a.href = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: 'application/json' }))
  a.download = name + '.json'
  a.click()
  setTimeout(() => URL.revokeObjectURL(a.href), 1000)
}

export const labels = {
  QUEUED: '排队中', RUNNING: '计算中', CANCELLING: '停止中', CANCELLED: '已停止',
  PARTIAL: '部分交付', FAILED: '失败', BLOCKED: '条件不足', SUCCEEDED: '已完成',
  PAUSED: '已暂停', PENDING: '等待依赖', RETRY_WAIT: '等待重试', READY: '已就绪',
  CONFIRMED: '已确认', SUPERSEDED: '已被修订', AWAITING_CONFIRMATION: '待确认',
  NEEDS_CLARIFICATION: '待澄清', AWAITING_FIELD_CONFIRMATION: '待核对',
}
export const active = ['QUEUED', 'RUNNING', 'CANCELLING']
export const modes = { recommended: '智能推荐', manual: '手动模式', auto: '自动分析' }
export const goals = {
  overview: '档案概况', pca: '群体结构分析', evaluation: '性状评估', genomic_selection: '综合选育',
  mating: '选配分析', core: '核心群统计', qc: '基因型质控', impute: '基因型填充',
  culling: '淘汰分析', replacement: '后备更新', core_management: '淘汰与更新',
}
export const steps = { models:'模型评估',compare:'模型比较', ingest: '档案导入', cohorts: '群体划分', convert: '基因型转换', qc: '基因型质控',
  pca: '主成分分析', matching: '配种分配', pairs: '配对评分', index: '综合指数', core: '核心群统计',
  selection: '留种筛选', cull: '淘汰分析', replacements: '后备更新', impute: '基因型填充', harmonize: '芯片对齐' }
