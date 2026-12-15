# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""The shipped config template loads as YAML and validates."""

import pathlib
import re
import shutil

import yaml

from config import load_config, validate_config

TEMPLATE = pathlib.Path(__file__).parent.parent / "config" / "config.yaml.template"


def test_template_is_a_valid_config(tmp_path):
    # Named as shipped: the `.template` suffix must not make it read as JSON.
    config_path = tmp_path / TEMPLATE.name
    shutil.copy(TEMPLATE, config_path)
    keys = set(re.findall(r"!secret\s+(\w+)", TEMPLATE.read_text()))
    (tmp_path / "secrets.yaml").write_text(yaml.safe_dump({k: f"stand-in-{k}" for k in keys}))

    assert validate_config(load_config(config_path)) == []
