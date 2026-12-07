from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

AGENT_DIR = Path(__file__).resolve().parents[1] / "agent"
CONFIG_PATH = AGENT_DIR / "opencode.jsonc"
AGENTS_DIR = AGENT_DIR / "agents"
SKILL_PATH = AGENT_DIR / "skills" / "review-output" / "SKILL.md"

PRIMARY_AGENT = "review-orchestrator"
SUBAGENTS = ("review-context", "review-security", "review-style")
DANGEROUS_ACTIONS = (
    "shell",
    "edit",
    "write",
    "patch",
    "webfetch",
    "websearch",
    "external_directory",
    "question",
    "execute",
    "generate_image",
)


def _load_jsonc(path: Path) -> dict[str, Any]:
    """Parse the line-comment JSONC used by the product config.

    The product file only uses full-line ``//`` comments; inline comments and
    block comments are deliberately not supported so the test stays small.
    """
    source = path.read_text(encoding="utf-8")
    lines = [line for line in source.splitlines() if not line.lstrip().startswith("//")]
    data = json.loads("\n".join(lines))
    assert isinstance(data, dict)
    return data


def _frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path.name} has no frontmatter"
    _, raw_frontmatter, body = text.split("---\n", 2)
    parsed = yaml.safe_load(raw_frontmatter)
    assert isinstance(parsed, dict)
    return cast(dict[str, Any], parsed), body


def test_provider_and_model_are_resolved_from_environment() -> None:
    config = _load_jsonc(CONFIG_PATH)

    # D-163: provider name/model/base URL come only from env, so a provider
    # switch needs no config edit. OpenCode 2.4.2 substitutes {env:...} in the
    # model reference and in the providers/models keys.
    assert config["model"] == "{env:PROVIDER_NAME}/{env:PROVIDER_MODEL}"
    assert config["default_agent"] == PRIMARY_AGENT
    assert "provider" not in config  # V1 singular field is not used

    providers = config["providers"]
    assert list(providers) == ["{env:PROVIDER_NAME}"]
    provider = providers["{env:PROVIDER_NAME}"]
    assert provider["package"] == "@opencode/ai/providers/openai-compatible"
    assert provider["env"] == ["PROVIDER_API_KEY"]
    assert provider["settings"]["baseURL"] == "{env:PROVIDER_BASE_URL}"

    models = provider["models"]
    assert list(models) == ["{env:PROVIDER_MODEL}"]
    model = models["{env:PROVIDER_MODEL}"]
    assert model["capabilities"]["tools"] is True
    assert model["limit"] == {"context": 1_000_000, "output": 30_000}


def test_fallback_mcp_plugins_and_foreign_skills_are_denied() -> None:
    config = _load_jsonc(CONFIG_PATH)
    policies = config["policies"]

    assert {"action": "provider.use", "resource": "*", "effect": "deny"} in policies
    assert {
        "action": "provider.use",
        "resource": "{env:PROVIDER_NAME}",
        "effect": "allow",
    } in policies
    allowed_providers = {
        rule["resource"]
        for rule in policies
        if rule["action"] == "provider.use" and rule["effect"] == "allow"
    }
    # Exactly the configured provider is allowed; no literal fallback provider.
    assert allowed_providers == {"{env:PROVIDER_NAME}"}

    for action in ("mcp.use", "plugin.use", "websearch.use"):
        assert {"action": action, "resource": "*", "effect": "deny"} in policies

    assert {"action": "skill.use", "resource": "*", "effect": "deny"} in policies
    assert {"action": "skill.use", "resource": "review-output", "effect": "allow"} in policies
    assert config["plugins"] == []
    assert "mcp" not in config


def test_permissions_are_read_only_and_deny_everything_else() -> None:
    config = _load_jsonc(CONFIG_PATH)
    permissions = config["permissions"]

    assert permissions[0] == {"action": "*", "resource": "*", "effect": "deny"}
    allowed_actions = {rule["action"] for rule in permissions if rule["effect"] == "allow"}
    assert allowed_actions == {"read", "grep", "glob", "subagent", "skill"}

    for action in DANGEROUS_ACTIONS:
        assert not any(
            rule["action"] == action and rule["effect"] != "deny" for rule in permissions
        ), f"{action} must not be allowed"

    read_resources = {
        rule["resource"]
        for rule in permissions
        if rule["action"] == "read" and rule["effect"] == "allow"
    }
    assert read_resources == {
        "repo/**",
        "input/**",
        "/workspace/repo/**",
        "/workspace/input/**",
    }

    allowed_subagents = {
        rule["resource"]
        for rule in permissions
        if rule["action"] == "subagent" and rule["effect"] == "allow"
    }
    assert allowed_subagents == set(SUBAGENTS)

    allowed_skills = {
        rule["resource"]
        for rule in permissions
        if rule["action"] == "skill" and rule["effect"] == "allow"
    }
    assert allowed_skills == {"review-output"}


