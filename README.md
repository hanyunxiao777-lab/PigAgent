![PigAgent 种猪育种智能分析平台](docs/images/pigagent.svg)

# PigAgent 种猪育种智能分析平台

PigAgent 将表型、系谱和基因型数据整理成同一批次的个体档案。你可以用自然语言提出育种问题，核对分析方案，再逐步查看计算结果。

[Agent 架构](#agent-架构) · [界面预览](#界面预览) · [快速开始](#快速开始) · [项目目录](#项目目录)

> 这批猪的芯片都能匹配到个体吗？先做基因型质控，再用 PCA 看看群体结构。

以[生长性状与群体结构](examples/scenarios/01_growth/)为例，导入预检会核对个体号与芯片样本号。确认方案后，系统依次完成群体划分、格式转换、基因型质控和主成分分析。打开报告即可查看每个个体在前两个主成分上的位置。

## Agent 架构

![PigAgent ReAct 全流程，涵盖用户提问、工具观察、方案授权、并发计算、检查点与补件续跑](docs/images/react-workflow.svg)

| 环节 | 处理方式 |
| --- | --- |
| 对话与检索 | LLM 根据问题和当前档案选择动作，读取工具返回的观察，继续追问、回答或起草方案。知识库通过 BGE-M3 稠密向量与 BM25 关键词混合检索相关资料。 |
| 方案与授权 | 控制器固定输入版本，把分析目标展开为有向无环图（DAG）。用户可选手动、智能推荐或自动分析模式。自动启动需要用户对本次方案明确授权。 |
| 计算与交付 | Redis 按账号公平排队，Worker 并发执行依赖已满足的步骤。6 类工作流覆盖 16 项专业工具，计算结果由工具生成。 |
| 复核与续跑 | 质控或模型评价未达设定门槛时，相关下游暂停，独立分支继续。用户可先查看已有报告，补件后核对哪些结果可以复用。 |

深入了解 [ReAct 动作与检查点](docs/Agent.md) · [Django 接口与任务调度](docs/后端.md) · [Vue 组件与状态管理](docs/前端.md)

## 界面预览

以下截图来自运行中的 Vue 工作台，使用仓库内的合成示例数据。

### 对话工作台

每个对话可以关联不同的档案或任务。选择分析模式后，可以直接提问，也可以从质控、群体结构分析或综合选育开始。

![PigAgent 对话工作台与分析快捷入口](docs/images/workspace.png)

### 档案预检

导入前可以预览原表、核对字段和性状单位。本例包含 60 头个体和 1 组芯片，60 个芯片样本均匹配到个体。

![生长性状示例的原始表格和芯片匹配结果](docs/images/archive.png)

### PCA 分析报告

本次计算使用 128 个位点，图中每个点代表一头猪。PC1 和 PC2 分别解释了 4.6% 和 4.0% 的变异。任务页支持展开报告和下载 JSON。

![60 头模拟种猪的主成分分析散点图](docs/images/pca.png)

## 快速开始

**浏览演示**　下载仓库后，用浏览器打开 [frontend/PigAgent-demo.html](frontend/PigAgent-demo.html) 即可浏览合成档案、知识资料和示例报告。离线演示使用内置结果，刷新后恢复初始状态。

**运行完整网站**　准备 Python 3.13、Node.js 24、MySQL 和 Redis。后端采用 Django 与 Django REST Framework，前端采用 Vue 3 与 Vite。先克隆仓库，后续每个终端都从项目根目录开始。

```sh
git clone https://github.com/hanyunxiao777-lab/PigAgent.git
cd PigAgent
```

### 1. 安装依赖

在独立的 Python 环境中安装依赖。

```sh
python -m pip install -r requirements.txt
python -m pip check
```

可以先用合成表格查看字段匹配结果，此命令无需数据库或模型密钥。

```sh
python -X utf8 -m pig_agent.agent map-columns examples/scenarios/01_growth/animals.csv --registry examples/scenarios/01_growth/traits.json
```

### 2. 配置服务

[config.ini](config.ini) 定义默认值。服务启动时读取用户目录下的 `~/.pigagent/config.ini`，其中只需列出要覆盖的项。也可通过 `PIGAGENT_CONFIG` 指定部署配置文件，此时不加载个人配置。单项环境变量优先，例如 `PIGAGENT_MYSQL_PASSWORD`。修改后重启后端和调度器。

| 配置节 | 用途与启用条件 |
| --- | --- |
| `[mysql]` | 账号、会话、档案和任务持久化。网站登录需要开启 |
| `[redis]` | 任务队列与报告缓存。提交计算需要开启，`database` 为数字库号 |
| `[llm]` | LLM 模型名、接口地址、访问密钥和请求超时。接入示例见下方 |
| `[retrieval]` | BGE-M3 与 BM25 混合检索。可用 `model_path` 指定已下载的模型目录 |
| `[milvus]` | 可选的远端向量集合。关闭时使用本地 NPZ 索引 |
| `[agent]`、`[scheduler]` | 对话动作上限、计算名额、账号排队、租约与重试 |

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

**连接 MySQL 和 Redis**

Python 依赖包含数据库客户端。运行完整网站需先启动 MySQL 和 Redis，创建 MySQL 基础库，例如 `CREATE DATABASE pigagent CHARACTER SET utf8mb4;`。应用账号需有权创建和访问按账号派生的业务库，也可由管理员预建并授权。具体规则见[账号与数据归属](docs/后端.md)。

在服务端的个人配置或部署配置中填写连接信息。下例使用本地服务，连接密码分别通过 `PIGAGENT_MYSQL_PASSWORD` 和 `PIGAGENT_REDIS_PASSWORD` 提供。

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

两个进程需使用相同的 Python 环境、配置和数据根目录。首次运行或数据库结构变更后，先迁移 Django 表，再启动接口。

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

### 5. 运行第一个示例

1. 打开“数据档案”，在内置示例中选择“生长性状与群体结构”，预检并确认导入。
2. 在档案详情载入示例方案，点击“检查工作流与缺件”，核对参数后生成并确认方案。在“分析任务”查看步骤报告和 PCA 散点图。
3. 从档案或任务新建关联对话。用 `/plan` 起草方案、`/show` 查看方案、`/status` 查询进度。需要补充条件时，已完成的结果可先行查看。
4. 在“知识库”中选择内置资料或上传自己的文档。重建将替换当前账号的索引，请一次选全需要的材料。

使用自然语言时，问题、部分上下文、汇总观察及获准引用的知识片段可能发送给 LLM 并产生费用。字段识别与知识引用各有独立的授权选项。

## 项目目录

| 位置 | 内容 |
| --- | --- |
| [backend/](backend/) | Django 配置、路由和部署入口，`api/` 提供账号、数据和任务接口 |
| [frontend/](frontend/) | Vue 工作台，`src/views/` 存放业务页面，`src/components/` 存放通用组件 |
| [pig_agent/agent/](pig_agent/agent/) | `ingestion/` 导入与核对，`dialogue/` 对话与检索，`planning/` 方案编排，`workflow/` 前置条件与检查点，`diagnostics/` 诊断与建议，`runtime/` 调度和执行 |
| [pig_agent/domain/](pig_agent/domain/) | 个体档案、性状字典、表格、基因型和快照 |
| [pig_agent/tools/](pig_agent/tools/) | 16 个分析工具和命令行入口 |
| [pig_agent/clients/](pig_agent/clients/) | LLM、MySQL、Redis、Milvus 客户端 |
| [pig_agent/paths.py](pig_agent/paths.py) | 统一定位配置、公共资源和账号工作区 |
| [examples/](examples/) | [10 个业务场景](examples/scenarios/)、[3 个入门示例](examples/tutorials/)和[知识文档](examples/knowledge/)，由 [library.json](examples/library.json) 登记 |
| [docs/](docs/) | Agent、后端与前端的架构说明 |
| [config.ini](config.ini) · [requirements.txt](requirements.txt) · [manage.py](manage.py) | 运行参数、Python 依赖和 Django 管理入口 |

## 文件与账号

默认数据位置为操作系统用户目录下的 `~/.pigagent/`。Windows 对应 `%USERPROFILE%\.pigagent\`。设置 `PIGAGENT_HOME` 可调整整个目录，设置 `PIGAGENT_WORKSPACE` 可单独指定下方的 `data/` 路径。各目录按需创建。

```text
.pigagent/
├── config.ini
└── data/
    ├── system/                       Django 运行文件和调度器锁
    ├── cli/                          命令行档案、索引和日志
    └── users/<账号标识>/
        ├── uploads/                  表格、芯片、字典和知识原文
        ├── datasets/<批次号>/         原件 raw/ 和版本快照 versions/
        ├── runs/<运行号>/             各次计算的报告和产物
        ├── knowledge/                个人检索索引
        ├── logs/                     账号运行日志
        └── .locks/                   导入、对话和建库互斥锁
```

账号由 Django 的稳定主体编号识别。每个对话独立保存消息，通过批次号和运行号引用同一账号的材料。业务库与文件工作区需要配套备份，恢复时保持工作区路径一致。切换业务库时应指定独立的数据根目录。

## 命令行知识检索

首次建库可以显式下载 BGE-M3，后续检索复用模型缓存。命令行索引与网站账号的索引相互独立。

```sh
python -X utf8 -m pig_agent.agent kb-build examples/knowledge/公开育种案例.md examples/knowledge/育种记录演练.md examples/knowledge/育种计算练习.md --download-model
python -X utf8 -m pig_agent.agent search "料重比"
```

使用 `python -m pig_agent.agent --help` 和 `python -m pig_agent.tools --help` 查看命令。支持 GPU 的模型优先使用可用 GPU，缺少相应后端时回退 CPU。可通过 `PIGAGENT_DEVICE=cpu` 指定 CPU。命令行选择指数的默认权重文件位于 `data/cli/inputs/index_weights.json`，网站方案独立指定权重。
