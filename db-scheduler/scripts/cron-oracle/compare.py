"""Twin run: SPRING53, SPRING, UNIX and CRON4J against Java db-scheduler's own CronSchedule
(Dracula bug 15).

    uv run python scripts/cron-oracle/compare.py            # run Java and Python, compare
    uv run python scripts/cron-oracle/compare.py --record   # also rewrite the test fixture

Every case is one pattern in one style and zone, asked for its next times from one start, each
time chained from the one before as the scheduler does. The patterns vary one field at a time -
every kind of value cron-utils reads differently from croniter - from five starts (a month end,
a common and a leap February, a fraction of a second, the year's end); then the nicknames, the
February specials over a leap year, and clock changes in Amsterdam and New York. A pattern the
constructor refuses is ERR on either side. The recorded Java answers become
`tests/unit/cron_cases/styles.jsonl.gz`, which the unit tests read, so CI needs no Java.
"""

from __future__ import annotations

import gzip
import json
import pathlib
import subprocess
import sys
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

HERE = pathlib.Path(__file__).resolve().parent
FIXTURE = HERE.parent.parent / "tests" / "unit" / "cron_cases" / "styles.jsonl.gz"
STARTS = [
    "2026-01-30T23:59:59Z",  # into a short month
    "2027-02-26T23:59:59Z",  # the end of a common February
    "2028-02-27T12:00:00.300Z",  # into a leap day, with a fraction
    "2026-10-12T12:00:00Z",  # on the hour
    "2026-12-31T23:59:58Z",  # the year rolls over
]
COUNT = 6

type Case = tuple[str, str, str, str, int]  # style, pattern, zone, start, count

DOW = [
    "*",
    "?",
    "0",
    "1",
    "6",
    "7",
    "8",
    "0-6",
    "1-7",
    "5-7",
    "6-7",
    "7-1",
    "6/1",
    "5/1",
    "0/2",
    "1/3",
    "*/2",
    "*/3",
    "MON",
    "SUN",
    "SAT",
    "MON-FRI",
    "SAT-SUN",
    "FRI-MON",
    "1,3,5",
    "0,7",
    "7,1",
    "1#1",
    "1#0",
    "1#5",
    "1#6",
    "1#7",
    "7#2",
    "0#2",
    "5L",
    "L",
    "1L",
    "MONL",
    "SUN#1",
    "6#5",
    "7/1",
    "0/1",
    "1-7/2",
    "8/1",
]
DOM = [
    "*",
    "?",
    "1",
    "31",
    "30",
    "29",
    "0",
    "32",
    "L",
    "L-3",
    "LW",
    "15W",
    "1W",
    "W",
    "1/10",
    "*/5",
    "5-10",
    "10-5",
    "31/1",
    "1,15,L",
]
MONTH = ["*", "2", "FEB", "12", "1/3", "*/4", "13", "0", "JAN-MAR", "NOV-FEB", "12/1"]
HOUR = ["*/6", "23", "24", "22-2", "5/7", "0/25"]
MINUTE = ["*/15", "59/15", "60", "45-15", "59"]
SECOND = ["*/20", "59", "60", "30/15"]
BOTH = [("15", "MON"), ("1", "1#1"), ("L", "FRI"), ("13", "5"), ("31", "7")]
STYLES = ["SPRING53", "SPRING", "UNIX", "CRON4J"]


def patterns(style: str) -> list[str]:
    six = style in ("SPRING53", "SPRING")
    base = {"sec": "0", "min": "0", "hour": "0", "dom": "*", "month": "*", "dow": "*"}

    def build(**over: str) -> str:
        f = {**base, **over}
        order = (
            ["sec", "min", "hour", "dom", "month", "dow"]
            if six
            else ["min", "hour", "dom", "month", "dow"]
        )
        return " ".join(f[k] for k in order)

    out: list[str] = []
    for v in DOW:
        out.append(build(dow=v, dom="?" if six and v not in ("*", "?") else "*"))
    for v in DOM:
        out.append(build(dom=v, dow="?" if six and v not in ("*", "?") else "*"))
    out += [build(month=v) for v in MONTH]
    out += [build(hour=v) for v in HOUR]
    out += [build(min=v) for v in MINUTE]
    if six:
        out += [build(sec=v) for v in SECOND]
    out += [build(dom=d, dow=w) for d, w in BOTH]
    seen: dict[str, None] = {}
    for p in out:
        seen.setdefault(p, None)
    return list(seen)


NICKNAMES = ["@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly",
             "@reboot", "@every", " @daily", "@daily ", "@daily || @hourly"]
