"""The plugin for AI tools: its manifests point at files that exist, and its skill names only
tools the server has."""

import json
import re
from pathlib import Path

import pytest

from fione.tools.registry import list_actions, list_tools

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "fione"
SKILL = PLUGIN / "skills" / "fione-predict" / "SKILL.md"
# Words the skill writes as code that are parameters or values, not tools.
NOT_TOOLS = {
    "target",
    "positive_class",
    "ignored_columns",
    "time_column",
    "id_columns",
    "train_file",
    "predict_file",
}


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "marketplace", [".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"]
)
def test_the_marketplaces_point_at_the_plugin(marketplace):
    [entry] = _json(ROOT / marketplace)["plugins"]
    source = entry["source"]
    path = source["path"] if isinstance(source, dict) else source
    assert (ROOT / path).resolve() == PLUGIN
    assert entry["name"] == "fione"


def test_the_manifests_name_the_plugin():
    for manifest in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        assert _json(PLUGIN / manifest)["name"] == "fione"


def test_the_skill_names_only_tools_of_the_server():
    body = SKILL.read_text(encoding="utf-8").split("---", 2)[2]
    named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", body)) - NOT_TOOLS
    tools = {t["function"]["name"] for t in list_tools()} | {t.name for t in list_actions()}
    assert named, "the skill names no tool"
    assert named <= tools, named - tools


def test_the_token_is_kept_as_a_secret():
    config = _json(PLUGIN / ".claude-plugin" / "plugin.json")["userConfig"]["api_token"]
    assert config["sensitive"] is True
