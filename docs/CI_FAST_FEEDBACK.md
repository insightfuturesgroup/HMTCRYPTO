# Fast PR verification with full production gates

The dated [tiered release policy](release-gate.md) supersedes the release-wait
policy described below. Deployment enforcement remains unchanged until separately
implemented; owner prerequisites in that document remain unconfirmed.

The disposable PostgreSQL service is not the long pole in verification. The
previous workflow spent roughly 45 minutes running every offline and PostgreSQL
test serially in one job. Pull requests now keep real TLS-enabled PostgreSQL 17
acceptance but separate it from dependency-selected offline tests.

Pull requests select jobs by risk: documentation-only changes skip application
tests; UI-only changes run UI checks without Python/PostgreSQL jobs. Backend or
uncertain changes retain backend guards, lint, formatting, types, safety tests
and conservative PostgreSQL acceptance. Deployment-shape checks remain.
`pytest-testmon` uses dependency data
created only by a successful complete run on `main`. Missing, incompatible or
unsafe dependency data fails closed to the complete offline suite.

Changes to migrations, Alembic, Python/test dependencies, Docker test images,
CI workflows, pytest policy, or any `conftest.py` force that fallback. Unknown
file types also force it. Documentation and UI-only changes may select no
backend tests because no backend code changed. Mixed or uncertain changes cannot
use that exemption. Source/package data is never exempt merely for a Markdown suffix.

The complete suite runs after every push to `main`, every day at 02:00 IST
(`20:30 UTC`), and on manual dispatch. It publishes JUnit evidence and refreshes
the dependency database only after success. Production ARM64 image publication
must find a successful full `main` verification for the exact requested SHA.
Selection therefore shortens feedback; it does not weaken release admission.
