"""Keep the example matrix in step: every example, built with uv, pip and Poetry.

    uv run python scripts/sync-examples.py           # write
    uv run python scripts/sync-examples.py --check   # fail if anything differs (make lint)

Java carries each of its examples once per build tool - `*-gradle-*` and `*-maven-*` - each a
project of its own, with only the build files telling them apart. This is that, for the three
ways a Python project is built: `<app>-uv-<db>`, `<app>-pip-<db>`, `<app>-poetry-<db>`.

**The uv project is the source.** Edit its `src/` and its README; this writes the pip and Poetry
projects from it - the same `src/`, byte for byte - and every project's `pyproject.toml`,
`Makefile` and `.gitignore` from the templates below. The README's build section, between the
`<!-- build -->` markers, is written here too; the rest is copied from the uv project's.

Generated files are not copied: `schema.py` is made by each project's `make` (except SQLite's,
which is written by hand), and nothing under `__pycache__`.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "ekbatan-py-examples"
BUILDS = ("uv", "pip", "poetry")
BUILD_NAMES = {"uv": "uv", "pip": "pip and setuptools", "poetry": "Poetry"}


@dataclass(frozen=True)
class Forced:
    """One `[[tool.ekbatan.schemagen.forced-types]]` block. `{package}` is the example's."""

    why: str  # the comment above it, one line
    keys: tuple[tuple[str, str], ...]  # (key, value) in order, written as TOML strings

    def toml(self, package: str) -> str:
        lines = [f"# {self.why}", "[[tool.ekbatan.schemagen.forced-types]]"]
        for key, value in self.keys:
            text = value.replace("{package}", package).replace("\\", "\\\\")
            lines.append(f'{key} = "{text}"')
        return "\n".join(lines) + "\n\n"


#: The wallet's one: every CHAR(3) column is a currency code, picked by its type, and read as the
#: app's own `Currency` - the wallet's `java.util.Currency`, which Python does not have.
WALLET_FORCED = (
    Forced(
        "Every CHAR(3) column is a currency code, so the rule picks columns by their type.",
        (
            ("converter", "{package}.converters.CurrencyConverter"),
            ("include-types", r"CHAR\(3\)"),
        ),
    ),
)


#: On MySQL and MariaDB a uuid is stored as a CHAR(36), like any other text. This rule says
#: which ones hold uuids - the ids - so they read as `uuid.UUID`.
UUID_IDS = Forced(
    "A uuid is stored as CHAR(36) here, like any text, so say which columns hold one: the ids.",
    (
        ("name", "uuid_column"),
        ("include-types", r"CHAR\(36\)"),
        ("include-expression", r".*\.id|.*_id"),
    ),
)


#: The saga's two: the same currency rule, and the step marker's name read as the
#: `TransferStepName` enum, picked by name.
SAGA_FORCED = (
    WALLET_FORCED[0],
    Forced(
        "One column, picked by its name: the saga's step, as the TransferStepName enum.",
        (
            ("converter", "{package}.converters.TransferStepNameConverter"),
            ("include-expression", r"transfer_steps\.step"),
        ),
    ),
)


@dataclass(frozen=True)
class Example:
    app: str  # fastapi-wallet-rest
    db: str  # pg, mysql, mariadb, sqlite
    package: str
    description: str
    extras: tuple[str, ...]
    web: bool = True  # FastAPI and uvicorn
    variant: str = ""  # sharded
    image: str | None = "postgres:17-alpine"  # None: schema.py is hand-written, no container
    containers: str | None = "postgres"  # the testcontainers extra, if the test starts one
    forced: tuple[Forced, ...] = WALLET_FORCED  # schemagen's forced types, when it has an image
    #: Two shards, global and Mexico, each on a server of its own - Java's layout for every
    #: example but the saga.
    two_shards: bool = True
    #: Where the migrations put the two event tables, when not `eventlog`. On MySQL and MariaDB
    #: that is a database of its own on the server, shared by every database there, so those
    #: examples name it after the service - as their `ekbatan.yaml` does - and schemagen reads
    #: the tables from it.
    eventlog_schema: str | None = None

    def directory(self, build: str) -> Path:
        parts = [self.app, build, *([self.variant] if self.variant else []), self.db]
        return EXAMPLES / "-".join(parts)

    @property
    def project(self) -> str:
        return "-".join([self.app, *([self.variant] if self.variant else []), self.db])


