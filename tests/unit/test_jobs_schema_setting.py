"""``schema`` for the jobs: which schema db-scheduler's ``scheduled_tasks`` table is in.

The rule and its message, the default (left out: the table unqualified, as before), every way
the name is given - :class:`JobsConfig`, its builder, the registry's builder, a config file in
each format and a placeholder - and the table the built scheduler uses on PostgreSQL, MySQL,
MariaDB and SQLite, where it has no effect. Against real databases, with two services sharing
one: ``tests/integration/test_jobs_schema.py``.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from db_scheduler.clock import SettableClock
from db_scheduler.task.schedule import FixedDelay

from ekbatan.config import DataSourceConfig
from ekbatan.config_files import load_ekbatan_config
from ekbatan.distributedjobs import DistributedJob, JobsConfig, job_registry
from ekbatan.errors import ValidationError
from ekbatan.persistence import DataSource

PG = "postgresql+psycopg://nowhere-9e3f:5432/db"
MYSQL = "mysql+pymysql://nowhere-9e3f:3306/db"
MARIADB = "mariadb+pymysql://nowhere-9e3f:3306/db"
SQLITE = "sqlite:///:memory:"
WITH_SCHEMAS = [PG, MYSQL, MARIADB]
REFUSED = ["Orders", "orders-jobs", "orders.jobs", "1x", "", "x" * 64]


def message_for(value: object) -> str:
    return (
        "schema must be 1 to 63 lowercase letters, digits or underscores, not starting with a "
        f"digit; got {value!r}"
    )


class Report(DistributedJob):
    def name(self) -> str:
        return "report"

    def schedule(self) -> FixedDelay:
        return FixedDelay(timedelta(hours=1))

    def execute(self, ctx: object) -> None: ...


def the_table(url: str, configure, *, manual: bool = False) -> tuple[str | None, str]:
    """The schema and name of the table the built scheduler reads and writes."""
    builder = configure(
        job_registry().data_source(DataSource.from_config(DataSourceConfig(url=url)))
    ).with_job(Report())
    registry = builder.build_manual(SettableClock()) if manual else builder.build()
    table = registry.scheduler.scheduler_task_repository.table
    return table.schema, table.name


# -- the rule ----------------------------------------------------------------------------------


def test_the_exact_message_for_orders() -> None:
    with pytest.raises(ValidationError) as caught:
        job_registry().schema("Orders")
    assert str(caught.value) == (
        "schema must be 1 to 63 lowercase letters, digits or underscores, not starting with a "
        "digit; got 'Orders'"
    )


@pytest.mark.parametrize("value", REFUSED)
def test_an_invalid_name_is_refused_the_same_way_everywhere(value: str) -> None:
    for give in (
        lambda: JobsConfig(schema=value),
        lambda: JobsConfig.builder().schema(value).build(),
        lambda: job_registry().schema(value),
    ):
        with pytest.raises(ValidationError) as caught:
            give()
        assert str(caught.value) == message_for(value)


def test_a_name_that_is_not_text_is_refused() -> None:
    with pytest.raises(ValidationError) as caught:
        JobsConfig(schema=5)  # type: ignore[arg-type]
    assert str(caught.value) == message_for(5)


@pytest.mark.parametrize("name", ["orders_jobs", "_x", "a1", "x" * 63])
def test_a_valid_name_is_kept(name: str) -> None:
    assert JobsConfig(schema=name).schema == name
    assert JobsConfig.builder().schema(name).build().schema == name


# -- left out: as before -----------------------------------------------------------------------


def test_left_out_it_is_none() -> None:
    assert JobsConfig().schema is None
    assert JobsConfig.defaults().schema is None
    assert JobsConfig.builder().build().schema is None


@pytest.mark.parametrize("url", [*WITH_SCHEMAS, SQLITE])
@pytest.mark.parametrize("manual", [False, True], ids=["build", "build_manual"])
def test_left_out_the_table_is_unqualified(url: str, manual: bool) -> None:
    assert the_table(url, lambda b: b, manual=manual) == (None, "scheduled_tasks")
    none = JobsConfig(schema=None)
    assert the_table(url, lambda b: b.with_config(none), manual=manual) == (
        None,
        "scheduled_tasks",
    )
    assert the_table(url, lambda b: b.schema(None), manual=manual) == (None, "scheduled_tasks")


# -- set: the table in that schema -------------------------------------------------------------


@pytest.mark.parametrize("url", WITH_SCHEMAS)
@pytest.mark.parametrize("manual", [False, True], ids=["build", "build_manual"])
def test_set_in_code_or_by_config_the_table_is_in_that_schema(url: str, manual: bool) -> None:
    expected = ("orders_jobs", "scheduled_tasks")
    assert the_table(url, lambda b: b.schema("orders_jobs"), manual=manual) == expected
    config = JobsConfig.builder().schema("orders_jobs").build()
    assert the_table(url, lambda b: b.with_config(config), manual=manual) == expected


@pytest.mark.parametrize("manual", [False, True], ids=["build", "build_manual"])
def test_sqlite_has_no_effect(manual: bool) -> None:
    """A SQLite file has no schemas of its own to put the table in, so the setting changes
    nothing there - documented, not refused, so one config serves a test on SQLite."""
    assert the_table(SQLITE, lambda b: b.schema("orders_jobs"), manual=manual) == (
        None,
        "scheduled_tasks",
    )


def test_whichever_is_given_last_wins_as_for_the_other_jobs_settings() -> None:
    config = JobsConfig(schema="from_config", polling_interval=timedelta(seconds=7))
    after = the_table(PG, lambda b: b.with_config(config).schema("from_code"))
    before = the_table(PG, lambda b: b.schema("from_code").with_config(config))
    assert (after, before) == (("from_code", "scheduled_tasks"), ("from_config", "scheduled_tasks"))


def test_a_customizer_s_own_table_name_still_wins() -> None:
    """``customize_scheduler`` runs last, as it does for every other scheduler setting."""
    assert the_table(
        PG, lambda b: b.schema("orders_jobs").customize_scheduler(lambda s: s.table_name("t"))
    ) == (None, "t")


# -- a config file -----------------------------------------------------------------------------

SHARDING = {
    "defaultShard": {"group": 0, "member": 0},
    "groups": [
        {
            "group": 0,
            "name": "global",
            "members": [{"member": 0, "configs": {"primaryConfig": {"url": "sqlite:///w.db"}}}],
        }
    ],
}

SHARDING_TOML = """
[ekbatan.sharding]
defaultShard = { group = 0, member = 0 }
[[ekbatan.sharding.groups]]
group = 0
name = "global"
[[ekbatan.sharding.groups.members]]
member = 0
[ekbatan.sharding.groups.members.configs.primaryConfig]
url = "sqlite:///w.db"
"""


def load(tmp_path: Path, name: str, text: str, environ: dict[str, str] | None = None):
    file = tmp_path / name
    file.write_text(text)
    return load_ekbatan_config(file, environ=environ or {})


def yaml_of(jobs: dict[str, object]) -> str:
    return json.dumps({"ekbatan": {"sharding": SHARDING, "jobs": jobs}})


def test_a_yaml_file_names_it_under_ekbatan_jobs(tmp_path: Path) -> None:
    text = f"""
