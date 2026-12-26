
---
# <img src="https://docs.lido.fi/img/logo.svg" alt="Lido" width="46"/> Ethereum head watcher

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Bot which watches Ethereum head and handle "events" and sends notifications through Alertmanager to Discord channel.

Currently it supports:
 - new slashing events
 - unexpected exit events
 - forking events
 - consolidation and withdrawal requests (EIP-7251, EIP-7002) related to Lido validators or the Withdrawal Vault
 - deposits to the Lido withdrawal credentials that do not end up on a validator with them (see below)

## Deposit checks

The `deposit` handler takes every deposit request applied at the head whose withdrawal credentials are `0x01` or `0x02`
credentials of one of `VALID_WITHDRAWAL_ADDRESSES`, and checks which credentials the key actually ended up with. The
consensus layer takes them from the first deposit of the key with a valid signature and turns every later deposit into a
top-up, so the history is read from the beacon state the deposit was applied to: the validator registry, and the pending
deposits queue for a key that has no validator yet. A deposit of the key that comes before the first valid one is
dropped by the consensus layer: it is the `InvalidSignature` alert when it is to our credentials and is ignored
otherwise. Keys API is not involved in the decision; it only adds the operator name to the alert.

Anyone can deposit with our withdrawal credentials, so an alert may be about a deposit Lido did not make. The
alert names the module and the operator when the key is among the loaded Lido keys.

The handler is off unless `ENABLED_HANDLERS` lists `deposit`. A head gets 8 seconds for the checks; whatever is not
checked by then, or fails for any other reason, is reported with `HeadWatcherDepositCheckFailed`.

| Alert                                              | Severity | When                                                                                          |
|----------------------------------------------------|----------|-----------------------------------------------------------------------------------------------|
| `HeadWatcherDepositFrontRun`                       | critical | the validator of the key has foreign withdrawal credentials: the deposit tops it up           |
| `HeadWatcherDepositInvalidSignature`               | critical | the deposit has an invalid signature and no valid deposit of the key precedes it: ETH is lost |
| `HeadWatcherDepositWrongWithdrawalCredentialsType` | high     | the validator has our withdrawal credentials, but of the other type (`0x01` vs `0x02`)        |
| `HeadWatcherDepositCheckFailed`                    | high     | a node did not answer in time or answered something that does not match the block             |