MATRIX = (
    Example(
        "fastapi-wallet-rest",
        "pg",
        "fastapi_wallet_rest_pg",
        "A wallet service over HTTP on PostgreSQL",
        ("postgres", "migrations"),
    ),
    Example(
        "fastapi-wallet-rest",
        "mysql",
        "fastapi_wallet_rest_mysql",
        "A wallet service over HTTP on MySQL",
        ("mysql", "migrations"),
        image="mysql:8.4",
        containers="mysql",
        forced=(UUID_IDS, *WALLET_FORCED),
        eventlog_schema="wallet_eventlog",
    ),
    Example(
        "fastapi-wallet-rest",
        "mariadb",
        "fastapi_wallet_rest_mariadb",
        "A wallet service over HTTP on MariaDB",
        ("mariadb", "migrations"),
        image="mariadb:11.4",
        containers="mysql",
        forced=(UUID_IDS, *WALLET_FORCED),
        eventlog_schema="wallet_eventlog",
    ),
    Example(
        "fastapi-wallet-rest",
        "pg",
        "fastapi_wallet_rest_sharded_pg",
        "A wallet service over HTTP on two PostgreSQL databases",
        ("postgres", "migrations"),
        variant="sharded",
    ),
    Example(
        "fastapi-wallet-rest",
        "pg",
        "fastapi_wallet_rest_async_sharded_pg",
        "A wallet service over HTTP on two PostgreSQL databases, on native asyncio",
        ("postgres", "postgres-async", "migrations"),
        variant="async-sharded",
    ),
    Example(
        "fastapi-wallet-rest",
        "pg",
        "fastapi_wallet_rest_async_pg",
        "A wallet service over HTTP on PostgreSQL, on native asyncio",
        ("postgres", "postgres-async", "migrations"),
        variant="async",
    ),
    Example(
        "fastapi-wallet-rest",
        "mariadb",
        "fastapi_wallet_rest_async_mariadb",
        "A wallet service over HTTP on MariaDB, on native asyncio",
        ("mariadb", "mariadb-async", "migrations"),
        variant="async",
        image="mariadb:11.4",
        containers="mysql",
        forced=(UUID_IDS, *WALLET_FORCED),
        eventlog_schema="wallet_eventlog",
    ),
    Example(
        "fastapi-wallet-rest",
        "mysql",
        "fastapi_wallet_rest_async_mysql",
        "A wallet service over HTTP on MySQL, on native asyncio",
        ("mysql", "mysql-async", "migrations"),
        variant="async",
        image="mysql:8.4",
        containers="mysql",
        forced=(UUID_IDS, *WALLET_FORCED),
        eventlog_schema="wallet_eventlog",
    ),
    Example(
        "fastapi-wallet-saga",
        "pg",
        "fastapi_wallet_saga_pg",
        "A transfer between two wallets, as a saga",
        ("postgres", "migrations"),
        forced=SAGA_FORCED,
        two_shards=False,
    ),
    Example(
        "fastapi-wallet-saga",
        "pg",
        "fastapi_wallet_saga_async_pg",
        "A transfer between two wallets, as a saga, on native asyncio",
        ("postgres", "postgres-async", "migrations"),
        variant="async",
        forced=SAGA_FORCED,
        two_shards=False,
    ),
    Example(
        "job-worker",
        "pg",
        "job_worker_pg",
        "A worker running distributed jobs, no HTTP",
        ("postgres", "migrations"),
        web=False,
    ),
    Example(
        "job-worker",
        "pg",
        "job_worker_async_pg",
        "A worker running distributed jobs whose work is async, no HTTP",
        ("postgres", "postgres-async", "migrations"),
        web=False,
        variant="async",
    ),
    Example(
        "wallet-service",
        "sqlite",
        "wallet_service_sqlite",
        "A wallet, end to end, on SQLite",
        (),
        web=False,
        image=None,
        containers=None,
    ),
    Example(
        "wallet-service",
        "sqlite",
        "wallet_service_async_sqlite",
        "A wallet, end to end, on SQLite, on native asyncio",
        ("sqlite-async",),
        web=False,
        variant="async",
        image=None,
        containers=None,
    ),
)