ekbatan:
  jobs:
    schema: orders_jobs
  sharding: {json.dumps(SHARDING)}
"""
    assert load(tmp_path, "e.yaml", text).jobs.schema == "orders_jobs"


def test_a_toml_file_names_it_under_ekbatan_jobs(tmp_path: Path) -> None:
    text = '[ekbatan.jobs]\nschema = "orders_jobs"\npollingInterval = "PT5S"\n' + SHARDING_TOML
    config = load(tmp_path, "e.toml", text)
    assert config.jobs == JobsConfig(schema="orders_jobs", polling_interval=timedelta(seconds=5))


def test_a_json_file_and_a_placeholder(tmp_path: Path) -> None:
    text = yaml_of({"schema": "${JOBS_SCHEMA:-orders_jobs}"})
    assert load(tmp_path, "e.json", text).jobs.schema == "orders_jobs"
    assert load(tmp_path, "e.json", text, {"JOBS_SCHEMA": "pay_jobs"}).jobs.schema == "pay_jobs"


def test_left_out_of_the_file_it_is_none(tmp_path: Path) -> None:
    assert load(tmp_path, "e.yaml", yaml_of({"pollingInterval": "PT5S"})).jobs.schema is None


def test_a_bad_name_in_a_file_is_refused_with_its_key(tmp_path: Path) -> None:
    with pytest.raises(ValidationError) as caught:
        load(tmp_path, "e.yaml", yaml_of({"schema": "Orders"}))
    assert str(caught.value) == f"e.yaml: ekbatan.jobs.schema: {message_for('Orders')}"


def test_a_name_in_a_file_that_is_not_text_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValidationError) as caught:
        load(tmp_path, "e.yaml", yaml_of({"schema": 5}))
    assert str(caught.value).startswith("e.yaml: ekbatan.jobs.schema: "), str(caught.value)


def test_the_file_s_setting_reaches_the_table(tmp_path: Path) -> None:
    jobs = load(tmp_path, "e.yaml", yaml_of({"schema": "orders_jobs"})).jobs
    assert the_table(PG, lambda b: b.with_config(jobs)) == ("orders_jobs", "scheduled_tasks")


# -- the start-up checks name the table ------------------------------------------------------


class _RegisteredNothing:
    """A scheduler whose start wrote no row, as when the table is missing."""

    def start(self) -> None: ...

    def get_scheduled_executions_for_task(self, name, data_class=None, filter=None):
        return []


class _CannotCheck(_RegisteredNothing):
    def get_scheduled_executions_for_task(self, name, data_class=None, filter=None):
        raise RuntimeError("no such table")


@pytest.mark.parametrize(
    ("configure", "table"),
    [
        (lambda b: b, "scheduled_tasks"),
        (lambda b: b.schema("orders_jobs"), "orders_jobs.scheduled_tasks"),
    ],
    ids=["left-out", "set"],
)
def test_a_failed_start_names_the_table(configure, table: str) -> None:
    from ekbatan.distributedjobs import JobRegistry

    built = configure(
        job_registry().data_source(DataSource.from_config(DataSourceConfig(url=PG)))
    ).with_job(Report())
    registry = built.register_shutdown_hook(False).build()
    assert registry._table == table  # type: ignore[attr-defined]

    nothing = JobRegistry(
        _RegisteredNothing(),  # type: ignore[arg-type]
        ["report"],
        ["report"],
        register_shutdown_hook=False,
        table=table,
    )
    with pytest.raises(ValidationError) as caught:
        nothing.start()
    assert str(caught.value) == (
        "JobRegistry.start() completed but 1 of 1 job(s) were not registered: ['report']. "
        f"db-scheduler logs the cause at ERROR during startup - usually a missing {table} "
        "table, or a database the jobs pool cannot write to. Those jobs would never run."
    )

    unchecked = JobRegistry(
        _CannotCheck(),  # type: ignore[arg-type]
        ["report"],
        ["report"],
        register_shutdown_hook=False,
        table=table,
    )
    with pytest.raises(ValidationError) as caught:
        unchecked.start()
    assert str(caught.value) == (
        f"JobRegistry.start() could not verify that its jobs were registered in {table}. "
        "The scheduler is running but may have no work: ['report']"
    )


def test_on_sqlite_the_message_names_the_file_s_own_table() -> None:
    registry = (
        job_registry()
        .data_source(DataSource.from_config(DataSourceConfig(url=SQLITE)))
        .with_job(Report())
        .schema("orders_jobs")
        .build_manual(SettableClock())
    )
    assert registry._table == "scheduled_tasks"  # type: ignore[attr-defined]
