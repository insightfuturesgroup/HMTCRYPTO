"""Container entry point for the reviewed host safe-stop document."""

from __future__ import annotations

import asyncio

from hmt_crypto.api.safe_stop import safe_to_stop
from hmt_crypto.api.settings import ControlRuntimeSettings
from hmt_crypto.persistence.db import Database


async def _run() -> bool:
    settings = ControlRuntimeSettings()
    database = Database(settings.database_runtime_config())
    try:
        return await safe_to_stop(database)
    finally:
        await database.aclose()


def main() -> int:
    if asyncio.run(_run()):
        print("PASS: gates closed, reconciliation fresh and no execution exposure")
        return 0
    print("FAIL: safe-stop prerequisites not satisfied")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