SOURCE_NOTE = (
    "# ekbatan is not on PyPI yet. Until it is, it - and its scheduler - come from this\n"
    "# repository; delete this once it is published.\n"
)


def dependencies(e: Example) -> list[str]:
    ekbatan = f"ekbatan[{','.join(e.extras)}]" if e.extras else "ekbatan"
    return [ekbatan, *(["fastapi>=0.115", "uvicorn[standard]>=0.32"] if e.web else [])]


def dev_dependencies(e: Example) -> list[str]:
    deps = (["ekbatan[codegen]"] if e.image else []) + ["pytest>=8.0"]
    if e.containers:
        deps.append(f"testcontainers[{e.containers}]>=4.15")
    if e.web:
        deps.append("httpx2>=2.0")
    return deps


def toml_list(items: list[str], indent: str = "") -> str:
    return "[" + ", ".join(f'"{i}"' for i in items) + "]"


def schemagen(e: Example) -> str:
    """`[tool.ekbatan.schemagen]`: where Java's build script keeps jOOQ's settings."""
    if not e.image:
        return ""
    return (
        "# schemagen's settings, as Java's build script carries jOOQ's: `make schema` runs\n"
        "# `python -m ekbatan.schemagen`, which reads them. A flag on the command wins.\n"
        "[tool.ekbatan.schemagen]\n"
        f'migrations = "src/{e.package}/migrations"\n'
        f'out = "src/{e.package}/schema.py"\n'
        f'image = "{e.image}"\n'
        + (f'eventlog-schema = "{e.eventlog_schema}"\n' if e.eventlog_schema else "")
        + "\n"
        + "".join(f.toml(e.package) for f in e.forced)
    )