SIX_EXTRA = [
    "0 0 0 ? * ?", "0 0 12 L 2 ?", "0 0 12 L-1 2 ?", "0 0 12 LW 2 ?", "0 0 12 28W 2 ?",
    "0 0 12 ? 2 5L", "0 0 12 ? 2 1L", "0 0 12 ? 2 0L", "0 0 12 ? 2 SUNL", "0 0 12 29 2 MON",
    "0 0 12 L * 0", "0 0 12 ? * 5-7", "0 0 12 1,L * ?", "0 0 9 * * MON || 0 0 17 * * FRI",
    "0 0 9|17 * * MON|FRI",
]
FIVE_EXTRA = [
    "0 12 L 2 *", "0 12 L-2 2 *", "0 0 * * SUN", "0 0 * * SAT", "0 0 * * 0-6", "0 0 * * 6-0",
    "0 0 29 2 1", "0 0 1-7 * 1", "0 9 * * 1 || 0 17 * * 5", "0 9|17 * * 1|5",
]
DST = {
    "Europe/Amsterdam": ["2026-03-28T12:00:00Z", "2026-10-24T12:00:00Z"],
    "America/New_York": ["2026-03-07T12:00:00Z", "2026-10-31T12:00:00Z"],
}
DST_SIX = ["0 30 2 * * *", "0 0 * * * *", "0 */30 * * * *", "0 30 1 * * *", "0 0 3 * * *"]
DST_FIVE = ["30 2 * * *", "0 * * * *", "*/30 * * * *", "30 1 * * *", "0 3 * * *"]


def cases() -> list[Case]:
    out: list[Case] = []
    for style in STYLES:
        six = style in ("SPRING53", "SPRING")
        out += [(style, p, "UTC", start, COUNT) for p in patterns(style) for start in STARTS]
        extra = [*NICKNAMES, *(SIX_EXTRA if six else FIVE_EXTRA)]
        out += [(style, p, "UTC", "2026-01-01T00:00:00Z", 30) for p in extra]
        for zone, starts in DST.items():
            out += [
                (style, p, zone, start, 8)
                for p in (DST_SIX if six else DST_FIVE)
                for start in starts
            ]
    return out


def java(all_cases: list[Case]) -> list[str]:
    lines = "".join(f"{s}\t{p}\t{z}\t{t}\t{n}\n" for s, p, z, t, n in all_cases)
    done = subprocess.run(
        [str(HERE / "run.sh")], input=lines, capture_output=True, text=True, check=True
    )
    return done.stdout.splitlines()


def instant(moment: datetime) -> str:
    """Java's Instant.toString for the whole seconds these cases produce."""
    text = moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    if moment.microsecond:
        text += f".{moment.microsecond:06d}".rstrip("0")
    return text + "Z"


def python(style: str, pattern: str, zone: str, start: str, count: int) -> str:
    from db_scheduler.task import ExecutionComplete
    from db_scheduler.task.schedule import CronSchedule, CronStyle

    try:
        schedule = CronSchedule(pattern, ZoneInfo(zone), CronStyle[style])
    except Exception as exc:  # any refusal counts as ERR, as on the Java side
        return f"ERR\t{type(exc).__name__}"
    t = datetime.fromisoformat(start)
    times: list[str] = []
    try:
        for _ in range(count):
            following = schedule.next_execution_time(ExecutionComplete.simulated_success(t))
            times.append(instant(following))
            if following == t or following.year > 9999:
                break
            t = following
    except Exception as exc:
        return "RUNERR\t" + type(exc).__name__ + "".join("\t" + x for x in times)
    return "OK" + "".join("\t" + x for x in times)


def same(a: str, b: str) -> bool:
    if a.startswith("ERR") and b.startswith("ERR"):
        return True
    return a == b


def main() -> int:
    all_cases = cases()
    answers = java(all_cases)
    assert len(answers) == len(all_cases), (len(answers), len(all_cases))
    matched = 0
    misses: list[str] = []
    for case, j in zip(all_cases, answers, strict=True):
        p = python(*case)
        if same(j, p):
            matched += 1
        else:
            style, pattern, zone, start, _ = case
            misses.append(
                f"{style:9} {pattern!r:24} {zone} {start}\n   java:   {j}\n   python: {p}"
            )
    print(f"{matched} of {len(all_cases)} cases match Java")
    for m in misses:
        print(m)
    if "--record" in sys.argv:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                {"style": s, "pattern": p, "zone": z, "start": t, "count": n, "java": j},
                sort_keys=True,
            )
            for (s, p, z, t, n), j in zip(all_cases, answers, strict=True)
        ]
        # mtime=0: the same answers give the same bytes, so git sees no change.
        FIXTURE.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0))
        print(f"recorded {len(all_cases)} Java answers to {FIXTURE}")
    return 0 if not misses else 1


if __name__ == "__main__":
    sys.exit(main())
