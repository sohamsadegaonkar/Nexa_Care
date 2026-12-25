# Round 1 PostgreSQL pooling and restore drill

25 December 2026 · Synthetic qualification based on [#116](https://github.com/sohamsadegaonkar/Nexa_Care/pull/116) at `7c541d4`.

## Run in an isolated environment

Use the test dependencies and a disposable PostgreSQL 16 cluster with matching
`pg_dump` and `pg_restore` on PATH. Use the Partition B test environment in
`.github/workflows/ci.yml`. The local role must be able to create databases.
Supply credentials only through the isolated test environment. Set
`ENVIRONMENT=test` and `NEXA_ALLOW_DISPOSABLE_TEST_DB=1`. Both database URLs
must refer to the same synthetic database on 127.0.0.1 with an explicit port,
a name starting with `nexa_qual_` and no query options. Never use a port forward,
shared environment, application secrets, existing backup or real patient data.

```sh
python -m alembic upgrade head
python -m pytest -q --tb=short tests/test_local_database_pool.py tests/test_database_tls_contract.py tests/test_erasure_registry.py tests/integration/test_pool_qualification_postgres.py tests/integration/test_backup_restore_postgres.py
```

Use a fresh cluster per run. Dispose of the entire scratch cluster after use.
The mixed workload leaves synthetic provider fixtures in the disposable test
database. The restore drill creates three uniquely named databases from template0
and drops only the databases whose creation succeeded. It uses a private temporary
directory. If interrupted, keep the scratch cluster and any dump isolated until
disposed of. Never attach a restored copy to readers, workers or outbound integrations.

## Pooling

The API keeps NullPool by default. To exercise pooling locally, set
`NEXA_LOCAL_DB_POOL_SIZE=8` and restart the process. To roll back, unset the
variable or set it to zero and restart. Nonzero values require local, development
or test mode, numeric loopback, an explicit port, asyncpg and no URL query.
Use a direct server only. Loopback cannot identify a tunnel or proxy.

The test range is 2–32 connections per process with no overflow, a one-second
checkout wait and a two-second DISCARD ALL timeout. Keep pre-ping, verified TLS
where configured and disabled statement caches. Budget for every process,
worker, migration and operator, including independent audit transactions.
Two connections can service a single owner and journal. Concurrent owners can
still exhaust the pool. Defer work if durable audit is unavailable.

Each profile runs four readers (25 timeline pages each), eight distinct encrypted
uploads and eight independent cleanup audit requests followed by caller rollback.
It checks exact timeline identities, upload/job/idempotency/outbox counts, durable
requests, no false completion and released checkouts. Authority and scanner
responses are simulated. No HTTP, OCR, remote storage or actual deletion is timed.

| Single Windows run, PostgreSQL 16.16 | Fresh | Pool of 8 |
| --- | ---: | ---: |
| Physical connections opened | 140 | 8 |
| Peak simultaneous checkouts | 7 | 8 |
| Mixed operations per second | 15.19 | 99.17 |
| Read checkout p95, ms | 307.11 | 7.18 |
| Read p95 including checkout, ms | 441.49 | 62.55 |
| Upload p95, ms | 1113.00 | 469.92 |
| Journal p95, ms | 781.76 | 384.00 |

These timings include cold connections. With eight samples the write p95 is
the maximum. They are observations, not performance thresholds. Repeat under
representative network latency, worker concurrency, failover and connection
limits before proposing hosted pooling or sharding.

## Restore and hold criteria

The drill freezes a synthetic source at two points using custom-format dumps,
real local envelope encryption and an independently retained current erasure set
and audit head. Restore uses a single transaction and excludes ownership and grants.
The fixture has one audit partition, three synthetic patients and 69 vitals.
One erasure precedes both backups. A second follows the first backup.

1. Check the schema revision, exact erasure set, absence of blocked patient keys,
   audit links and equality to the current healthy head. Treat missing, malformed,
   unreachable or stale evidence as a hold.
2. The older copy has a wrapped key and lacks the later denial. In quarantine,
   replay the missing block with access-blocked assurance only and remove the
   restored synthetic keys. Repeat to verify idempotency. Confirm a warm reader
   cannot decrypt, provision a key or read the erased timeline. Check the control.
3. Keep the older copy on hold. Its internally consistent audit chain is behind.
   Never fabricate later events. The current copy must match the trusted head,
   deny both erased patients and serve the control through a cold reader.

The measured restores took 2.17 s and 4.38 s. Two replay passes took 232 ms.
These numbers exclude provisioning and recovery of an independent trusted source.
This test performs no production restoration or cutover. It does not qualify
cloud snapshots, point-in-time recovery, backup retention, KMS deletion,
permissions, object versions, all tenant chains, recovery objectives or historical
irrecoverability. A live recovery needs independent durable erasure evidence
and audit continuity through the approved cutover point. Preserve the existing
backup assurance flag until that evidence exists.
