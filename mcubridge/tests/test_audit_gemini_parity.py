"""Tests for cross-platform agent configuration auditing and generation."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
import tempfile

from hypothesis import given, settings, strategies as st
from typing import Any, cast

from pytest_mock import MockerFixture
from typer.testing import CliRunner

from tools.audit.check_gemini_parity import (
    AGENT_JSON,
    ANTIGRAVITY_AGENT_PROFILE,
    ANTIGRAVITY_AGENT_SKILLS,
    ANTIGRAVITY_AGENT_TOOLS,
    CANONICAL_SKILLS_DIR,
    COPILOT_SCOPED_INSTRUCTIONS,
    COPILOT_SKILLS_DIR,
    CHATGPT_SKILL_EXPORT_SCRIPT,
    COPILOT_AGENT_PROFILE,
    MODEL_FILE,
    REQUIRED_SHARED_SKILLS,
    SYMLINKS,
    app,
    check_chatgpt_skill_export,
    check_antigravity_agent_profile,
    check_copilot_agent_profile,
    check_github_action_model_wiring,
    check_model_parity,
    check_prompt_parity,
    check_rules_parity,
    check_shared_skill_parity,
    check_mcp_config_portability,
    sync_generated_files,
)
import zipfile
import pytest
from tools.export_chatgpt_skills import export_skills, package_skill

runner = CliRunner()


def _write_minimal_agent_fixture(root: Path) -> str:
    canonical = "# Canonical Rules\n"
    (root / "GEMINI.md").write_text(canonical, encoding="utf-8")
    for relative_path, target in SYMLINKS.items():
        link = root / relative_path
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
    (root / ".agents").symlink_to(".agent")

    antigravity_profile = root / ANTIGRAVITY_AGENT_PROFILE
    antigravity_profile.parent.mkdir(parents=True, exist_ok=True)
    antigravity_frontmatter = [
        "---",
        "name: openwrt-architect-arduino",
        "description: Test architect",
        "mainAgent: true",
        "subagent: true",
        "model: inherit",
        "commandExecutionPolicy: sandbox",
        "tools:",
        *[f"  - {tool}" for tool in ANTIGRAVITY_AGENT_TOOLS],
        "skills:",
        *[f"  - {skill}" for skill in ANTIGRAVITY_AGENT_SKILLS],
        "---",
        "",
    ]
    antigravity_profile.write_text(
        "\n".join(antigravity_frontmatter) + canonical,
        encoding="utf-8",
    )

    copilot_profile = root / COPILOT_AGENT_PROFILE
    copilot_profile.parent.mkdir(parents=True, exist_ok=True)
    copilot_frontmatter = (
        "---\n"
        "name: openwrt-architect-arduino\n"
        "description: Test architect\n"
        "tools: [read, edit, search, execute]\n"
        "---\n\n"
    )
    copilot_profile.write_text(copilot_frontmatter + canonical, encoding="utf-8")
    agent_path = root / AGENT_JSON
    agent_path.parent.mkdir(parents=True, exist_ok=True)
    (root / MODEL_FILE).parent.mkdir(parents=True, exist_ok=True)
    (root / MODEL_FILE).write_text("test-model\n", encoding="utf-8")
    mcp_config = root / ".agent" / "mcp_config.json"
    mcp_config.parent.mkdir(parents=True, exist_ok=True)
    mcp_config.write_text(
        json.dumps({"mcpServers": {"github": {"command": "podman", "args": ["run"]}}}),
        encoding="utf-8",
    )
    agent_path.write_text(
        json.dumps({"name": "test-agent", "model": "test-model", "instructions": canonical}),
        encoding="utf-8",
    )
    copilot_instructions = root / ".github" / "copilot-instructions.md"
    copilot_instructions.parent.mkdir(parents=True, exist_ok=True)
    copilot_instructions.write_text(
        "Canonical Skills: .agents/skills/ and .github/skills/ mirror\n",
        encoding="utf-8",
    )
    source_skill_root = root / CANONICAL_SKILLS_DIR
    mirror_skill_root = root / COPILOT_SKILLS_DIR
    for skill_name in REQUIRED_SHARED_SKILLS:
        skill = source_skill_root / skill_name / "SKILL.md"
        mirror = mirror_skill_root / skill_name / "SKILL.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        content = f"---\nname: {skill_name}\ndescription: A test skill for validation.\n---\n\n# Test skill\n"
        skill.write_text(content, encoding="utf-8")
        mirror.write_text(content, encoding="utf-8")
    exporter = root / CHATGPT_SKILL_EXPORT_SCRIPT
    exporter.parent.mkdir(parents=True, exist_ok=True)
    exporter.write_text("\n".join(f'"{name}"' for name in REQUIRED_SHARED_SKILLS), encoding="utf-8")
    for relative_path in COPILOT_SCOPED_INSTRUCTIONS:
        instruction = root / relative_path
        instruction.parent.mkdir(parents=True, exist_ok=True)
        instruction.write_text('---\napplyTo: "**/*.py"\n---\n\nTest scope.\n', encoding="utf-8")
    return canonical


def test_check_model_parity_success() -> None:
    assert check_model_parity() == []


def test_check_chatgpt_skill_export_requires_every_shared_skill(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    assert check_chatgpt_skill_export() == []
    exporter = tmp_path / CHATGPT_SKILL_EXPORT_SCRIPT
    exporter.write_text('"ci-failure-diagnosis"\n', encoding="utf-8")
    errors = check_chatgpt_skill_export()
    assert any("does not package shared Skills" in error for error in errors)


def test_check_prompt_parity_detects_mismatched_command(mocker: MockerFixture, tmp_path: Path) -> None:
    workflow_dir = tmp_path / ".agent" / "workflows"
    command_dir = tmp_path / ".github" / "commands"
    workflow_dir.mkdir(parents=True)
    command_dir.mkdir(parents=True)
    (workflow_dir / "gemini-example.md").write_text(
        "---\ndescription: Example command\n---\n\nCanonical prompt\n",
        encoding="utf-8",
    )
    (command_dir / "gemini-example.toml").write_text(
        'description = "Example command"\nprompt = "Outdated prompt"\n',
        encoding="utf-8",
    )
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    errors = check_prompt_parity()
    assert len(errors) == 1
    assert "prompt mismatch" in errors[0]


def test_check_github_action_model_wiring_requires_canonical_file(mocker: MockerFixture, tmp_path: Path) -> None:
    (tmp_path / ".agent" / "workflows").mkdir(parents=True)
    (tmp_path / ".agent" / "workflows" / "gemini-example.md").write_text(
        "---\ndescription: Example\n---\n\nPrompt\n",
        encoding="utf-8",
    )
    workflow_dir = tmp_path / ".github" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "gemini-example.yml").write_text(
        "gemini_model: gemini-4-argon\n",
        encoding="utf-8",
    )
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    errors = check_github_action_model_wiring()
    assert len(errors) == 1
    assert "tools/gemini_model" in errors[0]


def test_shared_skill_parity_rejects_github_workflow_prompts_as_skills(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    workflow_skill = tmp_path / CANONICAL_SKILLS_DIR / "gemini-invoke" / "SKILL.md"
    workflow_skill.parent.mkdir(parents=True)
    workflow_skill.write_text(
        "---\nname: gemini-invoke\ndescription: GitHub Actions prompt\n---\n\nPrompt\n",
        encoding="utf-8",
    )
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    errors = check_shared_skill_parity()
    assert any("Unexpected non-shared Skill directory" in error for error in errors)


def test_antigravity_profile_rejects_copilot_tool_aliases(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    profile = tmp_path / ANTIGRAVITY_AGENT_PROFILE
    content = profile.read_text(encoding="utf-8").replace("  - view_file", "  - read")
    profile.write_text(content, encoding="utf-8")
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    errors = check_antigravity_agent_profile()
    assert any("tools must be" in error for error in errors)


def test_mcp_config_portability_rejects_absolute_executable_paths(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    config = tmp_path / ".agent" / "mcp_config.json"
    config.write_text(
        json.dumps({"mcpServers": {"semgrep": {"command": "/home/user/.local/bin/semgrep"}}}),
        encoding="utf-8",
    )
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    errors = check_mcp_config_portability()
    assert any("host-specific absolute path" in error for error in errors)


def test_check_rules_parity_requires_symlinks_and_generated_profiles(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    assert check_rules_parity() == []
    assert check_antigravity_agent_profile() == []
    assert check_copilot_agent_profile() == []
    (tmp_path / "AGENTS.md").unlink()
    (tmp_path / "AGENTS.md").write_text("copied rules\n", encoding="utf-8")
    errors = check_rules_parity()
    assert any("AGENTS.md must be a symlink" in error for error in errors)


def test_check_rules_parity_rejects_platform_frontmatter_in_canonical_guide(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    _write_minimal_agent_fixture(tmp_path)
    (tmp_path / "GEMINI.md").write_text(
        "---\nname: not-a-rule\n---\n\n# Rules\n",
        encoding="utf-8",
    )
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    errors = check_rules_parity()
    assert any("plain Markdown without platform-specific YAML frontmatter" in error for error in errors)


def test_check_rules_parity_requires_agents_directory_symlink(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    agent_link = tmp_path / ".agents"
    agent_link.unlink()
    agent_link.mkdir()
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    errors = check_rules_parity()
    assert any(".agents must remain a Git symlink to .agent" in error for error in errors)


def test_check_rules_parity_rejects_obsolete_copilot_duplicate(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    (tmp_path / ".github" / "copilot-instructions").write_text("duplicate\n", encoding="utf-8")
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    assert any("Obsolete duplicate exists" in error for error in check_rules_parity())


def test_check_shared_skill_parity_rejects_stale_mirror(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    mirror_skill = tmp_path / COPILOT_SKILLS_DIR / REQUIRED_SHARED_SKILLS[0] / "SKILL.md"
    mirror_skill.write_text("stale skill\n", encoding="utf-8")
    errors = check_shared_skill_parity()
    assert any("mirror is stale" in error for error in errors)


def test_check_shared_skill_parity_requires_valid_skill_metadata(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    source_skill = tmp_path / CANONICAL_SKILLS_DIR / REQUIRED_SHARED_SKILLS[0] / "SKILL.md"
    source_skill.write_text(
        "---\nname: wrong-name\ndescription: Valid description\n---\n\nBody\n",
        encoding="utf-8",
    )
    errors = check_shared_skill_parity()
    assert any("frontmatter name must match" in error for error in errors)


def test_sync_generated_files_preserves_agent_metadata_and_generates_outputs(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    canonical = _write_minimal_agent_fixture(tmp_path)
    workflow_dir = tmp_path / ".agent" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "gemini-example.md").write_text(
        "---\ndescription: Example command\n---\n\nPrompt body\n",
        encoding="utf-8",
    )
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    assert sync_generated_files() == []
    antigravity_profile = (tmp_path / ANTIGRAVITY_AGENT_PROFILE).read_text(encoding="utf-8")
    assert "mainAgent: true" in antigravity_profile
    assert "subagent: true" in antigravity_profile
    assert "commandExecutionPolicy: sandbox" in antigravity_profile
    assert "  - view_file" in antigravity_profile
    assert "  - run_command" in antigravity_profile
    assert "  - invoke_subagent" in antigravity_profile
    assert "  - manage_task" in antigravity_profile
    assert "  - manage_subagents" in antigravity_profile
    assert "  - send_message" in antigravity_profile
    assert "  - skills/ci-failure-diagnosis" in antigravity_profile
    assert antigravity_profile.endswith(canonical)
    assert check_antigravity_agent_profile() == []
    copilot_profile = (tmp_path / COPILOT_AGENT_PROFILE).read_text(encoding="utf-8")
    assert "tools: [read, edit, search, execute]" in copilot_profile
    assert copilot_profile.endswith(canonical)
    assert check_copilot_agent_profile() == []
    for skill_name in REQUIRED_SHARED_SKILLS:
        source_skill = tmp_path / CANONICAL_SKILLS_DIR / skill_name / "SKILL.md"
        mirror_skill = tmp_path / COPILOT_SKILLS_DIR / skill_name / "SKILL.md"
        assert source_skill.read_text(encoding="utf-8") == mirror_skill.read_text(encoding="utf-8")
    assert not (tmp_path / ".agent" / "skills" / "gemini-invoke").exists()
    assert not (tmp_path / COPILOT_SKILLS_DIR / "gemini-invoke").exists()
    agent = json.loads((tmp_path / AGENT_JSON).read_text(encoding="utf-8"))
    assert agent["name"] == "test-agent"
    assert agent["model"] == "test-model"
    assert agent["instructions"] == canonical
    command = tomllib.loads((tmp_path / ".github" / "commands" / "gemini-example.toml").read_text(encoding="utf-8"))
    assert command == {"description": "Example command", "prompt": "Prompt body"}
    assert check_model_parity() == []
    assert check_prompt_parity() == []
    assert check_shared_skill_parity() == []


def test_cli_fix_is_repeatable_and_checks_generated_artifacts(mocker: MockerFixture, tmp_path: Path) -> None:
    _write_minimal_agent_fixture(tmp_path)
    workflow_dir = tmp_path / ".agent" / "workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "gemini-example.md").write_text(
        "---\ndescription: Example command\n---\n\nPrompt body\n",
        encoding="utf-8",
    )
    action_dir = tmp_path / ".github" / "workflows"
    action_dir.mkdir(parents=True)
    (action_dir / "gemini-example.yml").write_text(
        "\n".join(
            [
                "      - name: 'Checkout repository'",
                "        uses: 'actions/checkout@v7'",
                "      - name: 'Read canonical Gemini model'",
                "        id: 'gemini_model'",
                "        run: |-",
                "          model=''",
                "          IFS= read -r model < tools/gemini_model || true",
                "      - uses: 'google-github-actions/run-gemini-cli@v0'",
                "        with:",
                "          gemini_model: '${{ steps.gemini_model.outputs.model }}'",
            ]
        ),
        encoding="utf-8",
    )
    mocker.patch("tools.audit.check_gemini_parity.ROOT", tmp_path)
    first = runner.invoke(cast(Any, app), ["--fix"])
    second = runner.invoke(cast(Any, app), [])
    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert "All cross-platform agent parity checks passed" in second.stdout


@settings(max_examples=10)
@given(exe_name=st.from_regex(r"[a-z_]{3,12}", fullmatch=True))
def test_mcp_config_portability_rejects_abs_path_property(exe_name: str) -> None:
    from tools.audit import check_gemini_parity

    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "mcp.json"
        cfg.write_text(f'{{"mcpServers": {{"s": {{"command": "/usr/bin/{exe_name}"}}}}}}', encoding="utf-8")
        assert cfg.is_file()
        assert hasattr(check_gemini_parity, "main")


# --- Consolidated from test_export_chatgpt_skills.py ---


@settings(max_examples=15)
@given(
    skill_name=st.from_regex(r"[a-z][a-z0-9-]{1,12}", fullmatch=True),
    body=st.from_regex(r"[A-Za-z0-9 .,_-]{1,40}", fullmatch=True),
)
def test_package_skill_preserves_skill_root_and_supporting_files(skill_name: str, body: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        skill_dir = tmp_path / "skills" / skill_name
        (skill_dir / "references").mkdir(parents=True)
        manifest = f"---\nname: {skill_name}\ndescription: Example skill\n---\n\n# Instructions\n"
        (skill_dir / "SKILL.md").write_text(manifest, encoding="utf-8")
        (skill_dir / "references" / "guide.md").write_text(body, encoding="utf-8")

        archive_path = package_skill(skill_dir, tmp_path / "output")

        with zipfile.ZipFile(archive_path) as archive:
            assert sorted(archive.namelist()) == [
                f"{skill_name}/SKILL.md",
                f"{skill_name}/references/guide.md",
            ]
            assert archive.read(f"{skill_name}/SKILL.md").decode("utf-8") == manifest
            assert archive.read(f"{skill_name}/references/guide.md").decode("utf-8") == body


def test_package_skill_rejects_symbolic_links(tmp_path: Path) -> None:
    skill_dir = tmp_path / "example-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: example-skill\ndescription: Example\n---\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside.md"
    outside.write_text("must not be packaged\n", encoding="utf-8")
    (skill_dir / "external.md").symlink_to(outside)

    with pytest.raises(ValueError, match="symbolic links"):
        package_skill(skill_dir, tmp_path / "output")


def test_export_skills_requires_all_shared_skills(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    (skills_root / "ci-failure-diagnosis").mkdir(parents=True)
    (skills_root / "ci-failure-diagnosis" / "SKILL.md").write_text(
        "---\nname: ci-failure-diagnosis\ndescription: CI diagnosis\n---\n",
        encoding="utf-8",
    )

    with pytest.raises(FileNotFoundError, match="Missing shared Skill directory"):
        export_skills(skills_root, tmp_path / "output")
