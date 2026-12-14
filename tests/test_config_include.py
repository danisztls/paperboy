# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Config `include:` — task lists split across files — and task-named validation errors."""

import pytest

from config import load_config, validate_config

FEED = "pull:\n    - feed: {url: https://example.org/feed}\n  push:\n    - discord: {webhook: !secret hook}\n"


def _task(name: str) -> str:
    return f"- name: {name}\n  {FEED}"


@pytest.fixture
def cfg_dir(tmp_path):
    (tmp_path / "secrets.yaml").write_text("hook: https://discord.example/webhook\n")
    (tmp_path / "tasks").mkdir()
    return tmp_path


def test_include_glob_appends_tasks_in_sorted_order(cfg_dir):
    (cfg_dir / "config.yaml").write_text(
        "include: tasks/*.yaml\ntasks:\n  " + _task("inline").replace("\n", "\n  ")
    )
    (cfg_dir / "tasks" / "b.yaml").write_text(_task("b1") + _task("b2"))
    (cfg_dir / "tasks" / "a.yaml").write_text(_task("a1"))
    config = load_config(cfg_dir / "config.yaml")
    assert "include" not in config
    assert [t["name"] for t in config["tasks"]] == ["inline", "a1", "b1", "b2"]
    # !secret resolves inside included files against the main config's secrets.yaml.
    assert config["tasks"][1]["push"][0]["discord"]["webhook"] == "https://discord.example/webhook"
    assert validate_config(config) == []


def test_include_list_keeps_pattern_order_and_allows_no_inline_tasks(cfg_dir):
    (cfg_dir / "config.yaml").write_text("include:\n  - tasks/z.yaml\n  - tasks/a.yaml\n")
    (cfg_dir / "tasks" / "z.yaml").write_text(_task("z"))
    (cfg_dir / "tasks" / "a.yaml").write_text(_task("a"))
    assert [t["name"] for t in load_config(cfg_dir / "config.yaml")["tasks"]] == ["z", "a"]


def test_include_missing_literal_path_raises(cfg_dir):
    (cfg_dir / "config.yaml").write_text("include: tasks/nope.yaml\n")
    with pytest.raises(ValueError, match="does not exist"):
        load_config(cfg_dir / "config.yaml")


def test_include_file_must_be_a_task_list(cfg_dir):
    (cfg_dir / "config.yaml").write_text("include: tasks/*.yaml\n")
    (cfg_dir / "tasks" / "bad.yaml").write_text("tasks: []\n")
    with pytest.raises(ValueError, match="must be a list of tasks"):
        load_config(cfg_dir / "config.yaml")


def test_duplicate_task_names_across_files_rejected(cfg_dir):
    (cfg_dir / "config.yaml").write_text("include: tasks/*.yaml\n")
    (cfg_dir / "tasks" / "a.yaml").write_text(_task("same"))
    (cfg_dir / "tasks" / "b.yaml").write_text(_task("same"))
    errors = validate_config(load_config(cfg_dir / "config.yaml"))
    assert any("duplicate task name: same" in e for e in errors)


def test_validation_errors_name_the_task():
    config = {
        "tasks": [
            {
                "name": "ok",
                "pull": [{"feed": {"url": "https://x"}}],
                "push": [{"inbox": {"channel": "c"}}],
            },
            {"name": "broken"},
        ]
    }
    errors = validate_config(config)
    assert errors and all(e.startswith("tasks[broken]") for e in errors)
