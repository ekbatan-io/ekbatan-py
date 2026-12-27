# Ledger: open items, group 1 (Python)

Asked on 2026-12-26: the user approved group 1 of the cross-port open items ("do as you said").
Each item's full text is in `ekbatan-rs/docs/OPEN-ITEMS.md`. Items 3, 7 and 15 are the user's to
decide and are not touched here; where a page describes them, it states today's behaviour.

Every row is settled by a run. Judgement calls go to `DECISIONS-TO-REVIEW.md`.

| # | Item | State | Proof |
|---|---|---|---|
| 8 | "Types across ports" page, docs + website | done, EKB-0647 | every Python fact on it run (nanoseconds cut, year 10000 refused, offsets kept, `[Asia/Tehran]` refused, NaN as `"NaN"`, 300 digits kept); links 821/821, 36 pairs, website 61 pages, 0 broken |
| 9 | The upgrading notes move to one Upgrading page | done, EKB-0648 | 4 notes, by the version you come from (0.3.x; before 0.1.0, from `git tag --contains`); one-line links left; no old anchor left in the built site |
| 10 | The typed reader and text in a number field: match Java | done, EKB-0646 | Java did NOT accept everything: 270 answers recorded from Jackson 3.1.8; before 153 of 281 checks failed, after 0 (2 kept differences); unit 2690 passed |
| 12 | Bug 15: cron styles read as Java's cron-utils reads them | done, EKB-0650 | twin against Java db-scheduler 16.12.0: 364 cases 262 -> 364 matching; widened to 1,998 (5 starts, nicknames, leap Februaries, clock changes) 1,422 -> 1,982, the 16 left are clock changes (bug 10, left as is); new test fails 560 cases on the old code; QUARTZ's 56,477 recorded cases still pass; unit 1,053 passed; ruff, mypy clean |
| 13 | MySQL/MariaDB multi-row update keeps fractions of a second with a NULL row | not present, test kept, EKB-0645 | 112 passed on all four databases, both modes; with the column made `DATETIME` (no fraction) it fails |
| 14 | Pulsar: expected to work, not tested | done, EKB-0647 + EKB-0651 | every Pulsar mention checked (13, docs + website): the types page's Brokers section says Kafka is run end to end and Pulsar is expected to work, not tested; the saga pages, the one place Pulsar sat behind Debezium, now say the same and link there; the rest name Pulsar only as a broker your own handler publishes to with your own client. Links all resolve, 36 pairs, 61 pages, 0 broken |
| 16 | The MySQL/MariaDB examples, and the setup guide, log in as an app user with the narrow grant | done, EKB-0649 (examples) + EKB-0652 (guide) | examples: uv-mysql 8/8 and pip-async-mariadb 8/8 (init.sql in the wheel); with the grant widened to `*.*` the new grant test fails. Guide (website only, it has no docs twin): followed as written in an empty folder by `scripts/check-setup-guide.py`, MySQL uv sync ok in 32s and MariaDB pip async ok in 38s; without the `init.sql` mount the first migration fails as `wallet`: "Access denied ... to database 'wallet_eventlog'" |

## Notes

### 12: the first run found more than bug 15's four kinds

A new twin of the four styles croniter reads, against Java db-scheduler 16.12.0's own
`CronSchedule` (`db-scheduler/scripts/cron-oracle/`): 364 cases, each one field varied at a time
plus five with both day fields set, six chained times from 2026-01-30T23:59:59Z in UTC.
**262 of 364 matched** before any change. Besides bug 15's four kinds, Java and Python differ on:
both day fields set (Java needs both to match in SPRING53, SPRING and CRON4J; croniter takes
either), ranges that wrap (`22-2`, `NOV-FEB`, `10-5`: Java refuses them or takes only the first
value), `L`, `W`, `L-n`, `LW`, `nL` and `#` per style, `?` in the five-field styles, and
`L` inside a day-of-month list. The old 272-case kit was in a scratchpad and is gone; the new
kit covers its four kinds and the rest.

### 12: the fix

All five cron-utils definitions are ported (`_quartz.py` became `_cron_utils.py`); every style
is read the way cron-utils reads it and handed to croniter as plain lists, ANDing the day fields
with `day_or=False` where Java does. croniter still computes the times. Kept, in `PORTING.md`:
clock changes (bug 10) and a leap-year-dependent February day after 2099. Decisions 3 to 6 in
`DECISIONS-TO-REVIEW.md`.
