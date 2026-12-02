"""The lab's settings, from the environment (Vercel) or the lab's own .env (local). The keys stay in this process:
they are never logged, written to the lab's database, or sent to the browser."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

from .studio import Org

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)  # real environment variables win

ON_VERCEL = bool(os.environ.get("VERCEL"))

#: Where the lab writes its files. Vercel only allows /tmp, which is wiped between instances.
DATA_DIR = Path(os.environ.get("LAB_DATA_DIR") or ("/tmp/agent-migration-lab" if ON_VERCEL else ROOT / "data"))


def setting(name: str) -> str:
    return (os.environ.get(name) or "").strip().strip('"').strip("'")


def orgs() -> dict[str, Org]:
    return {
        "org1": Org("org1", "Organisation 1", setting("MIGRATION_TEST_1")),
        "org2": Org("org2", "Organisation 2", setting("MIGRATION_TEST_2")),
    }
