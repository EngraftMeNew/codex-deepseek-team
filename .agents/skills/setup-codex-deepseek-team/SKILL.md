---
name: setup-codex-deepseek-team
description: 在 Linux 或 WSL2 上安装、迁移、核验或排查 Codex 主导的 DeepSeek 协作环境。适用于配置原生 Codex CLI 的全局协作入口、复核权限与本机认证。日常项目的审查和开发由当前项目的协作规则处理。
---

先确认用户要操作的 Linux 主机与账户。安装以普通用户身份运行。若正在迁移，把公开仓库作为代码来源；每台机器都要分别配置认证。

1. 定位仓库。正常安装时，解析本 SKILL.md 的真实路径并向上寻找同时含有 `scripts/install.sh` 和 `review-auth.mjs` 的根目录。若只有单独复制的 skill，在用户的持久目录克隆 `https://github.com/EngraftMeNew/codex-deepseek-team.git` 并进入仓库。遵从用户选择的安装位置。
2. 阅读仓库根目录的 `README.md`。运行 `bash scripts/install.sh --check` 核对 Linux 隔离、Node、Codex 和已有注册。缺少系统软件时说明具体包名；保留现有用户的项目规则、其他 MCP 和登录。检查到同名的其他安装时先定位原安装并说明迁移方法。
3. 确认预检通过后运行 `bash scripts/install.sh`。脚本使用锁定的 DSH 依赖、创建本机路径配置、安装全局入口与本 skill。安装可以重复执行。
4. 运行 `bash scripts/install.sh --doctor` 和 `.venv/bin/python -m unittest discover -s tests`，记录是否有跳过及原因。模型测试使用本机模拟服务。若缺少 ChatGPT 登录或 DeepSeek 密钥，指导用户在自己的终端完成；避免读取、回显或把密钥写进聊天、README、Git 或 MCP 配置。
5. 告知用户从实际项目目录新开原生 `codex`。解释简单任务单独完成，值得独立复核时显示带目标和费用说明的确认框。可以先选「只用 Codex」验收。用户在该次确认框选择「启用外部协作」后才进行真实模型调用。
6. 排障从 README 的故障对照表入手。安装路径或 Node 版本变化后重新运行安装与自检。要移除本次安装的全局设置，执行 `bash scripts/install.sh --uninstall`，保留用户的本机登录与任务记录。

在完成回报中分别说明安装目录、哪一步经过实际验证，以及是否运行了有费用的真实协作。
