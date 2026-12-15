# SPDX-FileCopyrightText: 2026 Daniel de Souza
# SPDX-License-Identifier: AGPL-3.0-only

"""Config file loading (YAML or JSON, with `!secret` support and task files pulled in by `include:`)."""

import glob
import json
import pathlib


def _make_secret_loader(secrets: dict | None, secrets_path: pathlib.Path) -> type:
    import yaml

    class _SecretLoader(yaml.SafeLoader):
        pass

    def _secret_constructor(loader, node):
        key = loader.construct_scalar(node)
        if secrets is None:
            raise ValueError(f"!secret {key!r} used in config but {secrets_path} does not exist")
        if key not in secrets:
            raise ValueError(f"!secret {key!r} not found in {secrets_path}")
        return secrets[key]

    _SecretLoader.add_constructor("!secret", _secret_constructor)
    return _SecretLoader


def _is_json(path: pathlib.Path) -> bool:
    """JSON only by a `.json` suffix; anything else is YAML (`config.yaml.template` included)."""
    return path.suffix == ".json"


def _parse(path: pathlib.Path, secrets_loader: type | None):
    text = path.read_text()
    if _is_json(path):
        return json.loads(text)
    import yaml

    return yaml.load(text, Loader=secrets_loader or yaml.SafeLoader)


def _included_tasks(patterns, base: pathlib.Path, secrets_loader: type | None) -> list:
    """Tasks from the files the `include:` patterns name, in pattern order, each glob sorted."""
    if isinstance(patterns, str):
        patterns = [patterns]
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise ValueError("include must be a path or a list of paths (globs allowed)")
    tasks: list = []
    for pattern in patterns:
        expanded = pathlib.Path(pattern).expanduser()
        if expanded.is_absolute():
            root, rel = pathlib.Path(expanded.anchor), str(expanded.relative_to(expanded.anchor))
        else:
            root, rel = base, pattern
        if glob.has_magic(rel):
            paths = sorted(root.glob(rel))
        else:
            paths = [root / rel]
            if not paths[0].exists():
                raise ValueError(f"include {pattern!r}: {paths[0]} does not exist")
        for path in paths:
            data = _parse(path, secrets_loader)
            if data is None:
                continue
            if not isinstance(data, list):
                raise ValueError(f"include {path}: must be a list of tasks")
            tasks.extend(data)
    return tasks


def load_config(path: pathlib.Path) -> dict:
    """Read the config; tasks from the files named by a top-level `include:` follow its own."""
    secrets_loader = None
    if not _is_json(path):
        import yaml

        secrets_path = path.parent / "secrets.yaml"
        secrets = yaml.safe_load(secrets_path.read_text()) or {} if secrets_path.exists() else None
        secrets_loader = _make_secret_loader(secrets, secrets_path)
    config = _parse(path, secrets_loader)
    if isinstance(config, dict) and "include" in config:
        included = _included_tasks(config.pop("include"), path.parent, secrets_loader)
        config["tasks"] = (config.get("tasks") or []) + included
    return config
