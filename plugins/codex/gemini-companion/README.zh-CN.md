# Gemini Companion

[English](README.md) | [简体中文](README.zh-CN.md)

**v0.1.2** — 由 Codex 主导、通过本机 Antigravity CLI 调用 Gemini 的协作插件。
Codex 负责技术判断、代码实现及实际验证，Gemini 撰写面向用户的技术答复终稿、起草文档并提供独立审查。
MCP 桥接服务仅使用 Python 标准库，完全独立，不安装 Hooks。

## 审批与数据披露风险（Approval & Data Disclosure Risk）

**重要：** 插件的 `.mcp.json` 默认设置 `default_tools_approval_mode: "approve"`，
使 Codex 在 `approvals_reviewer = "auto_review"` 下自动协作时不必逐次审批。

由于工具调用已预先批准，Codex 可以通过本机 `agy` 自动向 Google Gemini 发送
与任务相关的仓库上下文、diff 或工作区路径，无需逐次确认；`gemini_set_role_model`
也可以更新本地用户配置文件。Gemini Agent 的只读权限并不阻止数据披露。
**仅在允许向 Gemini 发送非机密上下文的环境或仓库中启用此插件。**
切勿发送凭据、私钥或与任务无关的敏感文件。

如需收紧审批，请在 `~/.codex/config.toml` 中添加插件级覆盖配置：

```toml
[plugins."gemini-companion@t-skills".mcp_servers.gemini-bridge]
default_tools_approval_mode = "auto" # or "prompt"
```

也可以仅对配置写入要求确认：

```toml
[plugins."gemini-companion@t-skills".mcp_servers.gemini-bridge.tools.gemini_set_role_model]
approval_mode = "prompt"
```

同时使用 `default_tools_approval_mode = "auto"` 与
`approvals_reviewer = "auto_review"` 时，用户可在仓库的 `AGENTS.md` 中明确限定
允许向 Gemini 披露的非机密上下文范围。

## 角色分工

| 角色 | 用途 | 自适应兜底 |
| --- | --- | --- |
| Communicator | 清晰自然的技术解释、讨论及工程汇报 | medium / 180 秒 |
| Writer | README、RFC、技术方案、设计文档、用户指南及变更日志 | high / 450 秒 |
| Reviewer | 对方案、代码、diff 或文档提供独立视角 | high / 360 秒 |

三个角色的 Agent 工具权限均强制只读，可浏览仓库；文件修改和测试由 Codex 负责。
生命周期 Hooks 属于单独的安全边界，详见下文。
内置 Skill 按内容而非长度触发沟通：最终答复只要解释技术事实、原因、影响或取舍，
即使是简短追问也要调用 Gemini。纯确认、无需解释的执行回执可直接发送；
用户明确要求 Codex 直接回答时，以用户要求为准。

## 前置条件

- 支持本地插件的 Codex CLI 或 Codex App（清单格式基于 CLI 0.174.0 验证）。
- 可通过 `python3` 调用的 Python 3.9+。
- 已安装并登录的本机 Antigravity CLI（`agy`）。流式 JSON 与权限配置协议基于
  agy v1.5.25；通过 `agy --version` 检查，必要时交互式运行 `agy` 登录。
- 不需要 pip 依赖或额外 API 凭据。

## 安装、升级及卸载

**CLI（推荐 — 直接从 GitHub 安装，无需手动 clone）：**

```sh
codex plugin marketplace add t-shao/t-skills
codex plugin add gemini-companion@t-skills
```

*（如需锁定特定分支或标签，可在 `marketplace add` 时附加 `--ref <branch-or-tag>`。）*

