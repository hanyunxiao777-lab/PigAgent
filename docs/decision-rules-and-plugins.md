# 专业决策规则与能力插件

## 方案约束

通过工作流目录 `pig_agent.agent.workflow.registry.catalog()` 查看当前进程声明的能力、规则和适用范围。将需要的规则写入任务的 `review`。例如下列片段仅用于同时包含最终质控与模型比较的计划，数值只演示格式。

```json
{"review":{"min_sample_retention":0.9,"warn_min_coverage":0.8}}
```

系统不代填企业阈值。缺少目标节点、未知规则、布尔值、非有限值或越界会拒绝编译。头数和性状数使用正整数，相关系数允许 −1 至 1，比例使用 0 至 1，包含边界。达到阈值即通过。

|规则|计算口径|不满足或无法计算|
|---|---|---|
|min_sample_retention|最终质控保留样本数 / 输入样本数|阻断|
|min_variant_retention|最终质控保留位点数 / 输入位点数|阻断|
|min_best_correlation|共同验证集中可用相关系数的最大值|阻断|
|warn_min_coverage|各模型已覆盖验证个体数 / 验证个体数，取最低值|警告|
|max_unresolved_rate|未解决基因型数 / (已填充数 + 未解决数)，限制上界|部分可用|
|min_index_coverage|有指数评分的候选头数 / 候选头数|阻断|
|min_litter_fulfillment|已分配窝数 / 目标窝数|部分可用|
|min_common_heads|共同验证个体头数|阻断|
|min_common_coverage|共同验证个体头数 / 全部验证个体头数|部分可用|
|min_trait_count|实际绑定模型的性状数，不代表经济权重有效性|阻断|
|max_selection_rate|入选头数 / 本次候选总头数，限制上界|阻断|
|min_selection_fulfillment|入选头数 / 公母目标名额之和，无名额时无法计算|部分可用|
|min_sires|已分配窝数的不同公猪头数|阻断|
|max_sire_share|单头公猪最大分配窝数 / 已分配窝数，限制上界|阻断|
|max_expected_inbreeding|已配对亲本的系谱 A 值除以二，或直接使用 A/2，取最大值，限制上界|阻断|

## 业务策略管理

在任务页起草方案时，选择档案和目标，展开「业务策略管理」。填写策略标识、猪场、品系、阈值和原因，发布后点击采用已发布版本，再预检并确认。策略按账号隔离，档案号和目标由服务端匹配。猪场和品系由用户标注，系统不从原始数据推断归属。手动模式使用 manual 目标。策略是显式选用的，未选用时仍按原有规则运行。自动预授权暂不含策略版本，使用策略时须显式确认。

GET /api/v1/policies/ 查询各策略最新状态和规则定义。GET /api/v1/policies/{id}/ 查看历史。首次向 /api/v1/policies/{id}/ 提交 POST 时可参考以下示例，档案号须属于当前账号。

```json
{"action":"publish","expected_version":0,"scope":{"farm":"示例场","line":"一系","dataset_id":"DS_000001","goal":"qc"},"review":{"min_sample_retention":0.9},"reason":"示例阈值，仅演示格式"}
```

更新时提交完整阈值和原范围，expected_version 使用当前版本。停用提交 disable 和变更原因，恢复提交 restore、历史版本 source 和原因，两者都要指定 expected_version。恢复会追加新版本。规则定义已变化时须重新发布。策略更新会使未确认的旧版草案失效，已启动运行沿用确认快照。

预检和起草请求均可在 settings 中加入 `"policy":{"id":"farm-a","version":1}`。任务 review 可追加或收紧阈值。修改方案时可更新引用，显式传入 `"policy":null` 可移除引用并重新确认。不可用的计算步骤或不兼容的亲缘尺度会在预检中提示。数据库初始化时由现有 MySQL 适配器创建 breeding_policies 表。

分母为零时记录 NO_METRIC。缺少相关系数的模型不参与最佳值竞争，全部缺失时也记录 NO_METRIC。比较门槛不会替代实际用于决策的模型核验。规则只处理成功发布的结果，工具失败和审批限制仍由原流程处理。多条规则逐项保留，按阻断、部分可用、警告、通过的顺序与专业复核合并。只有阻断会禁止下游使用与发布，独立分支仍可执行。运行状态描述交付进度，业务使用范围看步骤 verdict 和 business。

计划节点保存 decision_rules 和 capability，两者随节点签名影响缓存复用。准备运行和工作进程领取时校验计算插件绑定，证据导出时从报告复算规则。旧计划没有版本绑定，升级后建议重新编译。修改指标算法时提升规则版本，修改计算或角色实现时提升相应版本。

## 扩展方式

插件属于受信任的服务端 Python 代码。部署前审查，变更后重启进程。请求仅能引用已注册标识，不支持上传脚本、导入路径或运行时热加载。注册表限制调度权限，不能隔离恶意 Python 代码。

- 角色在 `domains/breeding/plugins.py` 的 AGENTS 中添加 AgentPlugin。扩展角色实现 run(job)、secondary(ctx)、assess(job, result) 和 contradiction(job, result)。补查返回字典，裁决返回级别和非空原因，冲突检查明确返回 False 才可放行。五个内置角色沿用已有集中复核。新增角色默认使用已绑定档案的只读任务，规则路由和业务目标授权另行声明。
- 补查在 INSPECTIONS 添加 InspectionPlugin，可参考 label_gaps。指定调用角色、empty / trait / goal 输入类型、聚合处理函数、可咨询角色 peers 和是否允许同伴复查 peer_check。输出仅允许非负整数、布尔值或缺失值。全局和角色禁用策略及调用次数继续生效。对新证据的业务冲突判定须另行声明。
- 正式计算在 tool_catalog.py 登记归属与入口，角色实现 execute 和 review_result。同步接入计划编译、参数契约、产物与事实核验。仅注册名称不会授予模型执行权限。
- 阈值在 decision_rules.py 中登记 Threshold、METRICS 和适用节点 TARGETS。输入只允许传数值，运算符限 ge / le。需要新增跨步骤依赖时在 attach 中明确添加，并检查依赖图。
