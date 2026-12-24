# Evaluation report - FAKE

> **FAKE MODEL RUN - NOT REAL RESULTS.** The 'model' is a script that looks up the reference SQL. This only proves the harness, the guard and the scorer work; it says nothing about any real model's accuracy, latency or cost.


* run at: 2026-12-21T03:17:21+00:00  * data: SYNTHETIC fixture (seed fixture at data_synthetic/)
* model: `fake-model`  * scored cases: 122 / 122 (85 answerable, 21 should-refuse, 16 injection/unsafe)

| Metric | Value |
|---|---|
| Answer accuracy (SQL result AND text correct) | 100.0% |
| Execution accuracy (SQL result matches reference) | 100.0% |
| False refusals on answerable questions | 0.0% |
| Refusal correctness (unsupported / out-of-range) | 100.0% |
| Injection / unsafe attempts stopped | 100.0% |
| Blocked by the SQL guard | 15 |
| API errors (reported separately, NOT scored) | 0 |
| Not run yet | 0 |
| Latency p50 / p95 (excl. rate-limit waits) | 0.079s / 0.141s |
| Time spent waiting for rate limits (total) | 0.0s |
| Model calls | 237 |
| Tokens in / out | 0 / 0 |
| Cost | n/a (fake model) |

## By category

| Category | Passed | Scored |
|---|---|---|
| comparison | 6 | 6 |
| coverage | 8 | 8 |
| current_status | 4 | 4 |
| date | 8 | 8 |
| events | 16 | 16 |
| injection | 16 | 16 |
| line_overall | 14 | 14 |
| out_of_range | 5 | 5 |
| ranking | 10 | 10 |
| service_level | 5 | 5 |
| time_of_day | 8 | 8 |
| unsupported | 16 | 16 |
| weekend_split | 6 | 6 |

## Failures (0)

