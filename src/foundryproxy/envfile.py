"""Read ``.env`` when the proxy runs without Docker.

In Docker, compose reads ``.env`` and hands the settings to the container. Run natively,
the proxy reads it itself:

* which file: ``--env-file PATH``, else ``ENV_FILE``, else ``.env`` in the current folder
  (no file there is fine: everything then comes from the shell);
* a variable already set in the shell wins over the file, as with compose;
* ``CONFIG_DIR`` defaults to the folder the file is in, so relative paths in it
  (``models.yaml``, ``certs``, ``secrets/proxy_password``) work from any folder.

The file is parsed with python-dotenv, which follows compose's rules for quotes, ``#``
comments; ``${VAR}`` is filled in from the shell, then the file. Inside "double quotes" a backslash starts an escape, so Windows
paths go unquoted, in 'single quotes', or with forward slashes (``C:/Users/me/...``).
"""

from __future__ import annotations

import os
import re
from collections.abc import MutableMapping
from pathlib import Path

from .config import ConfigError

ENV_FILE_VAR = "ENV_FILE"


def find_env_file(explicit: str | None = None, environ: MutableMapping[str, str] | None = None,
                  cwd: Path | None = None) -> Path | None:
    """The .env file to read, or None when there is none to read."""
    env = os.environ if environ is None else environ
    chosen = explicit or env.get(ENV_FILE_VAR) or ""
    if chosen:
        path = Path(os.path.expanduser(chosen))
        if not path.is_absolute():
            path = (cwd or Path.cwd()) / path
        if not path.is_file():
            where = "--env-file" if explicit else ENV_FILE_VAR
            raise ConfigError(f"{where}: no file at {path}. Copy env.example to .env and fill it in.")
        return path
    default = (cwd or Path.cwd()) / ".env"
    return default if default.is_file() else None


def load_env_file(path: Path, environ: MutableMapping[str, str] | None = None) -> list[str]:
    """Put the file's settings into the environment, without overriding ones already set.

    Returns the names that were set from the file.
    """
    from dotenv.parser import parse_stream

    env = os.environ if environ is None else environ
    raw: dict[str, str] = {}
    literal: set[str] = set()  # 'single-quoted' values: no ${VAR} expansion, as with compose
    try:
        with open(path, encoding="utf-8") as f:
            for binding in parse_stream(f):
                if binding.key is None or binding.value is None:
                    continue
                raw[binding.key] = binding.value
                after = binding.original.string.split("=", 1)[1].lstrip() if "=" in binding.original.string else ""
                (literal.add if after.startswith("'") else literal.discard)(binding.key)
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path} can't be read: {exc}") from None
    loaded = []
    present = {k.upper() for k in env}  # Windows: the environment ignores case
    for key, value in raw.items():
        if key.upper() in present:
            continue
        env[key] = value if key in literal else _interpolate(value, raw, env)
        loaded.append(key)
    if "CONFIG_DIR" not in present and "CONFIG_DIR" not in {k.upper() for k in loaded}:
        env["CONFIG_DIR"] = str(path.resolve().parent)
    return loaded


_VAR = re.compile(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def _interpolate(value: str, file_values: dict[str, str], environ: MutableMapping[str, str]) -> str:
    """``${VAR}``, ``${VAR:-default}`` and ``$VAR`` like compose: the shell first, then the file; ``$$`` is ``$``."""

    def sub(m: re.Match[str]) -> str:
        if m.group(0) == "$$":
            return "$"
        name = m.group(1) or m.group(3)
        found = environ.get(name, file_values.get(name, ""))
        if not found and m.group(2) is not None:
            return m.group(2)
        return found

    return _VAR.sub(sub, value)


def load_dotenv_for_cli(explicit: str | None = None) -> Path | None:
    """What the ``foundryproxy`` commands call first. Inside the Docker image there is nothing to do."""
    from .hostenv import in_container

    if in_container() and not explicit and not os.environ.get(ENV_FILE_VAR):
        return None
    path = find_env_file(explicit)
    if path is not None:
        load_env_file(path)
    return path
