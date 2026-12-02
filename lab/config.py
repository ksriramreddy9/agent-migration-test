"""The two test organisations, from madison-backend/.env (MIGRATION_TEST_1, MIGRATION_TEST_2). The keys stay in this
process: they are never logged, written to the lab's database, or sent to the browser."""

from dotenv import dotenv_values

from .migrate import MADISON_BACKEND
from .studio import Org


def _key(name: str) -> str:
    value = dotenv_values(MADISON_BACKEND / ".env").get(name) or ""
    return value.strip().strip('"').strip("'")


def orgs() -> dict[str, Org]:
    return {
        "org1": Org("org1", "Organisation 1", _key("MIGRATION_TEST_1")),
        "org2": Org("org2", "Organisation 2", _key("MIGRATION_TEST_2")),
    }
