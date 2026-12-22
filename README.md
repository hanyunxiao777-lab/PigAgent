![PigAgent 种猪育种智能分析平台](docs/images/pigagent.svg)

# PigAgent

[界面预览](#界面预览) · [快速开始](#快速开始) · [示例数据](#示例数据) · [Agent 架构](#agent-架构) · [文档导航](#文档导航)

PigAgent 用于种猪育种分析。导入表型、系谱和芯片数据后，可以检查样本匹配情况、比较育种值评估模型，也可以按选留名额和配种限制生成候选名单。

> 这批猪有多少芯片样本能匹配到个体？先做基因型质控，再用 PCA 查看群体结构。

在对话中提出问题后，先查看分析方案。确认后，后台依次转换芯片格式、执行质控并计算主成分。报告列出过滤前后的样本数和位点数，散点图中的每个点都能对应到一个样本。也可以直接用表单提交分析，无需配置大模型。

## 界面预览

以下截图使用仓库中的合成数据。点击图片可查看原图。

### 对话工作台

每个对话可以关联不同的档案或任务。选择分析模式后，可以直接提问，也可以从质控、群体结构分析或综合选育开始。

[![PigAgent 对话工作台与分析快捷入口](docs/images/workspace.png)](docs/images/workspace.png)

### 档案预检

导入前可以预览原表、核对字段和性状单位。本例包含 60 头个体和 1 组芯片，60 个芯片样本均匹配到个体。

[![生长性状示例的原始表格和芯片匹配结果](docs/images/archive.png)](docs/images/archive.png)

### PCA 分析报告

本次计算使用 128 个位点，图中每个点代表一头猪。PC1 和 PC2 分别解释了 4.6% 和 4.0% 的变异。任务页支持展开报告和下载 JSON。

[![60 头模拟种猪的主成分分析散点图](docs/images/pca.png)](docs/images/pca.png)

## 快速开始

只想看界面时，在 `frontend` 目录运行 `npm ci` 和 `npm run build`，然后打开生成的 `PigAgent-demo.html`。演示页读取内置结果，不会提交计算。

运行完整网站需要 Python、Node.js、MySQL 和 Redis。基础分析可使用 Python 3.12 和 Node.js 24。以下命令从仓库根目录执行。

```sh
git clone https://github.com/hanyunxiao777-lab/PigAgent.git
cd PigAgent
python -m venv .venv
```

激活虚拟环境。Windows PowerShell 使用 `.venv\Scripts\Activate.ps1`，Linux 和 macOS 使用 `source .venv/bin/activate`。

### 1. 安装依赖

```sh
python -m pip install -r requirements-core.txt
python -m pip check
```

基础依赖适用于网站、芯片质控、PCA、GBLUP 和 rrBLUP。需要深度学习、梯度提升模型或向量检索时，另行安装 [完整依赖](requirements.txt)。

### 2. 配置服务

[config.example.ini](config.example.ini) 定义默认值。服务启动时读取用户目录下的 `~/.pigagent/config.ini`，其中只需列出要覆盖的项。也可通过 `PIGAGENT_CONFIG` 指定部署配置文件，此时不加载个人配置。单项环境变量优先，例如 `PIGAGENT_MYSQL_PASSWORD`。修改后重启后端和调度器。

| 配置节 | 用途与启用条件 |
| --- | --- |
| `[mysql]` | 账号、会话、档案和任务持久化。网站登录需要开启 |
| `[redis]` | 任务队列与报告缓存。提交计算需要开启，`database` 为数字库号 |
| `[llm]` | LLM 模型名、接口地址、访问密钥和请求超时。接入示例见下方 |
| `[retrieval]` | BGE-M3 与 BM25 混合检索。可用 `model_path` 指定已下载的模型目录 |
| `[milvus]` | 可选的远端向量集合。关闭时使用本地 NPZ 索引 |
| `[agent]`、`[scheduler]` | 对话动作上限、Trace 记录、计算名额、账号排队、租约与重试 |
| `[harness]` | [会话记忆与工具路由](docs/Agent.md#上下文与执行控制)、错误修正、限次重试和草案回读。默认按需调用 LLM 整理历史需求，可用 `task_state_enabled=false` 改用本地规则 |

**接入 LLM**

自然语言分析使用兼容 OpenAI Chat Completions 的接口。ReAct 需要模型支持工具调用和 JSON 格式的回答。在服务端配置文件中填写以下参数，`base_url` 使用服务提供方给出的 API 根地址，保留所需的版本路径。

```ini
[llm]
model = your-model-id
base_url = https://llm.example.com/v1
key =
timeout = 60
```

模型名和地址也可通过 `PIGAGENT_LLM_MODEL`、`PIGAGENT_LLM_BASE_URL` 设置。密钥按 `LLM_API_KEY`、`PIGAGENT_LLM_KEY`、`[llm] key` 的顺序读取。保留空配置时可使用表单、控制命令和本地字段识别。

使用自然语言时，问题、部分上下文、汇总观察及获准引用的知识片段可能发送给 LLM 并产生费用。字段识别与知识引用各有独立的授权选项。

**连接 MySQL 和 Redis**

Python 依赖包含数据库客户端。运行完整网站需先启动 MySQL 和 Redis，创建 MySQL 基础库，例如 `CREATE DATABASE pigagent CHARACTER SET utf8mb4;`。应用账号需有权创建和访问按账号派生的业务库，也可由管理员预建并授权。具体规则见[账号与数据归属](docs/后端.md)。

将下面的配置写入用户目录下的 `~/.pigagent/config.ini`，按实际服务修改地址和账号。下例使用本地服务，连接密码分别通过 `PIGAGENT_MYSQL_PASSWORD` 和 `PIGAGENT_REDIS_PASSWORD` 提供。

```ini
[mysql]
enabled = true
host = 127.0.0.1
port = 3306
username = pigagent
database = pigagent

[redis]
enabled = true
host = 127.0.0.1
port = 6379
username = default
database = 0
```

### 3. 启动接口和调度器

后端和调度器分别在两个终端运行，使用相同的虚拟环境、配置和数据目录。首次运行或数据库结构变更后，先迁移 Django 表，再启动接口。

```sh
python manage.py migrate
python -m uvicorn backend.asgi:application --host 127.0.0.1 --port 8000
```

在另一个终端启动常驻调度器。

```sh
python manage.py run_dispatcher
```

### 4. 启动前端

在第三个终端中执行以下命令。

```sh
cd frontend
npm ci
npm run dev
```

打开 [http://127.0.0.1:5173/](http://127.0.0.1:5173/) 注册并登录。浏览器使用同源路径 `/api/v1/`，开发代理由 [vite.config.js](frontend/vite.config.js) 配置，默认转发至 `http://127.0.0.1:8000`。启动 Vite 前可设置 `PIGAGENT_BACKEND` 调整后端地址。

生产部署时，在 `frontend/` 下执行 `npm run build` 生成 `dist/` 和离线演示页。注册开关 `PIGAGENT_SIGNUP`、HTTPS 和反向代理配置见[后端部署说明](docs/后端.md)。

在“数据档案”中选择“生长性状与群体结构”示例，确认并运行配套方案后，即可在“分析任务”中查看 PCA 散点图。

## 示例数据

[示例目录](examples/scenarios/)包含 10 组业务场景，原始表格和分析参数放在一起。首次使用可以从下面三组开始。

| 场景 | 可以核对的结果 |
| --- | --- |
| [芯片质量控制](examples/scenarios/04_quality/) | 48 个样本、96 个位点经过过滤后保留 47 个样本、95 个位点。查看过滤原因及 PCA 坐标。 |
| [肉质性状模型比较](examples/scenarios/05_meat/) | 在相同的 24 头验证个体上比较 GBLUP 和 rrBLUP。相关系数较高的模型，预测误差也可能更大。 |
| [综合育种全流程](examples/scenarios/10_full_chain/) | 从两组芯片对齐开始，依次完成填充、评估、选留和选配。首次运行缺少后备需求取整规则，补交后只需重算受影响的步骤。 |

合成数据用于演示操作和复核计算，不能据此判断模型在实际猪群中的表现。

## Agent 架构

主管 Agent 按用户目标分派任务。育种问答、数据质控、基因分析、模型评估和选种选配分别由五个专业 Agent 处理。每个 Agent 可以补查资料、核对结果，必要时请求其他角色复核。

| 阶段 | 处理方式 |
| --- | --- |
| [预检](pig_agent/agent/orchestration/graph.py) | LangGraph 按任务依赖安排检查。缺少选配参数时，仍可先查看芯片质控结果。 |
| [计划](pig_agent/agent/planning/planner.py) | 将目标展开为计算步骤，列出所需数据、参数和依赖。确认时固定档案版本和策略版本。 |
| [计算](pig_agent/agent/runtime/) | Redis 排队，调度器将就绪步骤交给 Worker。修订方案时核对输入和已有产物，只重算受影响的分支。 |
| [复核](pig_agent/agent/evidence.py) | 根据原始报告核对指标、分母与单位。查看一条结论时，可以追溯到对应的模型、数据版本和计算步骤。 |

## 文档导航

- [Agent 如何规划和执行任务](docs/Agent.md)
- [模型比较、重训和历史偏好](docs/Agent-trials-memory.md)
- [业务策略、复核规则和插件接口](docs/decision-rules-and-plugins.md)
- [后端服务、账号隔离与任务调度](docs/后端.md)
- [前端组件与运行进度](docs/前端.md)
- [配置、数据目录与命令行检索](docs/configuration.md)