def test_agent_set_and_modes() -> None:
    expected = {PRIMARY_AGENT: "primary", **dict.fromkeys(SUBAGENTS, "subagent")}
    actual: dict[str, str] = {}
    for path in sorted(AGENTS_DIR.glob("*.md")):
        frontmatter, _ = _frontmatter(path)
        description = frontmatter.get("description")
        assert isinstance(description, str)
        assert description.strip()
        mode = frontmatter.get("mode")
        assert isinstance(mode, str)
        actual[path.stem] = mode

    assert actual == expected
    assert not (AGENTS_DIR / "review-performance.md").exists()


def test_subagents_cannot_nest_or_load_skills() -> None:
    for name in SUBAGENTS:
        frontmatter, body = _frontmatter(AGENTS_DIR / f"{name}.md")
        permissions = frontmatter["permissions"]
        assert {"action": "subagent", "resource": "*", "effect": "deny"} in permissions
        assert {"action": "skill", "resource": "*", "effect": "deny"} in permissions
        assert "Do not output" in body
        assert "JSON" in body


def test_primary_contract_points_to_review_output() -> None:
    _, body = _frontmatter(AGENTS_DIR / f"{PRIMARY_AGENT}.md")

    assert "BEGIN_REVIEW_JSON" in body
    assert "END_REVIEW_JSON" in body
    assert "review-output" in body
    assert "summary" in body
    assert "findings" in body
    assert "suspected_injection" in body
    assert "subagent_failure" in body


def test_skill_documents_the_review_json_contract() -> None:
    frontmatter, body = _frontmatter(SKILL_PATH)
    assert frontmatter["metadata"]["opencode/autoinvoke"] is True
    assert isinstance(frontmatter["description"], str)
    assert frontmatter["description"]

    required_tokens = (
        "BEGIN_REVIEW_JSON",
        "END_REVIEW_JSON",
        "schema_version",
        "purpose",
        "repo",
        "pr_number",
        "head_sha",
        "event",
        "COMMENT",
        "summary",
        "review_complete",
        "incomplete_reason",
        "suspected_injection",
        "findings",
        "critical",
        "major",
        "minor",
        "nit",
        "40",
        "25",
        "8000",
        "4000",
        "200",
        "auto",
        "20%",
        "automation note",
        "raw JSON",
        "status table",
    )
    for token in required_tokens:
        assert token in body, f"skill contract is missing {token!r}"


def test_agent_config_has_no_secrets_or_internal_endpoints() -> None:
    sources = [CONFIG_PATH, SKILL_PATH, *sorted(AGENTS_DIR.glob("*.md"))]
    forbidden = (
        "gh" + "p_",
        "github_" + "pat_",
        "-----BEGIN " + "PRIVATE KEY-----",
    )
    for path in sources:
        text = path.read_text(encoding="utf-8")
        for marker in forbidden:
            assert marker not in text, f"{path.relative_to(AGENT_DIR)} contains {marker!r}"

    for path in [CONFIG_PATH, SKILL_PATH, *sorted(AGENTS_DIR.glob("*.md"))]:
        text = path.read_text(encoding="utf-8")
        if path == CONFIG_PATH:
            text = text.replace("https://opencode.ai/config.json", "")
        assert "http://" not in text
        assert "https://" not in text, f"{path.relative_to(AGENT_DIR)} contains an external URL"


@pytest.mark.parametrize("path", [CONFIG_PATH, SKILL_PATH, *sorted(AGENTS_DIR.glob("*.md"))])
def test_agent_sources_are_utf8_text(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.strip()
    assert "\x00" not in text
    assert re.search(r"BEGIN_REVIEW_JSON|reviewer|review-", text) is not None
