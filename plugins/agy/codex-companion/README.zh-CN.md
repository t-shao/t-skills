# Codex Companion

[English](README.md) | [简体中文](README.zh-CN.md)

**v0.3.1** — Antigravity 侧 Gemini 主导、本机 Codex 协作的插件，将 Gemini 的沟通、综合与文档输出和 Codex 的双视角方案研讨、严谨实现及独立验证结合起来。MCP Server 仅使用 Python 标准库。

## 核心分工

| 阶段 | 主导角色 | 行为 |
| --- | --- | --- |
| 日常问答、汇报、文档 | Gemini | 直接响应，不无谓调用 Codex |
| 方案与架构设计 | Gemini + Critic 和 Pragmatist | 并行只读研讨：查缺补漏、把控方向，1–2 轮收敛 |
| 已确认方案的实现 | Executor | 在 `workspace-write` 沙箱中执行并自检，由 Gemini 汇报 |
| 重大改动验证 | Verifier | 全新独立会话：`review`（只读）、`test_and_review`（允许测试临时写入，不改业务源码）或 `git_review`（审查 Git diff） |

## 前置条件

- 支持插件的 Antigravity。
- Python 3.9 及以上版本，可通过 `python3` 调用。
- 已安装并登录的 Codex CLI。运行 `codex --version` 检查，必要时运行 `codex login`。
- 桥接服务不需要安装 pip 依赖，也不需要单独的 API 凭据。

## 安装、升级与卸载

