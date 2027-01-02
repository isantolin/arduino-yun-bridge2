#!/usr/bin/env python3
"""Validate and synchronize cross-platform agent configuration and Gemini workflows."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path, PureWindowsPath
from typing import Annotated, cast

import typer
import yaml

ROOT = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)
SYMLINKS = {"AGENTS.md": "GEMINI.md", ".copilot-instructions": "GEMINI.md"}
ANTIGRAVITY_AGENT_PROFILE = Path(".agent/agents/openwrt-architect-arduino/agent.md")
COPILOT_AGENT_PROFILE = Path(".github/agents/openwrt-architect-arduino.agent.md")
COPILOT_AGENT_TOOLS = ("read", "edit", "search", "execute")
AGENT_JSON = Path(".agent/agents/openwrt-architect-arduino/agent.json")
MODEL_FILE = Path("tools/gemini_model")
CHATGPT_SKILL_EXPORT_SCRIPT = Path("tools/export_chatgpt_skills.py")
CANONICAL_SKILLS_DIR = Path(".agents/skills")
COPILOT_SKILLS_DIR = Path(".github/skills")
REQUIRED_SHARED_SKILLS = (
    "ci-failure-diagnosis",
    "protobuf-protocol-change",
    "embedded-resource-audit",
    "openwrt-runtime-debugging",
    "code-change-verification",
    "security-crypto-review",
    "code-review",
)
ANTIGRAVITY_AGENT_TOOLS = (
    "view_file",
    "list_dir",
    "find_by_name",
    "grep_search",
    "search_web",
    "read_url_content",
    "run_command",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "invoke_subagent",
    "manage_task",
    "manage_subagents",
    "send_message",
)
ANTIGRAVITY_AGENT_SKILLS = tuple(f"skills/{name}" for name in REQUIRED_SHARED_SKILLS)
COPILOT_SCOPED_INSTRUCTIONS = (
    Path(".github/instructions/python.instructions.md"),
    Path(".github/instructions/firmware.instructions.md"),
    Path(".github/instructions/protocol.instructions.md"),
    Path(".github/instructions/openwrt.instructions.md"),
)
OBSOLETE_COPILOT_FILE = Path(".github/copilot-instructions")


def _load_json_object(path: Path, label: str) -> tuple[dict[str, object] | None, str | None]:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"Cannot read {label}: {exc}"
    if not isinstance(raw, dict):
        return None, f"{path.relative_to(ROOT)} must contain a JSON object"
    return cast(dict[str, object], raw), None


def _dir_snapshot(directory: Path) -> dict[str, bytes]:
    return {p.relative_to(directory).as_posix(): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


def _parse_frontmatter(path: Path) -> tuple[dict[str, object], str]:
    """Return YAML frontmatter and the remaining Markdown body."""
    content = path.read_text(encoding="utf-8")
    if not content.startswith("---\n"):
        raise ValueError(f"{path}: missing YAML frontmatter")
    parts = content.split("---", 2)
    if len(parts) != 3:
        raise ValueError(f"{path}: unterminated YAML frontmatter")
    raw: object = yaml.safe_load(parts[1])
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: YAML frontmatter must be a mapping")
    return cast(dict[str, object], raw), parts[2].lstrip("\r\n").strip()


def _parse_md(path: Path) -> tuple[str, str]:
    """Return frontmatter description and prompt body from a workflow Markdown file."""
    frontmatter, body = _parse_frontmatter(path)
    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"{path}: frontmatter description must be a non-empty string")
    return description.strip(), body


def _workflow_names() -> set[str]:
    return {p.stem for p in (ROOT / ".agent" / "workflows").glob("gemini-*.md") if p.is_file()}


def _render_command_toml(description: str, prompt: str) -> str:
    """Render valid TOML using JSON-compatible escaped basic strings."""
    return (
        f"description = {json.dumps(description, ensure_ascii=False)}\n"
        f"prompt = {json.dumps(prompt, ensure_ascii=False)}\n"
    )


def check_chatgpt_skill_export() -> list[str]:
    """Ensure the ChatGPT upload packager covers every canonical shared Skill."""
    try:
        content = (ROOT / CHATGPT_SKILL_EXPORT_SCRIPT).read_text(encoding="utf-8")
    except OSError as exc:
        return [f"Cannot read ChatGPT Skill exporter {CHATGPT_SKILL_EXPORT_SCRIPT}: {exc}"]
    missing = [name for name in REQUIRED_SHARED_SKILLS if f'"{name}"' not in content]
    return [f"{CHATGPT_SKILL_EXPORT_SCRIPT} does not package shared Skills: {', '.join(missing)}"] if missing else []


def check_model_parity() -> list[str]:
    errors: list[str] = []
    try:
        canonical = (ROOT / MODEL_FILE).read_text(encoding="utf-8").strip()
    except OSError as exc:
        return [f"Cannot read canonical model file {MODEL_FILE}: {exc}"]
    if not canonical:
        errors.append(f"Canonical model file {MODEL_FILE} is empty")
    agent, err = _load_json_object(ROOT / AGENT_JSON, f"agent configuration {AGENT_JSON}")
    if err or agent is None:
        return errors + [err or f"{AGENT_JSON} must contain a JSON object"]
    if agent.get("model") != canonical:
        errors.append(
            f"agent.json model {agent.get('model')!r} != canonical model {canonical!r} (source: {MODEL_FILE})"
        )
    return errors


def check_mcp_config_portability() -> list[str]:
    """Reject host-specific absolute executable paths in the workspace MCP config."""
    config_path = ROOT / ".agent" / "mcp_config.json"
    rel = config_path.relative_to(ROOT)
    config, err = _load_json_object(config_path, f"MCP configuration {rel}")
    if err or config is None:
        return [err or f"{rel} must contain a JSON object"]
    servers = config.get("mcpServers")
    if not isinstance(servers, dict):
        return [f"{rel} must define an mcpServers object"]
    errors: list[str] = []
    for name, raw_cfg in cast(dict[str, object], servers).items():
        if not isinstance(raw_cfg, dict):
            errors.append(f"{rel}: {name} must be an object")
            continue
        cmd = cast(dict[str, object], raw_cfg).get("command")
        if isinstance(cmd, str) and (Path(cmd).is_absolute() or PureWindowsPath(cmd).is_absolute()):
            errors.append(f"{rel}: {name} command must resolve through PATH, not use a host-specific absolute path")
    return errors


def check_github_action_model_wiring() -> list[str]:
    """Ensure Gemini workflows load their model from tools/gemini_model."""
    workflow_dir = ROOT / ".github" / "workflows"
    required = (
        "uses: 'actions/checkout@v7'",
        "id: 'gemini_model'",
        "IFS= read -r model < tools/gemini_model",
        "uses: 'google-github-actions/run-gemini-cli@v0'",
        "gemini_model: '${{ steps.gemini_model.outputs.model }}'",
    )
    errors: list[str] = []
    for name in sorted(_workflow_names()):
        wf = workflow_dir / f"{name}.yml"
        try:
            content = wf.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"Missing or unreadable GitHub Actions workflow {wf}: {exc}")
            continue
        missing = [item for item in required if item not in content]
        if missing:
            errors.append(f"{wf.relative_to(ROOT)} is missing canonical model wiring: {', '.join(missing)}")
        elif not (
            content.index("actions/checkout@v7")
            < content.index("id: 'gemini_model'")
            < content.index("run-gemini-cli@v0")
        ):
            errors.append(f"{wf.relative_to(ROOT)} must load tools/gemini_model before invoking Gemini CLI")
    return errors


def check_prompt_parity() -> list[str]:
    errors: list[str] = []
    workflow_dir, command_dir = ROOT / ".agent" / "workflows", ROOT / ".github" / "commands"
    workflow_names = _workflow_names()
    command_names = {p.stem for p in command_dir.glob("gemini-*.toml") if p.is_file()}
    if not workflow_names:
        errors.append(f"No Gemini workflow Markdown files found in {workflow_dir}")
    errors.extend(f"Missing command TOML for workflow: {n}" for n in sorted(workflow_names - command_names))
    errors.extend(f"Orphan command TOML without workflow Markdown: {n}" for n in sorted(command_names - workflow_names))
    for name in sorted(workflow_names & command_names):
        md_path, toml_path = workflow_dir / f"{name}.md", command_dir / f"{name}.toml"
        try:
            md_desc, md_prompt = _parse_md(md_path)
            with toml_path.open("rb") as fh:
                command: dict[str, object] = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError, yaml.YAMLError, ValueError) as exc:
            errors.append(f"{name}: cannot parse workflow pair: {exc}")
            continue
        toml_desc, toml_prompt = command.get("description"), command.get("prompt")
        if not isinstance(toml_desc, str):
            errors.append(f"{toml_path}: description must be a string")
        elif md_desc != toml_desc:
            errors.append(
                f"{name}: description mismatch\n  .md  description: {md_desc!r}\n  .toml description: {toml_desc!r}"
            )
        if not isinstance(toml_prompt, str):
            errors.append(f"{toml_path}: prompt must be a string")
        elif md_prompt != toml_prompt.strip():
            errors.append(f"{name}: prompt mismatch between {md_path} and {toml_path}")
    return errors


def check_shared_skill_parity() -> list[str]:
    """Validate canonical Skills and their generated Copilot mirrors."""
    source_root, mirror_root = ROOT / CANONICAL_SKILLS_DIR, ROOT / COPILOT_SKILLS_DIR
    if not source_root.is_dir():
        return [f"Canonical shared Skills directory missing: {CANONICAL_SKILLS_DIR}"]
    source_names = {e.name for e in source_root.iterdir() if e.is_dir()}
    required_names = set(REQUIRED_SHARED_SKILLS)
    mirror_names: set[str] = {e.name for e in mirror_root.iterdir() if e.is_dir()} if mirror_root.is_dir() else set()
    errors = [
        *(
            f"Required shared Skill missing: {CANONICAL_SKILLS_DIR / n / 'SKILL.md'}"
            for n in sorted(required_names - source_names)
        ),
        *(
            f"Unexpected non-shared Skill directory: {CANONICAL_SKILLS_DIR / n}"
            for n in sorted(source_names - required_names)
        ),
        *(
            f"Orphan generated Copilot Skill mirror: {COPILOT_SKILLS_DIR / n}"
            for n in sorted(mirror_names - source_names)
        ),
        *(
            f"Missing generated Copilot Skill mirror: {COPILOT_SKILLS_DIR / n}"
            for n in sorted(source_names - mirror_names)
        ),
    ]
    for name in sorted(source_names):
        source_dir, skill_file = source_root / name, source_root / name / "SKILL.md"
        if not skill_file.is_file():
            errors.append(f"Skill directory has no SKILL.md: {skill_file.relative_to(ROOT)}")
            continue
        try:
            metadata, _ = _parse_frontmatter(skill_file)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"Invalid Skill {skill_file.relative_to(ROOT)}: {exc}")
            continue
        skill_name, desc = metadata.get("name"), metadata.get("description")
        if not isinstance(skill_name, str) or skill_name != name:
            errors.append(f"{skill_file.relative_to(ROOT)}: frontmatter name must match directory {name!r}")
        elif re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", skill_name) is None:
            errors.append(f"{skill_file.relative_to(ROOT)}: name must be lowercase kebab-case")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"{skill_file.relative_to(ROOT)}: description must be non-empty")
        mirror_dir = mirror_root / name
        if mirror_dir.is_dir() and _dir_snapshot(source_dir) != _dir_snapshot(mirror_dir):
            errors.append(f"Generated Copilot Skill mirror is stale: {mirror_dir.relative_to(ROOT)}")
    return errors


def _check_profile(rel_profile: Path, label: str, expected_fields: dict[str, object]) -> list[str]:
    try:
        metadata, profile_body = _parse_frontmatter(ROOT / rel_profile)
        canonical_body = (ROOT / "GEMINI.md").read_text(encoding="utf-8").strip()
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [f"Invalid {label} agent profile {rel_profile}: {exc}"]
    errors = [
        f"{rel_profile}: {k} must be {expected!r}, got {metadata.get(k)!r}"
        for k, expected in expected_fields.items()
        if metadata.get(k) != expected
    ]
    description = metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        errors.append(f"{rel_profile}: description must be non-empty")
    if profile_body != canonical_body:
        errors.append(f"{rel_profile}: prompt body is stale relative to GEMINI.md")
    return errors


def check_antigravity_agent_profile() -> list[str]:
    """Validate Antigravity-native tools, Skills, execution policy, and prompt body."""
    return _check_profile(
        ANTIGRAVITY_AGENT_PROFILE,
        "Antigravity",
        {
            "name": "openwrt-architect-arduino",
            "tools": list(ANTIGRAVITY_AGENT_TOOLS),
            "skills": list(ANTIGRAVITY_AGENT_SKILLS),
            "mainAgent": True,
            "subagent": True,
            "model": "inherit",
            "commandExecutionPolicy": "sandbox",
        },
    )


def check_copilot_agent_profile() -> list[str]:
    """Validate the Copilot-native agent adapter against canonical instructions."""
    return _check_profile(
        COPILOT_AGENT_PROFILE,
        "Copilot",
        {"name": "openwrt-architect-arduino", "tools": list(COPILOT_AGENT_TOOLS)},
    )


def check_copilot_instruction_parity() -> list[str]:
    errors: list[str] = []
    copilot_instructions = ROOT / ".github" / "copilot-instructions.md"
    if not copilot_instructions.is_file():
        errors.append("Missing .github/copilot-instructions.md")
    else:
        try:
            content = copilot_instructions.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"Cannot read {copilot_instructions.relative_to(ROOT)}: {exc}")
        else:
            if ".agents/skills/" not in content or ".github/skills/" not in content:
                errors.append(".github/copilot-instructions.md must identify canonical and mirrored Skill locations")
    for rel_path in COPILOT_SCOPED_INSTRUCTIONS:
        try:
            metadata, _ = _parse_frontmatter(ROOT / rel_path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"Invalid Copilot scoped instructions {rel_path}: {exc}")
            continue
        apply_to = metadata.get("applyTo")
        if not isinstance(apply_to, str) or not apply_to.strip():
            errors.append(f"{rel_path}: applyTo must be a non-empty string")
    return errors


def check_rules_parity() -> list[str]:
    canonical_path = ROOT / "GEMINI.md"
    if not canonical_path.is_file():
        return [f"Canonical rules file missing: {canonical_path}"]
    try:
        canonical = canonical_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return [f"Cannot read canonical rules file {canonical_path}: {exc}"]
    errors: list[str] = []
    if canonical.startswith("---\n"):
        errors.append("GEMINI.md must be plain Markdown without platform-specific YAML frontmatter")

    discovery = ROOT / ".agents"
    if not discovery.is_symlink():
        errors.append(".agents must remain a Git symlink to .agent")
    else:
        try:
            target = discovery.readlink().as_posix()
            if target != ".agent":
                errors.append(f".agents points to {target!r}, expected '.agent'")
            elif not (discovery / "skills").is_dir():
                errors.append(".agents/skills must resolve through the .agents -> .agent symlink")
        except OSError as exc:
            errors.append(f"Cannot inspect .agents discovery symlink: {exc}")

    for rel_path, expected_target in SYMLINKS.items():
        target_path = ROOT / rel_path
        if not target_path.is_symlink():
            errors.append(f"{rel_path} must be a symlink to {expected_target}")
            continue
        try:
            actual = target_path.readlink().as_posix()
            if actual != expected_target:
                errors.append(f"{rel_path} points to {actual!r}, expected {expected_target!r}")
            elif target_path.read_text(encoding="utf-8").strip() != canonical:
                errors.append(f"Rules mismatch: {rel_path} does not resolve to GEMINI.md")
        except OSError as exc:
            errors.append(f"Cannot read symlink {rel_path}: {exc}")

    if (ROOT / ANTIGRAVITY_AGENT_PROFILE).is_symlink():
        errors.append(f"{ANTIGRAVITY_AGENT_PROFILE} must be a generated regular file, not a symlink")
    errors.extend(check_antigravity_agent_profile())

    agent, err = _load_json_object(ROOT / AGENT_JSON, f"agent instructions from {AGENT_JSON}")
    if err or agent is None:
        errors.append(err or f"{AGENT_JSON} must contain a JSON object")
    else:
        instructions = agent.get("instructions")
        if not isinstance(instructions, str) or instructions.strip() != canonical:
            errors.append(f"Rules mismatch: {AGENT_JSON} instructions do not match GEMINI.md")

    obsolete = ROOT / OBSOLETE_COPILOT_FILE
    if obsolete.exists() or obsolete.is_symlink():
        errors.append(f"Obsolete duplicate exists: {OBSOLETE_COPILOT_FILE}; remove the duplicate file")
    for check_fn in (
        check_shared_skill_parity,
        check_copilot_agent_profile,
        check_copilot_instruction_parity,
        check_mcp_config_portability,
    ):
        errors.extend(check_fn())
    return errors


def sync_rules_to_agent_json() -> bool:
    """Synchronize agent.json instructions from canonical GEMINI.md."""
    agent_path = ROOT / AGENT_JSON
    try:
        canonical = (ROOT / "GEMINI.md").read_text(encoding="utf-8")
        agent, err = _load_json_object(agent_path, str(AGENT_JSON))
        if err or agent is None:
            raise ValueError(err or f"{AGENT_JSON} must contain a JSON object")
        agent["instructions"] = canonical
        agent_path.write_text(json.dumps(agent, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Failed to synchronize {agent_path}: {exc}", file=sys.stderr)
        return False
    print(f" Synchronized {AGENT_JSON} from GEMINI.md")
    return True


def sync_generated_agent_profiles() -> bool:
    """Generate Antigravity- and Copilot-native adapters from plain Markdown guidance."""
    try:
        canonical = (ROOT / "GEMINI.md").read_text(encoding="utf-8").strip()
        profiles = (
            (
                ANTIGRAVITY_AGENT_PROFILE,
                "\n".join(
                    [
                        "---",
                        "name: openwrt-architect-arduino",
                        "description: >-",
                        (
                            "  Principal engineering architect for Arduino MCU Bridge 2, OpenWrt, "
                            "embedded firmware, Protobuf,"
                        ),
                        "  security, and CI.",
                        "mainAgent: true",
                        "subagent: true",
                        "model: inherit",
                        "commandExecutionPolicy: sandbox",
                        "tools:",
                        *[f"  - {t}" for t in ANTIGRAVITY_AGENT_TOOLS],
                        "skills:",
                        *[f"  - {s}" for s in ANTIGRAVITY_AGENT_SKILLS],
                        "---\n",
                    ]
                ),
            ),
            (
                COPILOT_AGENT_PROFILE,
                "\n".join(
                    (
                        "---",
                        "name: openwrt-architect-arduino",
                        'description: "Principal architect for Arduino MCU Bridge 2."',
                        "tools: [read, edit, search, execute]",
                        "---\n\n",
                    )
                ),
            ),
        )
        for rel_profile, frontmatter in profiles:
            target = ROOT / rel_profile
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(frontmatter + canonical + "\n", encoding="utf-8")
            print(f" Generated {rel_profile}")
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Failed to generate agent profiles: {exc}", file=sys.stderr)
        return False
    return True


def sync_generated_skill_mirror() -> bool:
    """Generate Copilot's Skill discovery mirror from canonical shared Skills."""
    source_root, mirror_root = ROOT / CANONICAL_SKILLS_DIR, ROOT / COPILOT_SKILLS_DIR
    if not source_root.is_dir():
        print(f"Cannot find canonical Skills directory {CANONICAL_SKILLS_DIR}", file=sys.stderr)
        return False
    try:
        mirror_root.mkdir(parents=True, exist_ok=True)
        source_names = set(REQUIRED_SHARED_SKILLS)
        missing = [n for n in sorted(source_names) if not (source_root / n / "SKILL.md").is_file()]
        if missing:
            raise FileNotFoundError("Missing canonical shared Skill manifests: " + ", ".join(missing))
        for name in sorted(source_names):
            src, dst = source_root / name, mirror_root / name
            if dst.is_symlink():
                dst.unlink()
            elif dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
            print(f" Mirrored {src.relative_to(ROOT)} -> {dst.relative_to(ROOT)}")
        for dst in mirror_root.iterdir():
            if dst.is_dir() and dst.name not in source_names:
                shutil.rmtree(dst)
                print(f" Removed stale generated Skill mirror {dst.relative_to(ROOT)}")
    except OSError as exc:
        print(f"Failed to synchronize Copilot Skill mirrors: {exc}", file=sys.stderr)
        return False
    return True


