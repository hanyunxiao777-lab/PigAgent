"""按同一会话的用户范围声明、近期主题和原文组织上下文。"""
import re
from collections import deque

# 只有用户消息能改变意图。引用、历史项目、其他批次及旁支咨询默认不进入主线。
_SKIP = re.compile(r"别用|另案|另一个|旁支|旧档|不纳入|不改变|不合并|别动|只读|如果|假设|示例|"
                   r"解释|上个月|旧版本?|已作废|已结束|已经结束|别的批次|其他批次|什么是|是什么意思|怎么|如何|为何|为什么|是否")
_QUESTION = re.compile(r"吗[。！]?$|[?？]")
_REQUEST = re.compile(r"(?:能否|能不能|可以|麻烦|请).{0,18}(?:帮忙|帮我|规划|起草|安排|做|改|换|调整|增加|保留|取消)")
_RESUME = re.compile(r"按.*(?:范围|目标|原定|之前|原来|前面|上次)|恢复.*(?:安排|目标)|"
                     r"沿用|照前面|按刚才|继续起草|就按这个|按上述|照旧|接着|刚才|之前|先前|此前|前面|主线|谈妥|商定|说好")
_RESET = re.compile(r"清空|取消之前|忘掉|重新开始|放弃之前|取消本次|撤回上次")
_BUSINESS = re.compile(r"淘汰|剔除|更新|后备|替换|选配|配种|配对匹配|PCA|群体结构|质控|质量控制|"
                       r"芯片质量|核心群|主成分|概览|评估|填充|基因组选择", re.I)
_APPEND = re.compile(r"再加|加上|另外也|追加|同时还要|还需要")
_REFERENCE = re.compile(r"(?:代号|备注|批号|编号|标签|标记|代称|批次名)[^，。；]{1,40}")


def prepare(history, text, enabled, new_analysis):
    """从用户表述中保留最新业务范围，清空和切换指令优先，不复用截断的长指令。"""
    messages = list(history)
    if not enabled:
        return messages[-12:], text
    scope = ""
    reference = ""
    unresolved = ""
    topics = deque(maxlen=3)
    observations = 0
    for message in messages:
        raw = message["content"].strip()
        if message["role"] != "user":
            observations += int(raw.startswith(("只读预检", "以下为本地只读观察")))
            continue
        if _RESET.search(raw):
            scope = reference = unresolved = ""
            topics.clear()
        if _SKIP.search(raw) or raw.startswith("/"):
            continue
        # 委婉请求可以确立目标，纯咨询和外部资料不得改变当前范围。
        if _QUESTION.search(raw) and not _REQUEST.search(raw):
            # 未能区分咨询和请求时，保留疑问供模型澄清，不能把它当成已经生效的范围。
            if _BUSINESS.search(raw) and len(raw) <= 240:
                unresolved = raw
            continue
        ref = _REFERENCE.search(raw)
        if ref:
            reference = ref.group()
        # 区分业务关键词和“更新一下页面”等界面操作，避免覆盖上一条业务意图。
        if _BUSINESS.search(raw) and not re.search("更新(?:一下)?(?:页面|资料|文件|状态)", raw):
            candidate = scope + "。" + raw if scope and _APPEND.search(raw) else raw
            scope = candidate if len(candidate) <= 500 else ""
            unresolved = ""
            if not ref and not _APPEND.search(raw):
                reference = ""
        elif not _RESUME.search(raw):
            topics.append(raw[:36])
    if _RESET.search(text) or (_BUSINESS.search(text) and not _RESUME.search(text) and not _SKIP.search(text)):
        # 本次明确提出新任务时，避免复述旧目标及已经失效的编号。
        if not _RESET.search(text):
            return messages[-4:], text
        return [], text
    if not scope and not reference and not unresolved:
        # 未抽取出业务锚点时仍保留最近六轮，兼容普通知识问答。
        return messages[-12:], text
    if new_analysis and scope and _RESUME.search(text) and not _BUSINESS.search(text):
        text = "此前有效范围原文：" + scope.rstrip("。") + "。" + text
    if len(messages) <= 4:
        return messages, text
    summary = (f"历史摘要，仅供消解指代，不代表执行授权。范围原话：{scope}。"
               f"备注：{reference}。待澄清的咨询（不作为目标）：{unresolved}。"
               f"此前主题：{list(topics)}。预检记录数：{observations}")
    return [{"role": "user", "content": summary}, *messages[-4:]], text
