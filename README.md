# Codex + DeepSeek 多智能体协作

在自己的项目目录里运行 `codex`。日常任务由当前 Codex 会话完成。遇到证据冲突、反复排查仍有多个解释，或错误判断会带来较大返工时，Codex 会说明需要 DeepSeek 独立验证的问题，向你申请本次协作。你批准后，两者可以并行工作，报告回到发起任务的 Codex 对话。

| 角色 | 职责 | 费用与权限 |
| --- | --- | --- |
| 当前 Codex 会话 | 判断是否值得复核，分配任务，继续处理可以独立推进的部分，在原项目验收结果 | 使用当前 Codex 登录 |
| DeepSeek 副手 | 从独立角度审查证据，也能直接给 Codex 执行代理派发验证或实现任务 | 使用自己的 DeepSeek API 额度。Linux 将项目挂载为只读 |
| 外部 Codex 执行代理 | 接受主会话或副手的单项委派，返回报告与变更位置 | 使用本机已保存的 ChatGPT 登录与相应套餐额度。写任务在单独工作区执行 |

一次批准对应当前连接的一项任务，主会话可以按需追加副手和执行代理。调度器不设置固定数量上限，API、套餐和主机资源仍会影响实际并发。安装、日常启动和下文的自检都不会启动付费复核。

## 1. 准备 Linux 主机

已验证环境为 WSL2 上的 Ubuntu 24.04 x86_64、Python 3.12.3、Node.js 24.22.1 和 Codex CLI 0.174.0。其他 Linux 发行版需要等效的软件包，并允许当前用户创建 bubblewrap 所需的命名空间。复核需要 bubblewrap 的 `--ro-bind-fd`，可写 Git 任务还使用 `--bind-fd` 创建独立工作区。WSL 请在 Linux 终端和 Linux 文件系统内安装。

在 Ubuntu 或 Debian 上安装基础工具。需要 Python 3.11 及以上以及对应的 venv 模块。

```bash
sudo apt-get update
sudo apt-get install -y git curl ca-certificates python3 python3-venv bubblewrap rsync netcat-openbsd
```

