"""Composition root for trusted breeding capabilities. No request-supplied import paths."""
from operator import methodcaller
from pig_agent.platform_core.plugins import AgentPlugin, Capabilities, InspectionPlugin
from .tool_catalog import CALCULATIONS


def agent(name, description, check):
    return AgentPlugin(name, "pig_agent.agent.specialists." + name, description, check, custom_review=False)


AGENTS = (
    agent("knowledge", "育种问答，检索文献，核对原文是否支持回答，缺证据时说明", "来源章节"),
    agent("quality", "表型、系谱与数据质量，区分真实极端值与错误，只给校正建议", "各表拒绝和冲突计数"),
    agent("genomics", "基因型覆盖、芯片质控、填充与PCA，核对样本与缺件", "芯片组匹配数"),
    agent("modeling", "按性状筛选模型，检查训练条件，不能把候选当验证结果", "各性状有效标签个体数"),
    agent("breeding", "遗传评估、选留选配、淘汰更新，检查约束和缺件", "实测个体系谱覆盖"),
)


def inspection(name, description, schema, *roles, peers=(), peer_check=False):
    def invoke(data, **values):
        return methodcaller(name, **values)(data)
    return InspectionPlugin(name, description, schema, roles, invoke, peers=peers, peer_check=peer_check)


def label_gaps(data, trait):
    counts = data.phenotype(trait)
    return dict(total_heads=counts["total_heads"], valid_heads=counts["valid_heads"],
                no_record_heads=counts["heads_without_records"],
                recorded_without_valid_heads=counts["recorded_heads"] - counts["valid_heads"])


INSPECTIONS = (
    InspectionPlugin("label_gaps", "区分没有测定记录和有记录但无有效标签的个体头数", "trait",
                     ("quality", "modeling"), label_gaps, peers=("quality", "modeling"), peer_check=True),
    inspection("sources", "当前检索的章节和非空片段计数", "empty", "knowledge",
               peers=('quality',)),
    inspection("phenotype", "指定性状的头数、观测条数、缺失和单位种类", "trait", "quality", "modeling", "breeding",
               peers=('quality', 'modeling', 'breeding', 'knowledge'), peer_check=True),
    inspection("pedigree", "有测定记录个体的亲本覆盖", "empty", "quality", "breeding", "modeling",
               peers=('quality', 'breeding', 'modeling'), peer_check=True),
    inspection("chips", "芯片组样本记录关联统计，未按个体去重", "empty", "genomics", "quality",
               peers=('genomics', 'quality', 'modeling'), peer_check=True),
    inspection("eligibility", "按有效标签头数核对候选模型最低要求，不代表验证通过", "trait", "modeling",
               peers=('quality', 'breeding', 'knowledge'), peer_check=True),
    inspection("requirements", "重查已分配目标的阻断和待确认规则数", "goal", "genomics", "breeding",
               peers=('quality', 'modeling', 'breeding', 'genomics')),
)


CAPABILITIES = Capabilities(AGENTS, CALCULATIONS.values(), INSPECTIONS)
