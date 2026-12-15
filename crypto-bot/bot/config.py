from __future__ import annotations

import tomllib
from pathlib import Path


def load_config(path: str | Path = "config.toml") -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)
