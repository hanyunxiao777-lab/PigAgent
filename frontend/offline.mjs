// 与网站共用同一套 Vue 组件。构建后只内联 Vite 的入口、样式和两个公开 SVG。
// 不读取项目配置、账号、上传文件和任何运行输出。
import { readFileSync, writeFileSync } from 'node:fs'

/** 以 UTF-8 读取本次构建的文本资源。 */
function read(path) { return readFileSync(path, 'utf8') }

/** 只允许读取 Vite 在 dist/assets 中生成的单个入口文件。 */
function inlineAsset(path) {
  if (!/^\/assets\/[\w.-]+\.(css|js)$/.test(path)) throw new Error('无法识别的入口资源 '+path)
  return read('dist'+path)
}

const licenses = ['vue', '@lucide/vue'].map(pkg=>pkg+'\n'+read('node_modules/'+pkg+'/LICENSE')).join('\n\n')
writeFileSync('dist/licenses.txt', licenses)
let page = read('dist/index.html')
  .replace('<html ', '<html data-offline ')
  .replace('</head>', () => '<!--\n'+licenses+'\n-->\n</head>')
  .replace(/<script [^>]*src="([^"]+)"><\/script>/, (_,path) =>
    '<script type="module">'+inlineAsset(path).replace(/<\/script/gi,'<\\/script')+'</script>')
  .replace(/<link rel="stylesheet" [^>]*href="([^"]+)">/, (_,path)=>'<style>'+inlineAsset(path)+'</style>')
for (const svg of ['assistant.svg','mark.svg']) {
  const url='data:image/svg+xml;base64,'+readFileSync('dist/'+svg).toString('base64')
  page=page.replaceAll('/'+svg,url)
}
if (!page.includes('<script type="module">') || !page.includes('<style>') || page.includes('="/assets/')) {
  throw new Error('离线资源未完全内联，请检查 Vite 的构建结果')
}
writeFileSync('PigAgent-demo.html',page)
