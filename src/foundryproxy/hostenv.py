"""Where the proxy is running: in the Docker image, or natively on Linux, macOS or Windows.

Everything that differs between those places
(default folders, how to install or sign in to the Azure CLI) is decided here, so the
rest of the code doesn't need to know.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "foundryproxy"


def in_container() -> bool:
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def system_name(platform: str | None = None) -> str:
    """``linux``, ``macos`` or ``windows``."""
    p = platform or sys.platform
    if p.startswith("win"):
        return "windows"
    if p == "darwin":
        return "macos"
    return "linux"


def default_cache_dir(platform: str | None = None, environ: dict[str, str] | None = None,
                      home: Path | None = None) -> Path:
    """The per-user cache folder for the device-code token cache, right for each system."""
    env = os.environ if environ is None else environ
    home = home or Path.home()
    system = system_name(platform)
    if system == "windows":
        base = env.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        return Path(base) / APP_NAME
    if system == "macos":
        return home / "Library" / "Caches" / APP_NAME
    base = env.get("XDG_CACHE_HOME") or str(home / ".cache")
    return Path(base) / APP_NAME


def az_install_hint(platform: str | None = None, container: bool | None = None) -> str:
    """How to install the Azure CLI where this is running."""
    if in_container() if container is None else container:
        return "The Docker image ships the Azure CLI; rebuild it with `scripts/compose.sh up -d --build`."
    system = system_name(platform)
    if system == "windows":
        return ("Install the Azure CLI: `winget install -e --id Microsoft.AzureCLI` (or the MSI from "
                "https://aka.ms/installazurecliwindows), then open a new terminal.")
    if system == "macos":
        return "Install the Azure CLI: `brew install azure-cli`."
    return ("Install the Azure CLI: https://learn.microsoft.com/cli/azure/install-azure-cli-linux "
            "(Debian/Ubuntu: `curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash`).")


def az_login_hint(container: bool | None = None) -> str:
    """How to sign in with the Azure CLI where this is running."""
    if in_container() if container is None else container:
        return ("Run `az login` on the host (its ~/.azure is mounted into the container), or without a browser: "
                "`scripts/compose.sh exec foundryproxy az login --use-device-code`.")
    return "Run `az login` in a terminal on this machine (or `az login --use-device-code` without a browser)."