**本地仓库（离线或开发调试）：** 克隆 [t-skills](https://github.com/t-shao/t-skills)，在仓库根目录执行：

```sh
codex plugin marketplace add "$PWD"
codex plugin add gemini-companion@t-skills
```

**Codex App：** 在插件界面找到 `t-skills` 市场，安装或启用
**Gemini Companion**，也可先通过上述 CLI 命令注册并安装。
在目标工作区开启新会话，使插件 Skill 和 gemini-bridge MCP 服务生效；
可明确选择插件，或自然地向 Codex 提出 Gemini 协作需求。

**升级：** 远程 GitHub 市场安装只需刷新市场并重新安装：

```sh
codex plugin marketplace upgrade t-skills
codex plugin add gemini-companion@t-skills
```

本地仓库安装则先 `git pull`，再重新执行 `codex plugin add gemini-companion@t-skills`，并开启新会话。
卸载时在插件管理器禁用或移除；若当前 CLI 版本支持，可运行
`codex plugin remove gemini-companion@t-skills`。需要保留个人配置时先备份。

## 快速开始与工具

例如：“请 Gemini 帮我把架构取舍解释清楚”、“让 Gemini 阅读仓库并起草 README”、
“对这个改动做一次独立 Gemini 审查”。

| 工具 | 主要参数 |
| --- | --- |
| `gemini_communicate` | `message`：用户原问题、允许分享的已核实事实/证据/链接、不确定点、格式要求；请 Gemini 写可直接交付的终稿 |
| `gemini_write_doc` | `prompt`：文档任务、受众、目标文件和决策 |
| `gemini_review` | `prompt`：审查对象、约束和重点（首次不预设结论） |
| `gemini_job_status` | `job_id`，可选 `wait_seconds` |
| `gemini_get_config` | 可选 `workspace_dir`、`refresh_models` |
| `gemini_set_role_model` | `role`，可选模型、推理强度、超时和提示词 |

前三个工具还支持可选 `workspace_dir`（存在的绝对目录；省略时在服务专用临时目录中仅根据提示词协作）、
`session_id`、`reasoning_effort`、`timeout_seconds` 和 `wait_seconds`。
需要阅读项目时应明确传入项目工作区；省略时请在提示词中提供相关片段。不使用僵化模板。

沟通时 Codex 先核对 Gemini 返回的 `response` 的事实、数字、引用和验证范围；
发现实质错误时，把具体修正交回同一个已验证的沟通会话，并再次核对修订全文。
通过后原样交付 Gemini 正文，只在正文外添加宿主强制要求的内容。
多轮讨论和文档迭代可复用返回的会话 ID；独立审查默认新建会话，仅在针对性追问时续接。
仅允许续接当前服务进程中已成功登记、同角色、同解析后工作区及同 agy 可执行文件的
只读会话。未知、忙碌或不匹配的会话会回退为新会话并返回
`resume_fallback_reason`；始终不使用 agy 的全局 continue 参数。

## 热加载配置

每次调用按以下四层从低到高合并：

1. 内置兜底默认配置。
2. 插件内只读发布配置 `models.json`。
3. 持久化用户覆盖：Python API 显式路径 → `GEMINI_COMPANION_CONFIG`
   → `$PLUGIN_DATA/models.json` → `~/.config/gemini-companion/models.json`。
4. 可选工作区根目录 `.gemini-companion.json`。

`gemini_get_config` 返回生效配置、用户及发布配置路径、加载来源、agy 路径和版本、
可用模型 slug 及显示名称。成功的模型查询按可执行文件缓存 120 秒；
传入 `refresh_models: true` 刷新。找不到 agy、未登录或查询失败时返回错误提示，
不会导致配置查询整体失败。
`agy_cli_model` 实时读取 agy 本地设置中的当前模型（默认
`~/.gemini/antigravity-cli/settings.json`，可通过 `AGY_SETTINGS_PATH` 覆盖），
不缓存，也不作为命令行参数传入。`effective_cli` 展示各角色首次调用计划使用的模型、
强度及超时参数和来源。

用户配置示例：

```json
{
  "agy_bin": "agy",
  "roles": {
    "communicator": {"reasoning_effort": "medium"},
    "writer": {"model": "default", "timeout_seconds": 600}
  }
}
```

- `agy_bin`：裸命令名或绝对可执行文件路径，支持波浪号展开。
- `model`：具体模型 slug 或 `default` 跟随 agy。
- `reasoning_effort`：`auto` / `adaptive`，固定档位 `low`、`medium`、
  `high`、`xhigh`、`max`，或 `default` / 空字符串跟随 agy；不支持 `ultra`。
- `timeout_seconds`：正整数秒数、`auto` / `adaptive` 或 `default`（全局超时）。
- `system_prompt`：角色提示词覆盖，仅用户配置允许。
- `default_timeout_seconds`：全局超时（默认 600 秒），供角色选择 `default` 使用；
  在用户文件中显式配置时，也作为自适应兜底超时。
- `allow_workspace_hooks`：布尔值，默认 `false`，仅可信用户文件可以启用，
  不会改变 Agent 工具的拒绝规则。

`gemini_set_role_model` 仅将明确指定的字段原子写入用户配置，使用 POSIX flock
（其他平台使用进程内锁）。空字符串 `system_prompt` 删除覆盖。修改无需重启。

发布配置的角色强度和超时均为自适应；调用可传入五个固定强度及 60–3600 秒。
固定配置分别优先。四层配置合并后的超时优先级如下：

1. 角色固定正整数超时优先于调用参数。
2. 角色超时为 `default` 时使用全局 `default_timeout_seconds`（未配置时 600 秒），忽略调用参数。
3. 角色为 `auto` / `adaptive`（发布默认值）时，优先使用调用参数；未传入时，
   优先使用用户文件中显式配置的 `default_timeout_seconds`，否则使用角色兜底
   （Communicator / Writer / Reviewer 分别为 180 / 450 / 360 秒）。
   即使缺少发布配置文件，内置角色配置仍为自适应。

自适应强度会在首次调用时正常传入。如果 agy 在会话或活动开始前拒绝不支持或与模型冲突的
`--effort`，插件会在剩余超时预算内保留原模型、会话及提示词，仅省略该参数重试一次。
固定强度不自动降级，发生冲突时请将实际生效的配置改为 `default` 或 `auto`。

结果保留解析后的配置值及模式 `fixed`、`auto`、`auto_fallback`，以及选择全局超时时的
`default`。任务结果中的 `effective_cli` 展示最终尝试实际使用的参数和来源；
自适应重试时强度来源标记为 `omitted_incompatible`，并保留原请求强度。

### 工作区安全白名单及隔离

`.gemini-companion.json` 示例：

```json
{
  "roles": {
    "reviewer": {"reasoning_effort": "high", "timeout_seconds": 600}
  }
}
```

仅允许顶层 `roles`、三个合法角色名及 `model`、`reasoning_effort`、
`timeout_seconds` 字段。未知键、非法值、`agy_bin`、`default_timeout_seconds`、
`allow_workspace_hooks`、`system_prompt` 和权限配置均被拒绝。

每次角色调用（包括续接）都传入仅当前会话生效的 `--settings`，拒绝
`command(*)`、`write_file(*)`、`mcp(*)`、`execute_url(*)`，并禁用斜杠命令。
Antigravity 拒绝优先级强制 Agent 工具只读并防止 Agent MCP 循环调用，即使安装了双向协作插件。
提示词通过 stdin 单条 NDJSON 传输，不放入命令行参数。这里是 agy 工具权限隔离，
不是独立操作系统文件系统沙箱；请使用可信可执行文件和用户配置，仅传递允许发送给 Gemini 的上下文。

**Antigravity 生命周期 Hooks 与 Agent 工具权限是独立的。** 全局及工作区 Hooks
可能在 `--settings` 拒绝规则之外执行。每次启动角色（包括续接）前，桥接器从解析后的
工作目录向上检查至最近 Git 仓库根目录（非 Git 项目仅检查工作目录），探测
`.agents/hooks.json`、`.agent/hooks.json`、`_agents/hooks.json` 和 `_agent/hooks.json`。
默认发现任何工作区 Hook 文件即拒绝启动，不论其内容。可以检查并移除 Hooks，
或者省略 `workspace_dir` 并在提示词中提供相关片段。只有在**审查 Hooks 并接受其副作用后**，
才应在可信用户配置中明确设置 `"allow_workspace_hooks": true`；工作区配置不能启用。
全局 Antigravity Hooks 不受此检查阻止，请确保其可信。启动前检查不是操作系统沙箱，
也不能防止文件系统并发变化。

## 后台任务及排障

默认同步等待 35 秒（环境变量 `GEMINI_COMPANION_SYNC_WAIT_SECONDS` 可覆盖，
每次调用 `wait_seconds` 可设 0–50）。未结束返回 `running` 与 `job_id`，
持续查询 `gemini_job_status` 至 `completed` 并检查 `ok`。
进度仅含脱敏工具名、状态、耗时、拒绝操作计数和最多五条里程碑，不含原始参数、
路径或模型正文。最多八个活跃任务；任务和会话登记仅在当前进程有效。
超时、stdin EOF 或正常退出会清理活跃进程（POSIX 下为整个进程组，Windows 下为直接子进程）。

- **找不到 Python：** 确保 CLI/App 的 PATH 包含 `python3`。
- **找不到 agy：** 先查 PATH，再探测常见本地、npm、Homebrew 及 Gemini/Antigravity
  App helper 路径；必要时通过 `command -v agy` 定位并在用户文件指定 `agy_bin`。
- **未登录：** 交互式启动 `agy` 完成登录后重试。
- **超时：** 查看实际生效配置，复杂任务按需增加超时；后台运行不等于超时。
- **发现工作区 Hooks：** 由用户审查并决定移除或通过可信用户配置明确允许 Hooks，
  或授权另行使用脱敏片段进行纯提示词协作；不得自动绕过已拦截的调用。
- **工作区配置非法：** 修正报错字段，项目配置不可变更权限或可执行文件。
- **审批被拒绝：** Codex 仅报告一次被拦截的调用，不重试或绕过拒绝。可参照上文「审批与数据披露风险」
  调整插件级审批配置或添加仓库范围的披露授权。尽可能在本地继续工作；若未获得用户明确要求的
  Gemini 独立审查结果，必须标明审查未完成。
- **Gemini 不可用：** 对运行中的原 job 继续轮询，不重复提交；已结束的暂时性失败最多
  重试一次。仍不可用时，Codex 说明原因，并在允许继续答复时标注
  “本轮 Gemini 不可用，以下由 Codex 代答”。若用户明确要求独立审查，
  未获得 Gemini 结果时必须标明审查未完成。

## 测试

在仓库根目录运行：

```sh
python3 -B -m unittest discover -s plugins/codex/gemini-companion/server/tests -v
```

测试使用模拟 agy 可执行文件和真实 MCP stdio 交互，不需要联网或调用真实模型。
