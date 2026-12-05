# t-skills

[English](README.md) | [简体中文](README.zh-CN.md)

A collection of plugins and skills for Google Antigravity and OpenAI Codex, with separate locations for platform-specific and shared assets.

## Repository layout

| Path | Purpose |
| --- | --- |
| `plugins/agy/<plugin-name>/` | Antigravity plugins |
| `plugins/codex/<plugin-name>/` | Codex plugins, discovered via `.agents/plugins/marketplace.json` |
| `skills/shared/<skill-name>/` | Reserved for standalone skills shared by Antigravity and Codex |
| `skills/codex/<skill-name>/` | Reserved for Codex-only standalone skills |
| `skills/agy/<skill-name>/` | Reserved for Antigravity-only standalone skills |

Reserved directories are created only when they have assets. Each standalone skill's leaf directory name must be unique across all three skill groups and match the `name` in its `SKILL.md` frontmatter. Plugin-bundled skills stay inside their plugin. Keep machine-specific paths and user settings out of the repository.

## Asset catalog

| Asset | Version | Target | Description |
| --- | --- | --- | --- |
| [gemini-codex-collab](plugins/agy/gemini-codex-collab/README.md) | 0.3.0 | Antigravity | Gemini-led collaboration with local Codex: dual-perspective design council, implementation, and independent review. |
| [gemini-companion](plugins/codex/gemini-companion/README.md) | 0.1.0 | Codex | Codex-led collaboration with local read-only Gemini: technical communication, documentation drafting, and independent review. |

## Installation

Clone this repository and run commands from its root:

```sh
git clone https://github.com/t-shao/t-skills.git
cd t-skills
```

### Antigravity

**CLI (recommended):** install the specific plugin folder, not the repository root.

```sh
agy plugin install "$PWD/plugins/agy/gemini-codex-collab"
agy plugin list
```

**Manual copy:** for a fresh install, copy the entire plugin directory into the personal plugin folder, then enable it in the plugin manager. For upgrades, follow the [plugin instructions](plugins/agy/gemini-codex-collab/README.md).

```sh
mkdir -p ~/.gemini/config/plugins
cp -R plugins/agy/gemini-codex-collab ~/.gemini/config/plugins/
```

**Development registration:** instead of installing a second copy, add an entry to the personal discovery manifest `~/.gemini/config/plugins.json`, preserving any existing entries:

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

Replace the example with your checkout's actual absolute path (no tilde or shell variables). Avoid registering the same plugin twice. Start a fresh session after registration. See Antigravity's [plugins](https://antigravity.google/docs/plugins/) and [customization discovery](https://antigravity.google/docs/customization-discovery/) documentation.

Future standalone Antigravity skills can be installed into `~/.gemini/config/skills/<skill-name>/` or registered through the personal skills discovery manifest.

### Codex

**CLI (recommended — direct from GitHub, no clone required):**

```sh
codex plugin marketplace add t-shao/t-skills
codex plugin add gemini-companion@t-skills
```

To install from a local checkout instead (run from the repository root):

```sh
codex plugin marketplace add "$PWD"
codex plugin add gemini-companion@t-skills
```

To upgrade a remote marketplace installation later:

```sh
codex plugin marketplace upgrade t-skills
codex plugin add gemini-companion@t-skills
```

**Codex App:** install or enable **Gemini Companion** from the `t-skills` marketplace in the Plugins interface, or use the CLI commands above first. Start a fresh session; see the [plugin instructions](plugins/codex/gemini-companion/README.md).

Future standalone skills in `skills/shared/` and `skills/codex/` can be installed by asking Codex's `skill-installer` to install the desired path from `t-shao/t-skills` (for example, `skills/shared/<skill-name>`), or by copying the complete skill directory into `~/.codex/skills/<skill-name>/`. Restart Codex if needed to discover the skill. No standalone Codex skills are published here yet; the Antigravity plugin is not a Codex plugin.

## Development checks

```sh
python3 -B -m unittest discover -s plugins/agy/gemini-codex-collab/server/tests -v
python3 -B -m unittest discover -s plugins/codex/gemini-companion/server/tests -v
```

CI also checks repository files for machine-specific paths. See the [LICENSE](LICENSE).
