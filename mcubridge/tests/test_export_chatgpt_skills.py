"""Tests for ChatGPT Skill ZIP export."""

from __future__ import annotations

from pathlib import Path
import tempfile
import zipfile

from hypothesis import given, settings, strategies as st
import pytest

from tools.export_chatgpt_skills import export_skills, package_skill


@settings(max_examples=15)
@given(
    skill_name=st.from_regex(r"[a-z][a-z0-9-]{1,12}", fullmatch=True),
    body=st.from_regex(r"[A-Za-z0-9 .,_-]{1,40}", fullmatch=True),
)
def test_package_skill_preserves_skill_root_and_supporting_files(
    skill_name: str, body: str
) -> None:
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