def pyproject(e: Example, build: str) -> str:
    head = (
        f'[project]\nname = "{e.project}"\nversion = "0.1.0"\n'
        f'description = "{e.description}, built with {BUILD_NAMES[build]}."\n'
        f'requires-python = ">=3.13"\n'
    )
    pytest = schemagen(e) + '[tool.pytest.ini_options]\naddopts = "-q"\n'
    if build == "uv":
        return (
            f"{head}dependencies = {toml_list(dependencies(e))}\n\n"
            f"[dependency-groups]\ndev = {toml_list(dev_dependencies(e))}\n\n"
            '[build-system]\nrequires = ["uv_build>=0.13,<0.14"]\nbuild-backend = "uv_build"\n\n'
            f"{pytest}\n{SOURCE_NOTE}[tool.uv.sources]\n"
            'ekbatan = { path = "../..", editable = true }\n'
            'ekbatan-py-db-scheduler = { path = "../../db-scheduler", editable = true }\n'
        )
    if build == "pip":
        data = '["ekbatan.yaml", "migrations/*.sql"]' if e.image else '["ekbatan.yaml"]'
        if e.db in ("mysql", "mariadb"):
            data = '["ekbatan.yaml", "init.sql", "migrations/*.sql"]'
        return (
            f"{head}dependencies = {toml_list(dependencies(e))}\n\n"
            f"[dependency-groups]\ndev = {toml_list(dev_dependencies(e))}\n\n"
            '[build-system]\nrequires = ["setuptools>=69"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            "# setuptools packs only .py files unless told. The service reads these at startup.\n"
            f"[tool.setuptools.package-data]\n{e.package} = {data}\n\n{pytest}"
        )
    deps = dependencies(e)
    runtime = [
        deps[0],
        "# ekbatan's own dependency, listed only so that the path below applies to it: Poetry",
        "# applies [tool.poetry.dependencies] only to what is listed here. Delete with that.",
        "ekbatan-py-db-scheduler",
        *deps[1:],
    ]
    listed = "\n".join(f"    {d}" if d.startswith("#") else f'    "{d}",' for d in runtime)
    include = (
        "# Poetry leaves a gitignored file out of the package, and schema.py is one. Name it.\n"
        f'[[tool.poetry.include]]\npath = "src/{e.package}/schema.py"\n'
        'format = ["sdist", "wheel"]\n\n'
        if e.image
        else ""
    )
    group = []
    if e.image:
        group.append("# The schema generator: a build step, never a runtime dependency.")
        group.append('ekbatan = { path = "../..", develop = true, extras = ["codegen"] }')
    group.append('pytest = ">=8.0"')
    if e.containers:
        group.append(f'testcontainers = {{ version = ">=4.15", extras = ["{e.containers}"] }}')
    if e.web:
        group.append('httpx2 = ">=2.0"')
    return (
        f"{head}dependencies = [\n{listed}\n]\n\n"
        '[build-system]\nrequires = ["poetry-core>=2.0,<3.0"]\n'
        'build-backend = "poetry.core.masonry.api"\n\n'
        f'[tool.poetry]\npackages = [{{ include = "{e.package}", from = "src" }}]\n\n'
        f"{include}{SOURCE_NOTE}[tool.poetry.dependencies]\n"
        'ekbatan = { path = "../..", develop = true }\n'
        'ekbatan-py-db-scheduler = { path = "../../db-scheduler", develop = true }\n\n'
        "[tool.poetry.group.dev.dependencies]\n" + "\n".join(group) + f"\n\n{pytest}"
    )


