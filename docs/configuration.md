# 配置与数据目录

[返回首页](../README.md)

配置默认值见 [config.example.ini](../config.example.ini)。保留旧版根目录 config.ini 的用户可以继续使用原配置。设置 PIGAGENT_CONFIG 后只读取默认值和指定文件。环境变量优先级最高。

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