The handler needs only the consensus layer and `VALID_WITHDRAWAL_ADDRESSES`: without them the watcher does not start,
and it logs them at startup. `WrongWithdrawalCredentialsType` takes the expected type from the deposit itself, so a
Lido deposit of the wrong type to a new key is not caught. Signatures are verified with
[blst](https://github.com/supranational/blst), built from the `vendor/blst` submodule (see below); with the handler
enabled the watcher checks the bindings on a known deposit at startup and does not start without working ones.

## Alerts in series

A block has at most two consolidation requests, so a batch of 50 validators takes 25 slots in a row, and a problem with
the batch is found in every one of them. For people to be called once and not 25 times, these alerts are made to be
grouped:

| Alert                                     | When                                                                                  |
|-------------------------------------------|---------------------------------------------------------------------------------------|
| `HeadWatcherConsolidationCLRejected`      | the consensus layer ignored the request; the likely reasons are in the same alert     |
| `HeadWatcherConsolidationOverDeposit`     | an accepted request adds up to more than 2049 ETH                                     |
| `HeadWatcherConsolidationInvalidStatus`   | the validators of an accepted request are not `active_exiting` and `active_ongoing`   |
| `HeadWatcherConsolidationRequestedToExit` | VEBO requested one of the validators of an accepted request to exit                   |

- The name has no timestamp, unlike in all other alerts. The alerts are told apart by the `slot` label, and `hour`, the
  UTC hour of the slot, is there to group by.
- They stay active for 15 minutes. `group_interval` in Alertmanager has to be shorter, or the slots are not in the next
  message.
- The slot is in `field_name` and `field_value`, which `alertmanager-discord` makes a row of a table. For Discord it
  needs `WORKING_MODE=alternative`.

With `group_by: [alertname, hour]` and `group_interval: 10m`, as in `docker/alertmanager/alertmanager.yml`, the first slot
is reported at once and the rest of the series every 10 minutes.

## Run via docker to monitor Lido validators

1. Copy `.env.example` to `.env` and fill it with your values
2. `docker-compose up -d`

## Run via local python (for development)

1. Copy `.env.example` to `.env` and fill it with your values
2. `git submodule update --init`
3. `poetry install`
4. `poetry run sh scripts/build_blst.sh` (needs `swig` and a C++ compiler) — builds the blst bindings into the venv
5. `poetry run python -m src.main`

## Run with keys file to monitor your custom validators

> All exits will be handled as unexpected for specified keys

1. Fill `docker/validators/keys.yml` with your values
2. Set `KEYS_SOURCE=file` in `.env`

> If you want to use another path, specify it in `KEYS_FILE_PATH` env variable

## Configuration sources

Every setting below is read from the environment, and — when it exists — from a JSON file whose values take precedence.
The file is how deployments that hold credentials in a secret store deliver them: a secret-store agent writes it (for
example to `/vault/secrets/config`), and the application re-reads it when it changes, so a rotated node endpoint is picked up
**without a restart**. That matters because a restart re-reads the whole validator set and every validator key — minutes
during which nothing is watched.

The file is polled by path rather than watched: the agent replaces it with an atomic rename, so a watcher attached to
the file itself would go silent after the first rotation. A reload emits one log line and increments
`ethereum_head_watcher_secrets_reloads_total{status="success"}`; a file that changed but cannot be applied leaves the
previous values in place and increments the same counter with `status="failure"`.

Only the node and Alertmanager endpoints can be swapped while the watcher runs. Any other setting in the file that
changes is logged and counted as `status="not_applied"` — it keeps its startup value until the process restarts.
`ethereum_head_watcher_secrets_file_mtime_seconds` reports the mtime of the file in force, or 0 when the configuration
came from the environment.

At startup the application logs every setting it is running with under `Effective configuration`. The four endpoint
lists are reduced to scheme and host per entry, so the log says which provider each layer is pointed at without the key
that follows it in the path or the query. The same masking is applied to every log line by the formatter, so an
exception text that embeds an endpoint URL cannot leak one either.

The formatter also redacts the configured endpoints' path, query and userinfo by value, wherever they appear. That is
what covers the failure texts `requests` and `urllib3` produce, which name the request by its path alone — there is no
scheme in them to match a URL on. The registry is extended on every rotation and never shrinks, so a key rotated out
is still redacted from an exception text logged later.

Two more rules need no configuration: the userinfo of any URL is dropped along with its path, and a credential named
in an error or a response body (`api_key`, `password`, `client_secret` and the like, an `Authorization` header, a
`Bearer` token) is replaced with `****`.

## Application Env variables

---
`LOG_LEVEL` - Application log level
* **Required:** false
* **Default:** info
---
`DRY_RUN` - Dry run mode. If true, application will not send any alerts
* **Required:** false
* **Default:** false
---
`ENABLED_HANDLERS` - Comma-separated list of configurable handlers enabled for this instance. Available handlers: `slashing`, `exits`, `consolidation`, `el_triggered_exit`, `deposit`. Chain reorganization monitoring is always enabled
* **Required:** false
* **Default:** all available handlers except `deposit`, which runs only when listed
---
`KEYS_SOURCE` - Keys source. If `keys_api` - application will fetch keys from Keys API, if `file` - application will fetch keys from `KEYS_FILE_PATH`
* **Required:** false
* **Default:** keys_api
---
`KEYS_FILE_PATH` - Path to file with keys
* **Required:** if `KEYS_SOURCE` is `file`
* **Default:** ./docker/validators/keys.yml
---
`CONSENSUS_CLIENT_URI` - Ethereum consensus layer comma separated API urls
* **Required:** true
---
`EXECUTION_CLIENT_URI` - Ethereum execution layer comma separated API urls
* **Required:** if `KEYS_SOURCE` is `keys_api`
---
`LIDO_LOCATOR_ADDRESS` - Lido locator contract address
* **Required:** if `KEYS_SOURCE` is `keys_api`
---
`LIDO_CONSOLIDATION_BUS_ADDRESS` - Lido ConsolidationBus contract address
* **Required:** false
---
`KEYS_API_URI` - Comma separated Keys API urls
* **Required:** if `KEYS_SOURCE` is `keys_api`
---
`ALERTMANAGER_URI` - Comma separated Alertmanager API urls
* **Required:** if `DRY_RUN` is `false`
---
`NETWORK_NAME` - Ethereum network name (mainnet or goerli)
* **Required:** false
* **Default:** mainnet
---
`ADDITIONAL_ALERTMANAGER_LABELS` - Additional labels for Alertmanager alerts for `HeadWatcherUser.*` alerts
* **Required:** false
* **Default:** {}
---
`SLOTS_RANGE` - Range of slots to check (for development purposes)
* **Required:** false
* **Default:** undefined
---
`CYCLE_SLEEP_IN_SECONDS` - Sleep time between main app task cycles
* **Required:** false
* **Default:** 1
---
`PROMETHEUS_PORT` - Prometheus port
* **Required:** false
* **Default:** 9000
---
`PROMETHEUS_PREFIX` - Prometheus metrics prefix
* **Required:** false
* **Default:** ethereum_head_watcher
---
`HEALTHCHECK_SERVER_PORT` - Healthcheck server port
* **Required:** false
* **Default:** 9010
---
`HEALTHCHECK_SERVER_HOST` - Healthcheck server bind address
* **Required:** false
* **Default:** 0.0.0.0
---
`MAX_CYCLE_LIFETIME_IN_SECONDS` - Max cycle lifetime in seconds for healthcheck
* **Required:** false
* **Default:** 3000
---
`KEYS_API_REQUEST_TIMEOUT` - Keys API request timeout in seconds
* **Required:** false
* **Default:** 180
---
`KEYS_API_REQUEST_RETRY_COUNT` - Keys API request retries
* **Required:** false
* **Default:** 3
---
`KEYS_API_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS` - Keys API request retry timeout in seconds
* **Required:** false
* **Default:** 5
---
`CL_REQUEST_TIMEOUT` - Consensus layer request timeout in seconds
* **Required:** false
* **Default:** 180
* **Note:** This variable don't change timeout for requests to blocks for keeping in sync with Ethereum head
---
`CL_REQUEST_RETRY_COUNT` - Consensus layer request retries
* **Required:** false
* **Default:** 3
* **Note:** This variable don't change retries for requests to blocks for keeping in sync with Ethereum head
---
`CL_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS` - Consensus layer request retry timeout in seconds
* **Required:** false
* **Default:** 5
* **Note:** This variable don't change timeout for requests to blocks for keeping in sync with Ethereum head
---
`VALIDATORS_INDEX_INCREMENTAL` - Refresh the validators index incrementally. After the initial full scan only validators with unknown indexes are fetched on every epoch (the validator registry is append-only). If `false`, the full validator set is downloaded and parsed on every epoch (legacy behavior)
* **Required:** false
* **Default:** true
---
`VALIDATORS_INDEX_CHUNK_SIZE` - Pagination page size for the incremental refresh: validator indexes requested per page.
* **Required:** false
* **Default:** 8192
---
`VALIDATORS_INDEX_REFETCH_TAIL` - Number of the most recent known validator indexes re-fetched on every incremental refresh to protect the index against reorgs near the head. `0` disables the tail re-fetch
* **Required:** false
* **Default:** 256
---
`EL_REQUEST_TIMEOUT` - Execution layer request timeout in seconds
* **Required:** false
* **Default:** 5
---
`ALERTMANAGER_REQUEST_TIMEOUT` - Alertmanager request timeout in seconds
* **Required:** false
* **Default:** 2
---
`ALERTMANAGER_REQUEST_RETRY_COUNT` - Alertmanager request retries
* **Required:** false
* **Default:** 2
---
`ALERTMANAGER_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS` - Alertmanager request retry timeout in seconds
* **Required:** false
* **Default:** 1
---
`VALID_WITHDRAWAL_ADDRESSES` - A comma-separated list of addresses. Triggers a critical alert if a monitored
execution_request contains a source_address matching any of these addresses. Deposits to `0x01`/`0x02` withdrawal
credentials of these addresses are checked by the `deposit` handler. If empty, the other handlers take the Withdrawal
Vault address from the Lido Locator when an execution layer is configured.
* **Required:** with the `deposit` handler
* **Default:** []
---
`DISABLE_UNEXPECTED_EXIT_ALERTS` - A comma-separated list of module indexes for which unexpected exit alerts are
disabled.  
* **Required:** false
* **Default:** []
---
`EVENTS_SEARCH_STEP` - Maximum length of a range for `eth_getLogs` EL method calls.
* **Required:** false
* **Default:** 10000
---
`SECRETS_FILE_PATH` - Path to a JSON file of settings that override the environment. Absent is normal — it means every
setting comes from the environment.
* **Required:** false
* **Default:** /vault/secrets/config
---
`SECRETS_POLL_INTERVAL_IN_SECONDS` - How often the secrets file is checked for a change.
* **Required:** false
* **Default:** 10

## Tests

`poetry run pytest` runs the whole suite. It has two halves, and both are kept on purpose:

- **hermetic** — `tests/test_watcher_offline.py` drives the watcher against a fake consensus node (`tests/node_fake.py`)
  with keys from a file, so a cycle, a slashing of one of our validators, an exit that is not ours and the reorg path
  are all checked with no provider and no credentials.
- **integration** — `tests/test_watcher.py` replays real mainnet slot ranges and asserts on the alert text those blocks
  produced: operator names, validator indices and wording that come from data nobody wrote for a test. It needs
  `CONSENSUS_CLIENT_URI`, `EXECUTION_CLIENT_URI` and `KEYS_API_URI`.

Both run by default. Without provider credentials, skip the second kind:

    poetry run pytest -m "not integration"

## Application metrics

You can see application metrics on `http://localhost:9000/metrics` endpoint 

The source of metrics:
 - src/metrics/prometheus/basic.py
 - src/metrics/prometheus/watcher.py
 - src/metrics/prometheus/rpc.py

### Blockchain RPC metrics

Calls to a consensus or execution node are also reported under common unprefixed names, so one dashboard can read them
across services. These carry no `PROMETHEUS_PREFIX`:

| Metric                       | Labels                                                                       |
|------------------------------|------------------------------------------------------------------------------|
| `http_rpc_requests_total`    | `network`, `layer`, `chain_id`, `provider`, `batched`, `response_code`, `result` |
| `http_rpc_response_seconds`  | `network`, `layer`, `chain_id`, `provider`                                   |
| `rpc_request_total`          | `network`, `layer`, `chain_id`, `provider`, `method`, `result`, `rpc_error_code` |

`layer` is `cl` or `el`. `chain_id` is read once at startup — from the consensus spec and from `eth_chainId` — and
reads `unknown` until it is. `provider` is the endpoint's last two DNS labels, or host and port when there are no two
labels to cut to (an address, or a single-label in-cluster name). `method` is the beacon endpoint template on the
consensus side and the JSON-RPC method on the execution side. `response_code` is aggregated to `2xx`, `4xx`, `5xx`, and
is empty when the request never got a response.

The Keys API and the Alertmanager are not blockchain RPC and are not reported here. The
`ethereum_head_watcher_*_requests_duration` histograms are unchanged.

### Build info

`ethereum_head_watcher_build_info` comes from `build-info.json` at the working directory. When
`BUILD_COMMIT` is set, the image writes that file from the `BUILD_VERSION`, `BUILD_BRANCH` and `BUILD_COMMIT` build
arguments; otherwise it keeps the file from the checkout, which has the placeholder the release pipeline substitutes into.

### Healthcheck endpoints

The healthcheck server serves three paths:

| Path       | Reports                                                                                                                 | Used by                          |
|------------|-------------------------------------------------------------------------------------------------------------------------|----------------------------------|
| `/pulse/`  | last cycle is newer than `MAX_CYCLE_LIFETIME_IN_SECONDS`. A GET also *records* a cycle, so it cannot be used as a probe | Docker `HEALTHCHECK`             |
| `/healthz` | this process is up and serving. Read-only                                                                               | liveness probe                   |
| `/readyz`  | the watcher has handled its first head, which it does only once the keys and the validator index have loaded. Read-only, one-way | startup and readiness probes     |

Neither `/healthz` nor `/readyz` reports staleness. A liveness failure would restart the process and cost a full re-read
of the validator set and of every validator key; a readiness failure could take the instance out of the scrape targets,
turning a flat metric into an absent one. A stuck watcher is an alert on the metrics (`HeadBlockIsNotChanging`,
`EHWStuckBotProcessing`), not a restart.

## Release flow

To create new release:

1. Merge all changes to the `main` branch
1. Navigate to Repo => Actions
1. Run action "Prepare release" action against `main` branch
1. When action execution is finished, navigate to Repo => Pull requests
1. Find pull request named "chore(release): X.X.X" review and merge it with "Rebase and merge" (or "Squash and merge")
1. After merge release action will be triggered automatically
1. Navigate to Repo => Actions and see last actions logs for further details 