def makefile(e: Example, build: str) -> str:
    name = e.directory(build).name
    py = {"uv": "uv run python -m", "pip": "$(VENV)/python -m", "poetry": "poetry run python -m"}[
        build
    ]
    lines = [
        f"# {name} - the project builds with {BUILD_NAMES[build]}. Written by",
        "# scripts/sync-examples.py, from its uv twin; edit the template there.",
        "#",
        "#     make            generate what is out of date, then test the built wheel, installed",
        "#     make run        "
        + (
            "start the database (compose.yaml), run it, stop the database"
            if has_db(e)
            else "run it"
        ),
    ]
    if e.image:
        lines += [
            "#     make schema     regenerate schema.py from the migrations",
            "#     make builders   regenerate builders.py after a model change",
        ]
    lines += ["#     make clean      throw away what is generated and the environment"]
    if build == "pip":
        lines += [
            "#",
            "# PYTHON must be 3.13 or later: `make PYTHON=python3.13` if `python3` is older.",
        ]
    lines += ["", f"PACKAGE := {e.package}", "SRC     := src/$(PACKAGE)"]
    if build == "pip":
        lines += ["PYTHON  ?= python3", "VENV    := .venv/bin"]
    lines += ["", ".PHONY: all env test run schema builders clean", ".DEFAULT_GOAL := all", ""]
    lines += ["all: test", ""]
    # The environment.
    if build == "uv":
        env = "env:\n\tuv sync --quiet\n"
    elif build == "pip":
        extras = ",".join([*e.extras, *(["codegen"] if e.image else [])])
        spec = f'"../..[{extras}]"' if extras else '"../.."'
        env = (
            "# ekbatan is not on PyPI yet: until it is, it - and its scheduler - come from this\n"
            "# repository. Once it is, `pip install --group dev -e .` alone does this.\n"
            "$(VENV)/python:\n\t$(PYTHON) -m venv .venv\n"
            f"\t$(VENV)/pip install -q -e ../../db-scheduler -e {spec}\n"
            "\t$(VENV)/pip install -q --group dev -e .\n\n"
            "env: $(VENV)/python\n"
        )
    else:
        env = "env:\n\tpoetry install --quiet\n"
    lines += [env]
    needs = "$(SRC)/schema.py" if e.image else "env"
    if e.image:
        # `make test` installs the built wheel over the editable install, so without
        # PYTHONPATH the generators would import that copy - stale the moment a module is
        # added or changed (a new converters.py, a field on the model). uv keeps the editable
        # install, so needs none.
        gen = py if build == "uv" else f"PYTHONPATH=src {py}"
        lines += [
            "# A container starts when a migration or the settings changed, and not otherwise.",
            "# The settings - where, which image, forced types - are [tool.ekbatan.schemagen].",
            *(
                []
                if build == "uv"
                else ["# PYTHONPATH=src: read the source, not the wheel `make test` installed."]
            ),
            "$(SRC)/schema.py: $(wildcard $(SRC)/migrations/*.sql) pyproject.toml | env",
            f"\t{gen} ekbatan.schemagen",
            "",
            "schema: $(SRC)/schema.py",
            "",
            "builders: env",
            f"\t{gen} ekbatan.codegen $(PACKAGE).model --out $(SRC)/builders.py",
            "",
        ]
    lines += [
        "# The tests run against the project as its wheel, installed - not the source tree - so a",
        "# file the build leaves out fails here rather than on a server.",
        f"test: {needs}",
    ]
    if build == "uv":
        lines += [
            # ekbatan and the scheduler too: uv reuses a built wheel until the version changes,
            # so without these the tests run whatever ekbatan was the first time.
            f"\tuv sync --no-editable --reinstall-package {e.project} \\",
            "\t\t--reinstall-package ekbatan --reinstall-package ekbatan-py-db-scheduler --quiet",
            "\tuv run --no-sync pytest --pyargs $(PACKAGE)",
        ]
    elif build == "pip":
        lines += [
            "\trm -rf dist build && $(VENV)/pip wheel -q --no-deps . -w dist",
            "\t$(VENV)/pip install -q --no-deps --force-reinstall dist/*.whl",
            "\t$(VENV)/python -m pytest --pyargs $(PACKAGE)",
        ]
    else:
        lines += [
            "\trm -rf dist && poetry build --quiet --format wheel",
            "\tpoetry run pip install -q --no-deps --force-reinstall dist/*.whl",
            "\tpoetry run pytest --pyargs $(PACKAGE)",
        ]
    lines += ["", f"run: {needs}"]
    install, start = {
        "uv": ("uv sync --quiet", "uv run python -m $(PACKAGE)"),
        "pip": ("$(VENV)/pip install -q -e .", "$(VENV)/python -m $(PACKAGE)"),
        "poetry": ("poetry install --quiet", "poetry run python -m $(PACKAGE)"),
    }[build]
    lines += [f"\t{install}"]
    if has_db(e):
        # As Java's Spring Boot examples do on `bootRun`: the database in compose.yaml comes up
        # first, healthy, and is stopped when the app stops - Ctrl-C included.
        lines += [
            "\tdocker compose up -d --wait",
            f"\ttrap 'docker compose stop' EXIT; trap 'exit 130' INT TERM; {start}",
        ]
    else:
        lines += [f"\t{start}"]
    generated = "$(SRC)/schema.py " if e.image else ""
    extra = {"uv": "", "pip": " build src/*.egg-info", "poetry": ""}[build]
    lines += ["", "clean:", f"\trm -rf {generated}dist .venv{extra}", ""]
    return "\n".join(lines)


def has_db(e: Example) -> bool:
    """Whether the example runs against a database server - every one but SQLite's."""
    return e.db != "sqlite"