克隆 [t-skills](https://github.com/t-shao/t-skills) 后，在仓库根目录执行：

```sh
agy plugin install "$PWD/plugins/agy/codex-companion"
agy plugin list
```

也可以将完整插件目录拷贝到 `~/.gemini/config/plugins/`，或按[仓库说明](../../../README.zh-CN.md)在个人 `plugins.json` 发现清单中注册插件父目录的绝对路径。在 Antigravity 插件管理器中启用或禁用插件，即可同时启停规则、Skill 和 MCP Server。

升级时获取新版本，重新安装插件目录（或替换手动拷贝的目录），并开启新会话以加载新版代码。开发注册方式只需更新仓库。若从 v0.2.x 升级，请提前备份旧版随插件发布的 `models.json` 中的个性化配置，将需要的差量覆盖迁移至下文的独立用户文件，不要覆盖新版发布默认配置。

卸载已安装的插件可运行 `agy plugin uninstall codex-companion` 或使用插件管理器；手动拷贝的插件则移除其安装目录；开发注册方式则移除对应注册条目。如希望保留用户配置，卸载前请备份用户文件。

## 快速开始

可以要求 Gemini 在修改代码前先讨论设计、实现已确认的方案并测试，或对重大改动做独立审查。Gemini 在沟通及汇报中跟随用户的主要语言。

七个 MCP 工具为 `codex_council_discuss`、`codex_ask_role`、`codex_execute`、`codex_verify`、`codex_get_config`、`codex_set_role_model`、`codex_job_status`。研讨及执行支持会话续接，验证器独立启动。两个研讨角色始终只读。

研讨角色仅续接当前 MCP Server 进程中已验证为同角色、同工作区的只读会话。未知或不匹配的会话（包括服务重启前的会话）将开启新的只读会话，并返回 `resumed: false` 与 `resume_fallback_reason`。即使验证器配置为可写，`review` 模式也始终强制只读。`git_review` 模式使用 CLI 针对指定 diff 范围的内置审查指令，不应用自定义提示词（`prompt_applied: false`）；如需自定义审查要点，请使用 `review` 或 `test_and_review`。

## 热加载配置

每次调用按以下四层从低到高合并配置：

1. 内置兜底默认值。
2. 插件目录内只读的发布默认配置 `models.json`。
3. 独立的用户持久化覆盖文件 `models.json`。
4. 可选的工作区根目录 `.codex-companion.json`（受白名单限制）。

用户配置文件路径的选择优先级：Python API 显式指定配置路径、环境变量 `CODEX_COMPANION_CONFIG`、Antigravity 提供的数据目录 `$PLUGIN_DATA/models.json`、最后回退至 `~/.config/codex-companion/models.json`。发布默认配置不会被写回。调用 `codex_get_config` 查看 `active_config`、`user_config_path`、`shipped_config_path`、`codex_cli_defaults` 和 `available_codex_models`（本机缓存）。元数据按合并顺序列出已加载的配置来源。

可以直接编辑用户配置，或请 Gemini 调用 `codex_set_role_model`。工具仅将显式指定的字段差量原子写入，并通过 POSIX 文件锁（其他平台采用进程内锁）串行化并发工具更新；修改立即生效，无需重启。例如：

```json
{
  "codex_bin": "codex",
  "roles": {
    "executor": {
      "model": "default",
      "reasoning_effort": "high"
    }
  }
}
```

- `model`：具体模型 slug，或 `"default"` 跟随 Codex CLI 配置（通常为 `~/.codex/config.toml`，也可位于 `CODEX_HOME`）。
- `reasoning_effort`：`"auto"` / `"adaptive"`，固定档位 `low`、`medium`、`high`、`xhigh`、`max`、`ultra`，或 `"default"` / 空字符串跟随 Codex。
- `timeout_seconds`：`"auto"` / `"adaptive"` 或正整数秒数。
- `sandbox`：`read-only`、`workspace-write` 或 `danger-full-access`；Critic 和 Pragmatist 强制只读。仅在可信场景使用更宽权限。Verifier 的 `test_sandbox` 默认为 `workspace-write`。
- 可选的 `system_prompt`：覆盖角色提示词；通过工具传入空字符串可删除用户自定义提示词。
- 可信用户配置还支持 `extra_config`（Codex CLI 配置参数）、`default_timeout_seconds` 和 `discussion_max_rounds`。发布默认值分别为 600 秒及两轮；实际执行超时优先采用角色配置。

### 工作区覆盖安全白名单

工作区根目录的 `.codex-companion.json` 只允许顶层键 **`roles`**，其中仅允许四个合法角色名称，以及以下字段：`model`（非空模型 slug 或 `default`）、`reasoning_effort`（上述合法字符串）、`timeout_seconds`（正整数或自适应别名）。

```json
{
  "roles": {
    "executor": {
      "model": "default",
      "reasoning_effort": "xhigh",
      "timeout_seconds": 900
    }
  }
}
```

其他键与非法值均会被明确拒绝，包括 `codex_bin`、`default_timeout_seconds`、`sandbox`、`test_sandbox`、`extra_config`、`system_prompt` 以及未知角色。项目配置不能自行提升权限或变更可执行文件。请将敏感或权限相关设置保存在可信的用户文件中。

### 自适应推理强度和超时

发布配置的四个角色两项设置均默认为 `"auto"`。Gemini 在调用研讨、单角色、执行及验证工具时可以分别传入推理强度和超时。固定的用户或工作区配置优先，例如固定推理强度不影响自适应超时。

- 未传入自适应参数时，推理强度兜底为 `high`，角色超时兜底为 Critic/Pragmatist 300 秒、Executor 900 秒、Verifier 450 秒。
- 调用时推理强度必须为六个固定档位之一；超时必须为整数，并限制在 60–3600 秒。固定正整数超时不受此区间限制。
- 返回值包含生效的 `reasoning_effort`、`timeout_seconds` 及对应的 `*_mode`：`fixed`、`auto` 或 `auto_fallback`。

### 长任务后台续等

研讨、单角色、执行及验证工具默认同步等待 45 秒，可通过每次调用的 `wait_seconds` 调整至 0–150 秒。快任务直接返回完整结果；超过同步等待上限时，工具返回 `status: "running"`、`job_id` 及实时 `progress` 快照（紧凑 JSON），Codex 继续在后台执行。快照包含自增序号、各角色的状态与阶段、脱敏活动摘要、距最近活动/输出的时间、命令完成及重连计数，以及每个角色最多四条最近里程碑。Council 两路独立更新；快照包含独立的脱敏 Agent 阶段说明摘要（`latest_agent_note`，最多 240 字符）、最多 15 个最近改动文件路径（`files_changed`）及 `file_change` 事件所报告的累计去重路径数（`files_changed_count`），并展示包含关键子命令和相对路径目标的脱敏命令摘要。Agent 正文不重复出现在活动摘要或里程碑中。匹配的命令开始、更新与完成事件合并为一条里程碑，更新时移至最新位置；命令摘要使用 `run:`、`ok:`、`exit <code>:` 或 `done:`（退出码未知）前缀。每次查询均返回包含最近阶段说明的实时快照，即使没有新事件也一样。快照不暴露原始输出、heredoc 正文或补丁。内置 Git review 提供输出静默时长，但无 JSONL 事件细节。重连告警和回合结束事件均不代表进程已结束。

Gemini 每次续等前，先根据最新快照用用户主要语言播报 1–2 句进展，再携带该 ID 调用 `codex_job_status`（优先省略 `wait_seconds`，默认同为 45 秒，环境变量 `CODEX_COMPANION_SYNC_WAIT_SECONDS` 可覆盖默认值），直至 `status: "completed"`，再检查 `ok` 与最终结果。等待时间传零可立即查询。任务保存在当前 MCP Server 进程中，重启后任务登记信息会丢失。关闭 MCP stdin 或正常退出服务时会终止活跃 Codex 子进程（POSIX 下终止整个进程组）。若超长 JSONL 行导致回退回复不可靠，且最终消息文件为空，任务会明确报错而非返回旧回复。Council 单路失败不会丢弃另一路的成功回复。

## 常见排障

- **GUI 找不到 `python3`：** 确保 GUI 进程的 PATH 包含 Python。必要时，在本地开发副本的 `mcp_config.json` 中，将 `command` 改为实际 Python 可执行文件的绝对路径，然后重启或重新加载插件。不要将本机专属配置提交到仓库。
- **GUI 找不到 `codex`：** 默认先通过 PATH 解析，再依次探测 `~/.local/bin/codex`、`/opt/homebrew/bin/codex`、`/usr/local/bin/codex`、`~/.npm-global/bin/codex` 等常见可执行文件位置。仍未找到时，用 `command -v codex` 确认可执行文件，并在用户配置（调用 `codex_get_config` 定位）中指定 `codex_bin`。支持波浪号展开。
- **认证或网络失败：** 验证本机 Codex CLI 是否正常工作，必要时重新登录并检查网络。
- **超时或非法配置：** 查看生效配置及错误原因，按需增大超时或修正工作区非法字段。任务仍在后台运行不等于超时，应查询任务状态。

如果 Codex 不可用，Gemini 应说明具体原因，并询问是等待恢复，还是本次先由 Gemini 临时接管。

## 测试

在仓库根目录运行：

```sh
python3 -B -m unittest discover -s plugins/agy/codex-companion/server/tests -v
```

测试使用模拟 Codex 可执行文件和真实 MCP stdio 交互，不需要调用真实模型。
