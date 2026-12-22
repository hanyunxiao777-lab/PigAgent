"""角色权限只做交集。新增工具未经登记时默认不可用。"""

from pig_agent.agent.contracts import DIALOGUE_TOOLS
from pig_agent.platform_core.policy import PolicyLayer, decide

ALLOWED = {route: {spec.id for spec in DIALOGUE_TOOLS if route in spec.routes}
           for route in ("knowledge", "inspect", "planning", "review", "diagnosis")}

GUIDANCE = {
    "knowledge": "仅回答知识与能力问题，不推断当前档案、方案或运行。",
    "inspect": "仅检查当前档案与缺件，不生成草案。",
    "planning": "按原文核对全部目标和依赖，未明确的目标先澄清。",
    "review": "只读核查绑定运行，区分实测结果和推测。",
    "diagnosis": "先核实运行与失败根因，再按当前授权提出修订。",
}


def restrict(tools, route):
    if route is None:
        return tools
    layer = PolicyLayer(route, allowed=frozenset(ALLOWED[route]))
    return [tool for tool in tools if decide(tool["function"]["name"], [layer]).allowed]