#: What each kind of server needs on top of the image: its environment, its port, and a check
#: that it is ready - over TCP, because on its first start each image runs a server on its
#: socket only while it sets itself up.
SERVERS = {
    "pg": (
        "postgres",
        ["POSTGRES_USER: ekbatan", "POSTGRES_PASSWORD: ekbatan", "POSTGRES_DB: {db}", "TZ: UTC"],
        "5432",
        '["CMD-SHELL", "pg_isready -h 127.0.0.1 -U ekbatan -d {db}"]',
    ),
    "mysql": (
        "mysql",
        [
            "MYSQL_ROOT_PASSWORD: ekbatan",
            "MYSQL_USER: wallet",
            "MYSQL_PASSWORD: wallet",
            "MYSQL_DATABASE: {db}",
            "TZ: UTC",
        ],
        "3306",
        '["CMD", "mysqladmin", "ping", "-h", "127.0.0.1", "-u", "wallet", "-pwallet"]',
    ),
    "mariadb": (
        "mariadb",
        [
            "MARIADB_ROOT_PASSWORD: ekbatan",
            "MARIADB_USER: wallet",
            "MARIADB_PASSWORD: wallet",
            "MARIADB_DATABASE: {db}",
            "TZ: UTC",
        ],
        "3306",
        '["CMD", "healthcheck.sh", "--connect", "--innodb_initialized"]',
    ),
}


def compose(e: Example) -> str:
    """The databases `make run` starts - as each of Java's examples declares its own in a
    `compose.yaml`. The image is the one the example's tests start; the logins and the databases
    are its `ekbatan.yaml`'s defaults. Two shards are two servers, global on the usual port and
    Mexico on the next one, as in Java's examples."""
    service, environment, port, check = SERVERS[e.db]
    if e.two_shards:
        global_db, mexico_db = (
            ("wallet_global", "wallet_mexico") if e.db == "pg" else ("wallet",) * 2
        )
        servers = [
            (f"{service}-global", global_db, port),
            (f"{service}-mexico", mexico_db, str(int(port) + 1)),
        ]
    else:
        servers = [(service, "wallet", port)]
    lines = [
        "# The databases `make run` starts, and stops when the app stops. Written by",
        "# scripts/sync-examples.py: the image the tests use, the login and database",
        "# ekbatan.yaml defaults to.",
    ]
    if e.db in ("mysql", "mariadb"):
        lines += [
            "#",
            "# The service logs in as its own user, wallet, never as root. The image makes that",
            "# user with its own database; init.sql, which the server runs once when it is first",
            "# made, gives it wallet_eventlog too, the database the first migration creates.",
        ]
    lines += ["services:"]
    for name, db, host_port in servers:
        lines += [
            f"  {name}:",
            f"    image: {e.image}",
            "    environment:",
            *[f"      {line.format(db=db)}" for line in environment],
            "    ports:",
            f'      - "{host_port}:{port}"',
            *(
                [
                    "    volumes:",
                    f'      - "./src/{e.package}/init.sql:/docker-entrypoint-initdb.d/init.sql:ro"',
                ]
                if e.db in ("mysql", "mariadb")
                else []
            ),
            "    healthcheck:",
            f"      test: {check.format(db=db)}",
            "      interval: 1s",
            "      timeout: 5s",
            "      retries: 60",
        ]
    return "\n".join(lines) + "\n"


def gitignore(e: Example, build: str) -> str:
    lines = [".venv/", "dist/"]
    lines += {"uv": ["uv.lock"], "pip": ["build/", "*.egg-info/"], "poetry": ["poetry.lock"]}[build]
    if e.image:
        lines += [
            "# Generated by `make schema`, as Java generates into build/. Never committed.",
            f"src/{e.package}/schema.py",
        ]
    return "\n".join(lines) + "\n"


