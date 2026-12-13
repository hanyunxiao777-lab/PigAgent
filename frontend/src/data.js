// 访客和真实账号浏览同一份公开目录。示例只在用户主动导入后写入当前账号。
export const {samples,documents}=__PUBLIC_LIBRARY__

/** 从归档回执的场景编号恢复可读标题，普通个人档案不带此标签。 */
export function sampleTitle(id) {
  return samples.find(sample=>sample.id===id)?.title
}

// 手工构造散点坐标用于展示图形组件，完全独立于服务器和项目内的分析产物。
export const examplePlot = {
  pc_scores:Object.fromEntries(Array.from({length:60},(_,i)=>[
    '示例 '+(i+1), [(i%2?1:-1)*1.35+Math.cos(i*7)*0.8+Math.sin(i)*0.3,Math.sin(i*0.33)*0.54+Math.cos(i)*0.35]
  ]))
}

/** 按本地日期构造演示对话，保留与网站相同的消息形状。 */
export function exampleChats() {
  return ['大白猪群体结构分析','如何判断芯片质控结果？','后备母猪选留标准','料重比与日增重的关系','核心群更新计划'].map((title,i) => ({
    id:'example-'+i,title,revision:1,mode:'recommended',updated:Date.now()-[1,3,26,32,86][i]*3600000,
    turns:[{seq:1,text:title,reply:exampleReply(title)}]
  }))
}

/** 访客模式只提供可核对的流程提示，不推断个体结论或冒充模型回答。 */
export function exampleReply(text) {
  let answer = '建议先核对本批次的个体号、性状单位和测定日期，再明确分析目标。登录后可绑定档案、起草方案和提交分析。'
  if (/质控|芯片|QC/i.test(text)) answer = '先核对 PED 与 MAP 文件是否配套，再检查样本匹配和位点缺失。质控阈值应由你确认。通过后，可继续进行群体结构分析。'
  else if (/主成分|群体结构|PCA/i.test(text)) answer = '可以用主成分分析观察群体结构。建议依次进行档案核对、芯片格式转换、基因型质控和 PCA。主成分反映群体差异，不能直接作为育种值。'
  else if (/选留|选育|育种值/.test(text)) answer = '请先确定候选群、目标性状、评估方向与选留名额。正式选育还要核对指数权重和可用于下游计算的评估结果。'
  else if (/更新|淘汰/.test(text)) answer = '请明确统计起止日期、核心群口径和更新率，并确认按公母分别取整还是合并后取整。'
  return {kind:'answer',message:{answer,limitations:['这是本地演示说明，未调用模型或执行计算。']}}
}
