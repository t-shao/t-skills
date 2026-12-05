# t-skills

[English](README.md) | [简体中文](README.zh-CN.md)

面向 Google Antigravity 与 OpenAI Codex 的插件及技能仓，分别管理平台专用和双端通用资产。

## 仓库结构

| 路径 | 用途 |
| --- | --- |
| `plugins/agy/<plugin-name>/` | Antigravity 插件 |
| `plugins/codex/<plugin-name>/` | Codex 插件，配合 `.agents/plugins/marketplace.json` 发现 |
| `skills/shared/<skill-name>/` | 预留 Antigravity 与 Codex 双端通用独立技能 |
| `skills/codex/<skill-name>/` | 预留 Codex 专用独立技能 |
| `skills/agy/<skill-name>/` | 预留 Antigravity 专用独立技能 |

预留目录在有资产时才创建。所有独立 Skill 的末级目录名在三个技能分组间必须唯一，并与 `SKILL.md` frontmatter 中的 `name` 一致。插件内置技能保留在插件目录内。仓库不存放本机硬编码路径或个人配置。

## 资产目录

| 资产 | 版本 | 平台 | 简介 |
| --- | --- | --- | --- |
| [gemini-codex-collab](plugins/agy/gemini-codex-collab/README.zh-CN.md) | 0.3.0 | Antigravity | Gemini 主导、本机 Codex 协作，涵盖双视角方案研讨、实现及独立审查。 |
| [gemini-companion](plugins/codex/gemini-companion/README.zh-CN.md) | 0.1.0 | Codex | Codex 主导、本机 Gemini 只读协作，涵盖技术沟通、文档起草及独立审查。 |

## 安装

克隆仓库，在仓库根目录执行命令：

```sh
git clone https://github.com/t-shao/t-skills.git
cd t-skills
```

### Antigravity

**CLI（推荐）：** 安装具体插件目录，而不是仓库根目录。

```sh
agy plugin install "$PWD/plugins/agy/gemini-codex-collab"
agy plugin list
```

**手动拷贝：** 首次安装时，将完整插件目录复制到个人插件目录，再在插件管理器中启用。升级请参阅[插件说明](plugins/agy/gemini-codex-collab/README.zh-CN.md)。

```sh
mkdir -p ~/.gemini/config/plugins
cp -R plugins/agy/gemini-codex-collab ~/.gemini/config/plugins/
```

**开发注册：** 不安装第二份副本，在个人发现清单 `~/.gemini/config/plugins.json` 中添加条目，保留已有条目：

```json
{
  "entries": [
    {
      "path": "/absolute/path/to/t-skills/plugins/agy",
      "include_only": ["gemini-codex-collab"]
    }
  ]
}
```

将示例替换为实际仓库的绝对路径（不要使用波浪号或 Shell 变量），避免重复注册同名插件，注册后开启新会话。参阅 Antigravity [插件](https://antigravity.google/docs/plugins/)与[自定义资产发现](https://antigravity.google/docs/customization-discovery/)文档。

未来的 Antigravity 独立技能可安装至 `~/.gemini/config/skills/<skill-name>/`，或通过个人技能发现清单注册。

### Codex

**CLI（推荐 — 直接从 GitHub 安装，无需手动 clone）：**

```sh
codex plugin marketplace add t-shao/t-skills
codex plugin add gemini-companion@t-skills
```

如需从本地克隆仓库安装（在仓库根目录执行）：

```sh
codex plugin marketplace add "$PWD"
codex plugin add gemini-companion@t-skills
```

后续通过远程市场升级：

```sh
codex plugin marketplace upgrade t-skills
codex plugin add gemini-companion@t-skills
```

**Codex App：** 在插件界面从 `t-skills` 市场安装或启用 **Gemini Companion**，或先使用上述 CLI 命令注册并安装。开启新会话生效，详见[插件说明](plugins/codex/gemini-companion/README.zh-CN.md)。

未来 `skills/shared/` 和 `skills/codex/` 下的独立技能，可以请 Codex 的 `skill-installer` 从 `t-shao/t-skills` 安装指定路径（例如 `skills/shared/<skill-name>`），或将完整技能目录复制到 `~/.codex/skills/<skill-name>/`。必要时重启 Codex 以发现新技能。目前本仓库尚未发布独立 Codex 技能；Antigravity 插件不能作为 Codex 插件安装。

## 开发自检

```sh
python3 -B -m unittest discover -s plugins/agy/gemini-codex-collab/server/tests -v
python3 -B -m unittest discover -s plugins/codex/gemini-companion/server/tests -v
```

CI 还会扫描仓库文件是否包含本机硬编码路径。许可证见 [LICENSE](LICENSE)。
