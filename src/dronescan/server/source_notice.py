# SPDX-License-Identifier: AGPL-3.0-or-later
"""Source code notice (KAN-74, AGPL-3.0 section 13): licence, link to the sources and version.

Only data and a link: nothing here is fetched at runtime (CLAUDE.md rule 3).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from pydantic import BaseModel, Field

from dronescan import __version__
from dronescan.common.config import ServerSettings

LICENSE_ID = "AGPL-3.0-or-later"
LICENSE_NAME = "GNU Affero General Public License, Version 3 oder neuer"
GIT_TIMEOUT_S = 2.0


class SourceNotice(BaseModel):
    license: str = Field(description="SPDX identifier of the project licence.")
    license_name: str
    source_url: str = Field(description="Public repository with the corresponding source code.")
    version: str
    commit: str | None = Field(description="Commit of this build, if known.")
    text: str = Field(description="Notice in German for display.")


def checkout_commit(root: Path) -> str | None:
    """HEAD of the checkout at ``root``; None without the git tool or outside a checkout."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = done.stdout.strip()
    return commit if done.returncode == 0 and len(commit) >= 7 else None


def build_notice(server: ServerSettings, root: Path | None = None) -> SourceNotice:
    """Notice for the configured source link; the commit comes from settings or the checkout."""
    commit = server.source_commit or checkout_commit(root or Path(__file__).parent)
    build = f"Version {__version__}" + (f", Commit {commit[:12]}" if commit else "")
    text = (
        f"drone-scan steht unter der {LICENSE_NAME} ({LICENSE_ID}). "
        f"Den Quellcode dieser Version ({build}) erhalten Sie unter {server.source_url}."
    )
    return SourceNotice(
        license=LICENSE_ID,
        license_name=LICENSE_NAME,
        source_url=server.source_url,
        version=__version__,
        commit=commit,
        text=text,
    )
