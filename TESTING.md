# Testing aqua-bribes

## Offline GitHub Actions checks

Run the same Django checks and tests as the `test` job locally.

```sh
docker compose -f compose.ci.yml run --build --rm test
docker compose -f compose.ci.yml down -v
```

The test containers use a PostgreSQL Unix socket and have no external network.
The image build needs network access to install locked dependencies.
CI excludes the `stellar_testnet` tag. The other tests below use the original
Docker setup, which can fund accounts and submit transactions on Stellar Testnet.
Run the networked suite only when authorized.

## Full suite with lint, imports and Stellar Testnet

```sh
docker compose -f docker/docker-compose.test.yml -p aquabribes_test \
  up --build --abort-on-container-exit --exit-code-from backend
docker compose -f docker/docker-compose.test.yml -p aquabribes_test down -v
```

This runs `scripts/runtests.sh`:

1. `manage.py check`
2. `manage.py makemigrations --dry-run --check`
3. `flake8 .`
4. `isort . --check-only --rr`
5. `manage.py test --noinput --keepdb`

Flake8/isort will fail if any pre-existing style violations sit in files you
did not touch; see the "tests-only" flow below for dev iteration.

## Tests only (skip lint / imports) — dev and audit verification

```sh
# one-time — leave db up for the session
docker compose -f docker/docker-compose.test.yml -p aquabribes_test up -d db

# run the whole suite
docker compose -f docker/docker-compose.test.yml -p aquabribes_test run --rm backend \
  bash -c "/code/scripts/wait-for-it.sh db:5432 -t 60 && /code/scripts/run_django_tests.sh"

# run a specific TestCase / module / method
docker compose -f docker/docker-compose.test.yml -p aquabribes_test run --rm backend \
  bash -c "/code/scripts/wait-for-it.sh db:5432 -t 60 && /code/scripts/run_django_tests.sh \
  aquarius_bribes.rewards.tests.ReconcileAndMonitoringTests -v 2"

# shut down when done
docker compose -f docker/docker-compose.test.yml -p aquabribes_test down -v
```

`run_django_tests.sh` wraps `manage.py check` + `makemigrations --dry-run --check`
+ `manage.py test --noinput --keepdb "$@"` — forwards any extra args.

`--keepdb` persists the test database across runs, so the second invocation
skips schema setup and is noticeably faster.

## Notes

- `-p aquabribes_test` pins a dedicated Compose project name; use it in every
  command so `down -v` only removes this project's volumes.
- `depends_on: [db]` is declared in `docker-compose.test.yml`, so `compose run`
  auto-starts the db service if it is not already up.
- Tests write to `postgres://test:test@db/test` via `DATABASE_URL` injected by
  the compose file; no local Postgres needed.
- The compose file uses `config.settings.test`, which generates a throwaway
  `BRIBE_WALLET_SIGNER` per run, so no wallet variable is needed for tests.

## Bribe ingestion cursor rollout

Migration `bribes.0010_bribeingestioncursor` is schema-only. After it is
applied, the first loader run for each collector account starts from the
first page of the claimable balances currently returned by Horizon. Existing
`Bribe.claimable_balance_id` uniqueness keeps accepted rows idempotent; the new
cursor advances only after the complete page transaction succeeds.

Migration `bribes.0011_merge_ingestion_cursor_and_soroban_labels` joins the
cursor migration with `0010_soroban_token_labels` from master. It has no
database operations and preserves both existing migration names, including
for databases that already applied either branch.

Before rollout, confirm the affected environment using the deployed release,
host and deployment inventory. Apply migrations before starting the updated
loader. Verify forward cursor progress, continued ingestion of new valid
bribes, and that repeated warnings for the same skipped balances stop.