def build_section(e: Example, build: str) -> str:
    others = [b for b in BUILDS if b != build]
    links = " and ".join(f"[{BUILD_NAMES[b]}](../{e.directory(b).name})" for b in others)
    servers = "databases" if e.two_shards else "database"
    commands = (
        "make            # generate what is out of date, then test the built wheel, installed\n"
        f"make run        # start the {servers}, run it, stop the {servers}"
    )
    if not e.image:
        commands = "make run        # run it\nmake            # test the built wheel, installed"
    described = (
        "the two databases `compose.yaml` describes, one server per shard"
        if e.two_shards
        else "the database `compose.yaml` describes"
    )
    database = (
        f"\n\n`make run` needs only Docker: it starts {described} - the image the tests use, "
        "with the login and database `ekbatan.yaml` defaults to - waits until it is ready, runs "
        f"the app, and stops the {servers} when the app stops. `docker compose down` throws the "
        f"{servers} away."
        if has_db(e)
        else ""
    )
    python = (
        "\n\nThe venv is made with `python3`, which must be 3.13 or later - "
        "`make PYTHON=python3.13` if yours is older."
        if build == "pip"
        else ""
    )
    poetry = "\n\nNeeds `poetry` 2 on the path." if build == "poetry" else ""
    return (
        "<!-- build: written by scripts/sync-examples.py -->\n"
        f"```\n{commands}\n```{database}\n\n"
        f"Built with **{BUILD_NAMES[build]}**. The same project with {links} differs only in "
        f"`pyproject.toml`, `Makefile` and `.gitignore`.{python}{poetry}\n"
        "<!-- /build -->"
    )


BLOCK = re.compile(r"<!-- build: written by scripts/sync-examples.py -->.*?<!-- /build -->", re.S)


def readme(e: Example, build: str) -> str:
    source = (e.directory("uv") / "README.md").read_text()
    source = re.sub(r"\A# .*", f"# {e.directory(build).name}", source, count=1)
    return BLOCK.sub(lambda _: build_section(e, build), source, count=1)


def poetry_toml() -> str:
    return "[virtualenvs]\nin-project = true\n"


def wanted(e: Example) -> dict[Path, str | Path]:
    """Every file the matrix holds for this example: text to write, or a file to copy."""
    files: dict[Path, str | Path] = {}
    source = e.directory("uv") / "src"
    for build in BUILDS:
        target = e.directory(build)
        files[target / "pyproject.toml"] = pyproject(e, build)
        files[target / "Makefile"] = makefile(e, build)
        files[target / ".gitignore"] = gitignore(e, build)
        files[target / "README.md"] = readme(e, build)
        if has_db(e):
            files[target / "compose.yaml"] = compose(e)
        if build == "poetry":
            files[target / "poetry.toml"] = poetry_toml()
        if build != "uv":
            for path in sorted(source.rglob("*")):
                if (
                    path.is_file()
                    and "__pycache__" not in path.parts
                    and not (e.image and path.name == "schema.py")
                ):
                    files[target / "src" / path.relative_to(source)] = path
    return files


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="report differences, write nothing")
    args = parser.parse_args()
    differ: list[str] = []
    for e in MATRIX:
        files = wanted(e)
        for path, content in files.items():
            text = content.read_bytes() if isinstance(content, Path) else content.encode()
            if not path.exists() or path.read_bytes() != text:
                differ.append(str(path.relative_to(ROOT)))
                if not args.check:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(text)
        # A file in a pip or Poetry project's src/ that the uv project no longer has.
        for build in ("pip", "poetry"):
            src = e.directory(build) / "src"
            for path in src.rglob("*") if src.exists() else []:
                if (
                    path.is_file()
                    and "__pycache__" not in path.parts
                    # what a setuptools build leaves beside the package, gitignored
                    and not any(part.endswith(".egg-info") for part in path.parts)
                    and path not in files
                    and not (e.image and path.name == "schema.py")
                ):
                    differ.append(f"{path.relative_to(ROOT)} (not in the uv project)")
                    if not args.check:
                        path.unlink()
    for line in differ:
        print(("differs: " if args.check else "wrote: ") + line)
    if args.check and differ:
        print(f"{len(differ)} file(s) out of step; run scripts/sync-examples.py")
        return 1
    print(f"{len(MATRIX)} examples x {len(BUILDS)} builds, {'in step' if not differ else 'synced'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
