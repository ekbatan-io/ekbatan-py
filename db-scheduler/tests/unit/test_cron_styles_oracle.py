"""SPRING53, SPRING, UNIX and CRON4J against what Java db-scheduler computes, case by case.

`cron_cases/styles.jsonl.gz` holds the answers of Java db-scheduler 16.12.0's own `CronSchedule`
(cron-utils 9.2.1 inside it) for 1,998 cases: every kind of value cron-utils reads differently
from croniter, one field at a time, from five starts; the nicknames; the February specials over
a leap year; and clock changes in Amsterdam and New York. They were recorded by
`scripts/cron-oracle/compare.py`, which runs the Java; these tests need none.

For each case the Python side must do what Java does: refuse what Java refuses, and give the
same instants, chained the same way, for the rest - with one known exception, kept below.
"""

from __future__ import annotations

import gzip
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from db_scheduler.task import ExecutionComplete
from db_scheduler.task.schedule import CronSchedule, CronStyle

CASES = Path(__file__).parent / "cron_cases" / "styles.jsonl.gz"

#: A daily job at the hour a clock change skips or repeats. Java skips the day the hour does not
#: exist, and runs once when it happens twice; croniter runs at the first hour after the gap,
#: and runs twice. That is how croniter steps through a clock change, in every style, before
#: the patterns were read the cron-utils way and after - not a reading of the pattern. It is
#: bug 10 in ekbatan-py's docs/DRACULAS.md, left as is by the user's decision; pinned here so
#: that a change on either side shows.
CLOCK_CHANGES = {
    (style, pattern, zone, start)
    for style, pattern in (
        ("SPRING53", "0 30 2 * * *"),
        ("SPRING", "0 30 2 * * *"),
        ("UNIX", "30 2 * * *"),
        ("CRON4J", "30 2 * * *"),
    )
    for zone, start in (
        ("Europe/Amsterdam", "2026-03-28T12:00:00Z"),
        ("Europe/Amsterdam", "2026-10-24T12:00:00Z"),
        ("America/New_York", "2026-03-07T12:00:00Z"),
    )
} | {
    (style, pattern, "America/New_York", "2026-10-31T12:00:00Z")
    for style, pattern in (
        ("SPRING53", "0 30 1 * * *"),
        ("SPRING", "0 30 1 * * *"),
        ("UNIX", "30 1 * * *"),
        ("CRON4J", "30 1 * * *"),
    )
}


def load() -> list[dict[str, Any]]:
    with gzip.open(CASES, "rt") as lines:
        return [json.loads(line) for line in lines]


def instant(moment: datetime) -> str:
    """Java's `Instant.toString`."""
    text = moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    if moment.microsecond:
        text += f".{moment.microsecond:06d}".rstrip("0")
    return text + "Z"


def python(case: dict[str, Any]) -> str:
    """What the oracle prints, computed here: ERR, or OK and the chained times."""
    try:
        schedule = CronSchedule(case["pattern"], ZoneInfo(case["zone"]), CronStyle[case["style"]])
    except ValueError:
        return "ERR"
    moment = datetime.fromisoformat(case["start"])
    times = []
    for _ in range(case["count"]):
        following = schedule.next_execution_time(ExecutionComplete.simulated_success(moment))
        times.append(instant(following))
        if following == moment:
            break
        moment = following
    return "OK" + "".join("\t" + t for t in times)


def key(case: dict[str, Any]) -> tuple[str, str, str, str]:
    return case["style"], case["pattern"], case["zone"], case["start"]


@pytest.fixture(scope="module")
def answers() -> list[tuple[dict[str, Any], str]]:
    # A pattern that never runs logs an error each time it is asked, as Java's does.
    logging.getLogger("db_scheduler").setLevel(logging.CRITICAL)
    try:
        return [(case, python(case)) for case in load()]
    finally:
        logging.getLogger("db_scheduler").setLevel(logging.NOTSET)


def test_every_case_matches_java(answers: list[tuple[dict[str, Any], str]]) -> None:
    misses = []
    for case, mine in answers:
        java = case["java"]
        if key(case) in CLOCK_CHANGES:
            continue
        if java.startswith("ERR") and mine == "ERR":
            continue
        if java != mine:
            misses.append(f"{case['style']} {case['pattern']!r} {case['zone']} {case['start']}")
    assert not misses, f"{len(misses)} cases differ from Java, e.g. {misses[:5]}"


def test_the_clock_changes_kept_still_differ(answers: list[tuple[dict[str, Any], str]]) -> None:
    """If croniter or Java change how they step through a clock change, this says so."""
    found = {key(case) for case, mine in answers if key(case) in CLOCK_CHANGES}
    assert found == CLOCK_CHANGES, "a kept case is no longer recorded"
    for case, mine in answers:
        if key(case) in CLOCK_CHANGES:
            assert case["java"] != mine, f"now matches Java: {key(case)}"


def test_the_cases_cover_every_style_and_both_outcomes() -> None:
    cases = load()
    assert len(cases) == 1998
    for style in ("SPRING53", "SPRING", "UNIX", "CRON4J"):
        outcomes = {c["java"].split("\t")[0] for c in cases if c["style"] == style}
        assert outcomes == {"OK", "ERR"}, style