DSH 需要 Node.js **24.9.0 或更新版本**。已有合适版本和 npm 时可直接安装 Codex。若需要安装 Node，可用 nvm。在尚未安装 nvm 的 Bash 用户账户执行第一行，已有 nvm 的账户直接加载自己的 nvm 并选择版本。[nvm 安装说明](https://github.com/nvm-sh/nvm#installing-and-updating)

```bash
git clone --depth 1 --branch v0.40.3 https://github.com/nvm-sh/nvm.git "$HOME/.nvm"
export NVM_DIR="$HOME/.nvm"
. "$NVM_DIR/nvm.sh"
nvm install 24.22.1
nvm use 24.22.1
```

使用手动克隆的 nvm 时，将上面的 `export NVM_DIR` 和加载 `nvm.sh` 两行加入你的 Bash 启动文件，以便新终端也能找到 Node 和 Codex。用当前用户安装已验证的 Codex CLI，并选择 **Sign in with ChatGPT** 登录。[Codex CLI 官方文档](https://developers.openai.com/codex/cli/)

```bash
npm install -g @openai/codex@0.174.0
codex --version
codex login
codex login status
```

执行代理会检查 `codex login status` 是否报告 ChatGPT 登录。已经使用 ChatGPT 登录的机器可直接沿用。无浏览器的主机可在 `codex login --help` 查看当前 CLI 支持的登录方式。

## 2. 安装全局入口和 skill

选一个会长期保留的目录。以下命令只克隆公开代码，不需要 GitHub 账户或访问令牌。

```bash
mkdir -p "$HOME/.local/share"
git clone https://github.com/EngraftMeNew/codex-deepseek-team.git "$HOME/.local/share/codex-deepseek-team"
cd "$HOME/.local/share/codex-deepseek-team"

bash scripts/install.sh --check
bash scripts/install.sh
bash scripts/install.sh --doctor
```

脚本需要联网下载依赖。Python 依赖版本记录在 `requirements.txt`，DSH 固定为 `0.2.2-rc.5`，npm 使用随仓库提供的锁文件安装。运行环境和本机路径在安装时生成。脚本以普通用户运行，只有安装系统软件需要管理员权限。

| 位置 | 安装内容 |
| --- | --- |
| 安装目录的 `.venv/`、`runtime/node_modules/`、`runtime.json` | Python 与 DSH 依赖，以及本机 Node、DSH、Codex 的可执行路径 |
| `${CODEX_HOME:-$HOME/.codex}/config.toml` | 注册名为 `wsl_team` 的本地 MCP 服务。配置只写所需环境变量的名称 |
| 同一 Codex 目录的 `AGENTS.md` | 写入按需协作规则。如果已有非空的 `AGENTS.override.md`，写入优先级更高的文件 |
| `~/.agents/skills/setup-codex-deepseek-team` | 指向仓库中安装与排障 skill 的链接；相同内容的手动副本也可使用 |
| 安装目录的 `.state/` | 首次使用时创建的本地任务板、报告、日志和工作区记录 |

安装器用 `wsl-team:begin` 和 `wsl-team:end` 标记自己维护的配置段。重复安装可刷新这些段并保留其他 MCP 和用户规则。若已有手工注册的同名服务，预检会提示你先核对来源。

## 3. 在本机配置 DeepSeek 密钥

在运行 Codex 的 **同一个 Bash 终端** 执行下列命令。提示出现后输入密钥并回车，输入不会回显。这种方式只对当前终端及其子进程有效，新终端需要重新设置。

```bash
read -rsp 'DeepSeek API key: ' DEEPSEEK_API_KEY
printf '\n'
export DEEPSEEK_API_KEY
```

也可使用本机已有的 DSH 凭据管理。受信任的启动进程依次检查 DSH 凭据库、启动环境、项目根目录的 `.env`、DSH 主目录的 `.env`，只选取用于本次请求的 `DEEPSEEK_API_KEY`。DSH 凭据库应归当前用户所有，权限为 `600`。如果已有凭据库，里面的同名条目优先于终端设置。使用自定义服务地址时，在启动 Codex 前设置 `DEEPSEEK_BASE_URL`，确认该端点可以接收你的 DeepSeek 凭据。正常安装无需复制任何机器上的登录文件。

**模型与思考强度。** 调度器采用 DSH 的 ACP 配置。锁定版本的内置路由是 `deepseek-official / deepseek-flash`。在无个人覆盖的本地模拟端点上，实际请求的模型字段为 `deepseek-v4-flash`，开启 thinking，`output_config.effort` 为 `high`。托管服务如何映射模型别名，以及用户已有的 ACP 配置，都会影响真实调用。仓库没有固定日期为 1017 的模型快照。[DeepSeek Harness 上游](https://github.com/deepseek-ai/deepseek-harness)

## 4. 从任意项目使用

切换到平常写代码的项目并新开 Codex。在 Git 仓库子目录启动时，复核范围是仓库根目录；在普通目录启动时，使用该目录。如果从主目录启动，调用 `start_deputy` 时用 `project_dir` 指定当前要处理的子项目。确认框会显示解析后的项目目录，后续复核和执行代理共用这个范围。

```bash
mkdir -p "$HOME/src/example-project"
cd "$HOME/src/example-project"
codex
```

可以用这两条指令分别体验独立处理和协作确认。

- **独立处理**：「解释这个目录里的构建命令，只用 Codex。」当前会话直接回答。
- **申请复核**：「请让 DeepSeek 独立复核这个改动。重点检查两个任务同时完成时会不会重复写入，并告诉我依据。」确认框会列出本次工作目录、任务目标、复核问题和计费提示。选择「只用 Codex」或取消，外部任务数为零。选择「启用外部协作」，开始使用相应额度。

若要让另一台 Linux 机器上的 Codex 帮你搭建，可在该机克隆本仓库，从仓库目录启动 Codex，输入下面这句话。仓库内的 skill 可直接发现；完成安装后，在其他项目也能使用。[查看安装 skill](.agents/skills/setup-codex-deepseek-team/SKILL.md)

> 使用 $setup-codex-deepseek-team，在这台 Linux 上安装 Codex 和 DeepSeek 的按需协作入口。保留我已有的 Codex 配置。完成后运行自检和本地集成测试，告诉我怎样从自己的项目启用协作。

### 报告如何回到当前对话

1. Codex 通过标准输入输出上的 MCP 调用 `start_deputy`。只有交互客户端收到用户的明确选择，才会创建授权。工具返回本次 `run_id` 和首个副手的任务编号，主会话随即可以继续工作。
2. 调度器用 ACP（Agent Client Protocol）与 DSH 进程交换消息，接收其输出片段。DeepSeek 经本次复核专用的 Unix socket 连接到任务板，可以派出执行代理并查询它们的结果。Codex 主会话也可以并行派工。
3. 调度器将任务状态和最终报告写入本地 SQLite。主会话调用 `team_status` 或 `wait_team_result` 把报告读回当前对话，再根据代码和测试决定是否采纳。一次等待最长 30 秒。模型之间没有共享聊天历史，DeepSeek 的逐 token 输出也不会自动刷进 Codex 界面。
4. 主会话验收后调用 `close_collaboration`；用户中止时使用 `cancel_running=true`。断开连接会撤销本次授权，异常退出时最迟在最后一次续期后 60 秒失效。新任务重新确认。

## 5. 验证和处理结果

以下测试可以在准备好依赖后运行。它们使用真实 Linux 只读挂载与 DSH、本地模拟模型服务、虚构密钥和替身 Codex 工作进程。无需提供真实密钥或购买 API 用量。

```bash
cd "$HOME/.local/share/codex-deepseek-team"
bash scripts/install.sh --doctor
.venv/bin/python -m unittest discover -s tests -v
```

完整的 Linux 验收应看到测试通过且没有 `skipped`。覆盖的场景包括原项目写入被拒、凭据文件隔离、两条派发路径、跨会话授权、启动失败、取消准备中的副本、截止与重试，以及安装器保留现有配置。要验证自己的服务路由和套餐，在一个测试项目按第 4 步批准一次真实协作，再查看两方的报告。

- **只读边界。** DeepSeek 看见的原项目位于 `/workspace`。根目录的 `.env`、DSH 凭据库及其 dotenv 已隔离。其他普通项目文件仍属于复核输入，项目内的历史和自行命名的秘密文件也可能被读到。选择供复核的目录时要考虑这些内容。启动器按打开的文件描述符校验并挂载同一对象。编辑器在启动期间原子替换文件、使已选对象失去目录项时，启动器会重新校验整套挂载，最多重试一次。DeepSeek 进程启动后不会因这项重试而重复运行。启动前会再核对凭据文件及其在其他只读挂载内的遮蔽位置。使用项目目录别名的绝对链接也可在顶层和嵌套目录访问。
- **Linked worktree 的差异。** 在这类工作区，Git 元数据位于其他目录。做差异审查时，由主 Codex 选取相关文件的暂存或未暂存 diff，检查内容后通过 `start_deputy` 或 `start_deepseek_review` 的 `git_diff` 参数交给 DeepSeek。首次确认框会提示附带补丁。它是派发时的快照；工作区后续变化需要重新取 diff。缺少关键差异时，副手可让已获授权的只读执行代理核实。复核环境内直接运行 `git status` 仍依赖可见的 Git 元数据。
- **写入结果。** 有提交的 Git 项目从已提交的 `HEAD` 创建独立 worktree，尚未提交的改动不会带入。宿主 Git 禁用 hooks，负责登记 worktree 和准备检出输入。实际检出及所需转换器运行在无网络的隔离环境，Git 对象和索引只读，只有新 worktree 可以接收持久写入。需要下载对象或依赖仅在用户主目录可用的必需转换器时，准备失败并清理此次 worktree 和分支。普通目录使用 rsync 建副本，复制时跳过 `.env`、DSH 凭据文件及指向项目外的链接。当任务目录位于工作区内时，副本在工作区外的私有临时目录创建。报告的 `worktree` 字段给出结果位置，由主会话检查并整合。隔离检出支持用户 Git 配置中以绝对路径指定的 `core.attributesFile`。仓库配置指定其他外部属性文件时，准备阶段会报错，可将规则放入 `.gitattributes` 或 `info/attributes`。使用本地共享对象库时，启动器会为这次提交准备独立的只读对象包。若 Git 未能解除 worktree 登记，启动器会保留分支，并在任务日志中记录恢复位置。
- **失败与重试。** 执行任务期限为 600 秒，副手复核为 900 秒。普通重复派发保持幂等。授权仍有效时，主会话可向 `retry_job` 传入 `job_id` 和 `run_id` 重试指定的失败尝试，新尝试有独立编号和期限。首个副手启动失败会直接关闭本次授权。
- **查历史。** 在原项目目录运行以下命令，按提示输入任务编号。`run_id` 标识一次协作；`codex resume` 使用的是 Codex 会话编号。报告和日志可能含有项目内容。

```bash
read -rp 'Run ID: ' run_id
"$HOME/.local/share/codex-deepseek-team/team-codex" --team-status "$run_id"
```

## 6. 更新、迁移和卸载

**更新同一份安装。** 先完成或关闭正在运行的协作，在安装目录执行以下命令，然后从项目目录新开 Codex。

```bash
git pull --ff-only
bash scripts/install.sh
bash scripts/install.sh --doctor
```

**换机器。** 在新机器重复第 1 至 5 步，或调用上面的安装 skill。本机的 `runtime.json` 包含绝对路径，登录、密钥、报告及任务库都属于原机器。在同一台机器变更安装目录时，先从原目录运行卸载，再在新目录安装。

**移除全局入口。** 在本次安装目录执行下面的命令。它移除本安装维护的 MCP、指令段和 skill 符号链接；手工放置的 skill 副本、用户登录、旧报告和已生成的工作区由用户管理。

```bash
bash scripts/install.sh --uninstall
```

| 现象 | 排查方法 |
| --- | --- |
| 新项目没有协作工具 | 新开 Codex，确认安装与启动使用同一 `CODEX_HOME`，运行 `codex mcp get wsl_team` 和 `--doctor` |
| 确认框不可用，或选择后未启动 | 使用支持 MCP 表单的交互客户端。无人值守的自动审批不会授权付费复核 |
| 找不到 Node 或 Codex | 在当前终端加载 Node 版本管理器，核对 `node --version` 和 `codex --version`。升级 Node 后重新运行安装脚本 |
| bubblewrap 或 nc 预检失败 | 核对发行版的用户命名空间支持、WSL2 状态及 netcat-openbsd。修好后重新运行 `--check` |
| DeepSeek 鉴权或连接失败 | 已生成任务时，查看该任务的 `runner.log`，缺少密钥、凭据库权限和格式问题有固定提示。若 MCP 报 `Transport closed` 且没有运行编号，先在新 Codex 会话检查 `wsl_team` 连接。两者发生在不同阶段 |
| 可写任务看不到本地改动 | 查看任务的 `worktree` 字段，在独立工作区核对基线。需要复核当前未提交文件时先发只读任务 |

本仓库自有代码与文档采用 [MIT 许可证](LICENSE)。Codex、DeepSeek Harness 和其他下载的依赖沿用各自的许可证。