def sync_workflow_commands() -> bool:
    """Generate GitHub command TOML files from canonical workflow Markdown."""
    workflow_dir, command_dir = ROOT / ".agent" / "workflows", ROOT / ".github" / "commands"
    try:
        command_dir.mkdir(parents=True, exist_ok=True)
        names = _workflow_names()
        if not names:
            raise ValueError(f"No Gemini workflow Markdown files found in {workflow_dir}")
        for name in sorted(names):
            desc, prompt = _parse_md(workflow_dir / f"{name}.md")
            (command_dir / f"{name}.toml").write_text(_render_command_toml(desc, prompt), encoding="utf-8")
            print(f" Generated .github/commands/{name}.toml")
    except (OSError, yaml.YAMLError, ValueError) as exc:
        print(f"Failed to generate GitHub command TOML files: {exc}", file=sys.stderr)
        return False
    return True


def sync_generated_files() -> list[str]:
    """Synchronize generated copies; symlinks are versioned directly in Git."""
    steps = (
        (sync_generated_agent_profiles, "Failed to generate agent discovery profiles"),
        (sync_rules_to_agent_json, "Failed to synchronize agent.json"),
        (sync_generated_skill_mirror, "Failed to generate Copilot Skill mirrors"),
        (sync_workflow_commands, "Failed to generate GitHub command TOML files"),
    )
    return [msg for fn, msg in steps if not fn()]


app = typer.Typer(
    description=(
        "Validate and synchronize cross-platform agent profiles, shared Skills, "
        "Gemini workflow commands, and model configuration."
    ),
    add_completion=False,
)


@app.command()
def main(
    fix: Annotated[
        bool,
        typer.Option(
            "--fix",
            "-f",
            description=(
                "Regenerate Antigravity/Copilot agent profiles, agent.json instructions, "
                "Copilot Skill mirrors, and command TOML files"
            ),
        ),
    ] = False,
) -> None:
    errors = sync_generated_files() if fix else []
    for check_fn in (
        check_chatgpt_skill_export,
        check_model_parity,
        check_prompt_parity,
        check_github_action_model_wiring,
        check_rules_parity,
    ):
        errors.extend(check_fn())
    if errors:
        print("PARITY FAILURES:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        raise typer.Exit(code=1)
    print(
        "All cross-platform agent parity checks passed "
        "(plain instructions, Antigravity/Copilot profiles, Skills, Gemini model, and workflow-command pairs)."
    )


if __name__ == "__main__":
    app()
