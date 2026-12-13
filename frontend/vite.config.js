import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { readFileSync, realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { resolve, sep } from 'node:path'

const examples = realpathSync(fileURLToPath(new URL('../examples/', import.meta.url)))

/** 构建时仅从公开目录读取清单明确引用的材料，不将项目根目录开放给开发服务器。 */
function readPublic(name) {
  const path = realpathSync(resolve(examples,name))
  if(!path.startsWith(examples+sep)) throw new Error('示例资源超出公开目录')
  return readFileSync(path,'utf8').replace(/^\uFEFF/,'')
}

/** 只打包合成表格的前三行预览与文件统计，原件、个体名单和分析参数由 Django 读取。 */
function preview(entry, tutorial) {
  const [id,{title,description,task}] = entry
  const {inputs} = JSON.parse(readPublic(task || 'scenarios/'+id+'/task.json'))
  const tables = inputs.tables.map(reference=>{
    const name=reference.replace(/^examples\//,'')
    const lines=readPublic(name).trim().split(/\r?\n/)
    // 内置 CSV 使用无引号、无嵌入换行的格式。个人上传的表格使用后端通用解析器。
    if(lines.some(line=>line.includes('"'))) throw new Error('示例预览只支持简单 CSV')
    return {name:name.split('/').pop(),count:lines.length-1,rows:lines.slice(0,4).map(line=>line.split(','))}
  })
  return {id,title,description,tutorial,tables,animals:tables[0].count,chips:inputs.genotypes?.length || 0}
}

const library = JSON.parse(readPublic('library.json'))
const samples = [...Object.entries(library.scenarios).map(item=>preview(item,false)),
  ...Object.entries(library.tutorials).map(item=>preview(item,true))]
const documents=Object.entries(library.knowledge).map(([id,name])=>({
  id,name,text:readPublic('knowledge/'+name)
}))

// 开发与本地预览均保留浏览器 Host，避免 Django 把同源请求当成跨域请求。
const target = process.env.PIGAGENT_BACKEND || 'http://127.0.0.1:8000'
const proxy = Object.fromEntries(['/api/', '/admin/', '/static/'].map(path =>
  [path, { target, changeOrigin: false }]))
export default defineConfig({
  plugins: [vue()],
  define: { __PUBLIC_LIBRARY__: JSON.stringify({samples,documents}) },
  // 离线页面和本地缓存不参与热更新，避免重复构建时触发文件占用错误。
  server: {
    host: '127.0.0.1', proxy,
    watch: { ignored: ['**/.npm-cache/**', '**/PigAgent-demo.html'] },
  },
  preview: { host: '127.0.0.1', proxy },
})
