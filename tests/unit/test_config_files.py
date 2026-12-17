"""The layout read from YAML, TOML, JSON and INI files - the same `ShardingConfig` code builds.

Every rule of `ekbatan.config_files`, case by case: the four formats, the key spellings, each
format's environment placeholders, INI's types and sections, and that no error ever shows a value.
Against real databases: `tests/integration/test_config_files_connect.py`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ekbatan.config import (
    DataSourceConfig,
    ShardGroupConfig,
    ShardingConfig,
    ShardMemberConfig,
)
from ekbatan.config_files import load_sharding_config
from ekbatan.errors import ValidationError
from ekbatan.sharding import ShardIdentifier, UnknownShardPolicy

SECRET = "Zq7-s3cret-pw"
ENV = {"DB_PASSWORD": SECRET, "DB_HOST": "db1"}

EXPECTED = ShardingConfig(
    default_shard=ShardIdentifier(0, 0),
    unknown_shard_policy=UnknownShardPolicy.FAIL,
    groups=(
        ShardGroupConfig(
            group=0,
            name="global",
            members=(
                ShardMemberConfig(
                    member=0,
                    name="global-1",
                    configs={
                        "primaryConfig": DataSourceConfig(
                            url="mariadb+pymysql://db1:3306/wallet",
                            username="app",
                            password=SECRET,
                            pool_size=20,
                            pool_pre_ping=False,
                            pool_timeout=7.5,
                            max_lifetime=2700,
                            data_source_properties={
                                "connect_timeout": 10,
                                "ssl": {"capath": "/etc/ssl/certs"},
                            },
                        ),
                        "jobsConfig": DataSourceConfig(
                            url="mariadb+pymysql://db1:3306/wallet",
                            username="app",
                            password=SECRET,
                            pool_size=4,
                        ),
                    },
                ),
            ),
        ),
    ),
)

YAML = """\
other-app-settings: {left: alone}
ekbatan:
  sharding:
    default-shard: {group: 0, member: 0}
    unknown-shard-policy: fail
    groups:
      - group: 0
        name: global
        members:
          - member: 0
            name: global-1
            configs:
              primary-config:
                url: mariadb+pymysql://${DB_HOST}:3306/wallet
                username: app
                password: ${DB_PASSWORD}
                pool-size: 20
                pool-pre-ping: false
                pool-timeout: PT7.5S
                max-lifetime: PT45M
                data-source-properties:
                  connect_timeout: 10
                  ssl: {capath: /etc/ssl/certs}
              jobsConfig:
                url: mariadb+pymysql://${DB_HOST}:3306/wallet
                username: app
                password: ${DB_PASSWORD}
                poolSize: 4
"""

TOML = """\
[ekbatan.sharding]
unknown-shard-policy = "fail"
default-shard = { group = 0, member = 0 }

[[ekbatan.sharding.groups]]
group = 0
name = "global"

[[ekbatan.sharding.groups.members]]
member = 0
name = "global-1"

[ekbatan.sharding.groups.members.configs.primary-config]
url = "mariadb+pymysql://${DB_HOST}:3306/wallet"
username = "app"
password = "${DB_PASSWORD}"
pool_size = 20
pool_pre_ping = false
pool_timeout = "PT7.5S"
max_lifetime = "PT45M"

[ekbatan.sharding.groups.members.configs.primary-config.data-source-properties]
connect_timeout = 10
ssl = { capath = "/etc/ssl/certs" }

[ekbatan.sharding.groups.members.configs.jobsConfig]
url = "mariadb+pymysql://${DB_HOST}:3306/wallet"
username = "app"
password = "${DB_PASSWORD}"
pool_size = 4
"""

JSON = json.dumps(
    {
        "ekbatan": {
            "sharding": {
                "defaultShard": {"group": 0, "member": 0},
                "unknownShardPolicy": "fail",
                "groups": [
                    {
                        "group": 0,
                        "name": "global",
                        "members": [
                            {
                                "member": 0,
                                "name": "global-1",
                                "configs": {
                                    "primaryConfig": {
                                        "url": "mariadb+pymysql://${DB_HOST}:3306/wallet",
                                        "username": "app",
                                        "password": "${DB_PASSWORD}",
                                        "poolSize": 20,
                                        "poolPrePing": False,
                                        "poolTimeout": "PT7.5S",
                                        "maxLifetime": "PT45M",
                                        "dataSourceProperties": {
                                            "connect_timeout": 10,
                                            "ssl": {"capath": "/etc/ssl/certs"},
                                        },
                                    },
                                    "jobsConfig": {
                                        "url": "mariadb+pymysql://${DB_HOST}:3306/wallet",
                                        "username": "app",
                                        "password": "${DB_PASSWORD}",
                                        "poolSize": 4,
                                    },
                                },
                            }
                        ],
                    }
                ],
            }
        }
    }
)

INI = """\
[other-app]
left = alone

[ekbatan.sharding]
unknown-shard-policy = fail

[ekbatan.sharding.default-shard]
group = 0
member = 0

[ekbatan.sharding.groups.0]
group = 0
name = global

[ekbatan.sharding.groups.0.members.0]
member = 0
name = global-1

[ekbatan.sharding.groups.0.members.0.configs.primaryConfig]
url = mariadb+pymysql://%(ENV_DB_HOST)s:3306/wallet
username = app
password = %(ENV_DB_PASSWORD)s
pool_size = 20
pool_pre_ping = false
pool_timeout = PT7.5S
max_lifetime = PT45M

[ekbatan.sharding.groups.0.members.0.configs.primaryConfig.data-source-properties]
connect_timeout = 10

[ekbatan.sharding.groups.0.members.0.configs.primaryConfig.data-source-properties.ssl]
capath = /etc/ssl/certs

[ekbatan.sharding.groups.0.members.0.configs.jobsConfig]
url = mariadb+pymysql://%(ENV_DB_HOST)s:3306/wallet
username = app
password = %(ENV_DB_PASSWORD)s
pool_size = 4
"""


def written(tmp_path: Path, name: str, text: str) -> Path:
    file = tmp_path / name
    file.write_text(text)
    return file


def loaded(tmp_path: Path, name: str, text: str, environ: dict[str, str] | None = None):
    return load_sharding_config(
        written(tmp_path, name, text), environ=ENV if environ is None else environ
    )


def refused(tmp_path: Path, name: str, text: str, environ: dict[str, str] | None = None) -> str:
    with pytest.raises(ValidationError) as caught:
        loaded(tmp_path, name, text, environ)
    message = str(caught.value)
    assert SECRET not in message, message
    return message


# -- the four formats ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text"),
    [("ekbatan.yaml", YAML), ("ekbatan.yml", YAML), ("ekbatan.toml", TOML), ("e.json", JSON)],
)
def test_each_structured_format_builds_the_same_layout_as_code(tmp_path, name, text):
    assert loaded(tmp_path, name, text) == EXPECTED


def test_ini_builds_the_same_layout_as_code(tmp_path):
    """Every INI value is text; the datasource's keys get their declared types, and an unquoted
    number in data-source-properties becomes a number."""
    layout = loaded(tmp_path, "ekbatan.ini", INI)

    primary = layout.groups[0].members[0].primary_config()
    assert primary.pool_size == 20
    assert primary.pool_pre_ping is False
    assert dict(primary.data_source_properties) == {
        "connect_timeout": 10,
        "ssl": {"capath": "/etc/ssl/certs"},
    }
    assert layout.groups[0].members[0].config_for("jobsConfig").pool_size == 4
    assert layout.default_shard == EXPECTED.default_shard
    assert layout.unknown_shard_policy is UnknownShardPolicy.FAIL


def test_an_unknown_extension_is_refused(tmp_path):
    assert "cannot tell the format" in refused(tmp_path, "ekbatan.conf", YAML)


def test_a_file_without_the_layout_says_so(tmp_path):
    assert "no 'ekbatan.sharding'" in refused(tmp_path, "e.yaml", "ekbatan: {other: 1}\n")


# -- keys ------------------------------------------------------------------------------------


def test_an_unknown_key_is_refused_with_its_path(tmp_path):
    message = refused(tmp_path, "e.yaml", YAML.replace("poolSize: 4", "poolsizee: 4"))

    assert "configs.jobsConfig: unknown key 'poolsizee'" in message


def test_a_key_given_twice_in_two_spellings_is_refused(tmp_path):
    message = refused(
        tmp_path, "e.yaml", YAML.replace("poolSize: 4", "poolSize: 4\n                pool-size: 5")
    )

    assert "given twice" in message


def test_driver_setting_names_are_kept_exactly_as_written(tmp_path):
    text = YAML.replace(
        "connect_timeout: 10", "connect_timeout: 10\n                  ha.enableJMX: true"
    )
    primary = loaded(tmp_path, "e.yaml", text).groups[0].members[0].primary_config()

    assert primary.data_source_properties["ha.enableJMX"] is True


# -- placeholders in YAML, TOML, JSON --------------------------------------------------------


def test_a_missing_variable_stops_the_load_naming_it(tmp_path):
    message = refused(tmp_path, "e.yaml", YAML, {"DB_HOST": "db1"})

    assert "environment variable 'DB_PASSWORD' is not set" in message
    assert "primary-config.password" in message


def test_a_variable_set_but_empty_is_used_as_given(tmp_path):
    layout = loaded(tmp_path, "e.yaml", YAML, {"DB_HOST": "db1", "DB_PASSWORD": ""})

    assert layout.groups[0].members[0].primary_config().password == ""


def test_a_default_is_used_when_the_variable_is_not_set(tmp_path):
    text = YAML.replace("pool-size: 20", "pool-size: ${POOL:-7}")

    assert loaded(tmp_path, "e.yaml", text).groups[0].members[0].primary_config().pool_size == 7


def test_a_default_is_used_when_the_variable_is_empty_as_in_the_shell(tmp_path):
    text = YAML.replace("pool-size: 20", "pool-size: ${POOL:-7}")
    layout = loaded(tmp_path, "e.yaml", text, {**ENV, "POOL": ""})

    assert layout.groups[0].members[0].primary_config().pool_size == 7


def test_a_set_variable_wins_over_the_default(tmp_path):
    text = YAML.replace("pool-size: 20", "pool-size: ${POOL:-7}")
    layout = loaded(tmp_path, "e.yaml", text, {**ENV, "POOL": "9"})

    assert layout.groups[0].members[0].primary_config().pool_size == 9


def test_an_empty_default_is_allowed(tmp_path):
    text = YAML.replace("${DB_PASSWORD}", "${NO_SUCH_VARIABLE:-}")

    assert loaded(tmp_path, "e.yaml", text).groups[0].members[0].primary_config().password == ""


def test_a_filled_value_is_inserted_as_is_and_never_read_again(tmp_path):
    layout = loaded(tmp_path, "e.yaml", YAML, {"DB_HOST": "db1", "DB_PASSWORD": "a${B}$$%(ENV_C)s"})

    assert layout.groups[0].members[0].primary_config().password == "a${B}$$%(ENV_C)s"


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("pa$$word", "pa$word"),
        ("a $$ b", "a $ b"),
        ("a $ b", "a $ b"),
        ("$${VALUE}", "${VALUE}"),
        ("$$${VALUE}", "$value"),
        ("$$$${VALUE}", "$${VALUE}"),
        ("${ESCAPED}", "value$$"),
        ("${UNSET:-def$$ault}", "def$$ault"),
        ("${UNSET:-${VALUE}}", "${VALUE}"),
    ],
)
def test_a_doubled_dollar_is_one_literal_dollar(tmp_path, written, read):
    """`$$` is one `$`, as Docker Compose and OpenTelemetry's config files read it (the cases are
    the OpenTelemetry spec's own). A filled-in value is never read again, so a `$$` in a
    variable's value stays two; a default is plain text, so `${A:-${B}}` does not nest."""
    text = YAML.replace("${DB_PASSWORD}", f'"{written}"', 1)
    environ = {**ENV, "VALUE": "value", "ESCAPED": "value$$"}

    password = loaded(tmp_path, "e.yaml", text, environ).groups[0].members[0].primary_config()

    assert password.password == read


def _properties_of(layout):
    return layout.groups[0].members[0].primary_config().data_source_properties


@pytest.mark.parametrize(
    ("written", "value", "read"),
    [
        ("connect_timeout: ${T}", "10", 10),
        ("connect_timeout: ${T:-10}", None, 10),
        ("verify: ${T}", "true", True),
        ("ratio: ${T}", "0.5", 0.5),
        ("application_name: ${T}", "wallet", "wallet"),
        ('application_name: "${T}"', "123", "123"),
        ("application_name: '${T}'", "123", "123"),
        ("options: -c statement_timeout=${T}", "5000", "-c statement_timeout=5000"),
    ],
)
def test_a_variable_in_yaml_driver_settings_is_typed_by_the_quote_rule(
    tmp_path, written, value, read
):
    """Written without quotes, what fills a placeholder in is typed - a number or true/false -
    as `10` is in YAML itself; written in quotes it stays text, as `"10"` does. PyMySQL refuses a
    text `connect_timeout` from deep inside the driver, which is what an untyped `${T}` used to
    hand it."""
    text = YAML.replace("connect_timeout: 10", written)
    environ = {**ENV, "T": value} if value is not None else ENV
    key = written.split(":", 1)[0]

    found = _properties_of(loaded(tmp_path, "e.yaml", text, environ))[key]

    assert found == read and type(found) is type(read), (found, read)


@pytest.mark.parametrize(("written", "read"), [("%(ENV_T)s", 10), ('"%(ENV_T)s"', "10")])
def test_a_variable_in_ini_driver_settings_is_typed_by_the_same_rule(tmp_path, written, read):
    text = INI.replace("connect_timeout = 10", f"connect_timeout = {written}")
    assert text != INI

    found = _properties_of(loaded(tmp_path, "e.ini", text, {**ENV, "T": "10"}))["connect_timeout"]

    assert found == read and type(found) is type(read), (found, read)


@pytest.mark.parametrize(
    ("name", "source", "old", "new"),
    [
        ("e.toml", "TOML", "connect_timeout = 10", 'connect_timeout = "${T}"'),
        ("e.json", "JSON", '"connect_timeout": 10', '"connect_timeout": "${T}"'),
    ],
)
def test_a_variable_in_toml_or_json_driver_settings_stays_text(tmp_path, name, source, old, new):
    """Both formats allow a placeholder only inside a quoted string, so it is always text."""
    text = globals()[source].replace(old, new)
    assert text != globals()[source]

    found = _properties_of(loaded(tmp_path, name, text, {**ENV, "T": "10"}))["connect_timeout"]

    assert found == "10"


def test_the_ini_style_in_yaml_is_refused_with_a_hint(tmp_path):
    message = refused(
        tmp_path, "e.yaml", YAML.replace("${DB_PASSWORD}", '"%(ENV_DB_PASSWORD)s"', 1)
    )

    assert "'%(ENV_...)s' is the INI style" in message


def test_an_unclosed_placeholder_is_refused(tmp_path):
    assert "a '${' with no closing '}'" in refused(
        tmp_path, "e.yaml", YAML.replace("${DB_PASSWORD}", '"${DB_PASSWORD"', 1)
    )


def test_springs_form_and_the_other_forms_are_refused_without_showing_the_default(tmp_path):
    """Spring's `${NAME:default}`, the shell's other forms and a name that is not one are refused
    by the key's path, naming the variable but never the default, which may be a secret."""

    def refused_for(placeholder: str) -> str:
        message = refused(tmp_path, "e.yaml", YAML.replace("${DB_PASSWORD}", f'"{placeholder}"', 1))
        assert "Default-Secret-1" not in message, message
        return message

    spring = refused_for("${DB_PASSWORD:Default-Secret-1}")
    assert (
        "primary-config.password: ${DB_PASSWORD:...} is Spring's form, which is not read here: "
        "write ${DB_PASSWORD:-...}" in spring
    ), spring
    for placeholder in (
        "${DB_PASSWORD-Default-Secret-1}",
        "${DB_PASSWORD:?Default-Secret-1}",
        "${DB_PASSWORD:+Default-Secret-1}",
        "${DB_PASSWORD:=Default-Secret-1}",
        "${DB_PASSWORD.Default-Secret-1}",
        "${DB_PASSWORD Default-Secret-1}",
    ):
        message = refused_for(placeholder)
        assert "${DB_PASSWORD...} is a form not read here" in message, message
    for placeholder in ("${1DB:-Default-Secret-1}", "${:-Default-Secret-1}", "${}"):
        message = refused_for(placeholder)
        assert "a placeholder's name is letters, digits and _" in message, message


# -- INI -------------------------------------------------------------------------------------


def test_ini_reads_environment_variables_and_keys_of_the_same_section(tmp_path):
    primary = loaded(tmp_path, "e.ini", INI).groups[0].members[0].primary_config()

    assert primary.url == "mariadb+pymysql://db1:3306/wallet"
    assert primary.password == SECRET


def test_ini_a_reference_reads_another_key_of_the_same_section(tmp_path):
    text = INI.replace(
        "connect_timeout = 10", "connect_timeout = 10\nread_timeout = %(connect_timeout)s"
    )
    primary = loaded(tmp_path, "e.ini", text).groups[0].members[0].primary_config()

    assert primary.data_source_properties["read_timeout"] == 10


def test_ini_a_doubled_percent_is_a_literal_percent(tmp_path):
    text = INI.replace(
        "username = app\npassword = %(ENV_DB_PASSWORD)s\npool_size = 20",
        "username = app\npassword = 100%%-sure\npool_size = 20",
    )

    assert (
        loaded(tmp_path, "e.ini", text).groups[0].members[0].primary_config().password
        == "100%-sure"
    )


def test_ini_a_percent_in_an_environment_value_is_kept(tmp_path):
    layout = loaded(tmp_path, "e.ini", INI, {"DB_HOST": "db1", "DB_PASSWORD": "p%ss"})

    assert layout.groups[0].members[0].primary_config().password == "p%ss"


def test_ini_a_lone_percent_is_refused_without_showing_the_value(tmp_path):
    text = INI.replace(
        "password = %(ENV_DB_PASSWORD)s\npool_size = 20", f"password = {SECRET}%x\npool_size = 20"
    )

    assert "a '%' must be written '%%'" in refused(tmp_path, "e.ini", text)


def test_ini_a_missing_environment_variable_stops_the_load(tmp_path):
    assert "environment variable 'DB_PASSWORD' is not set" in refused(
        tmp_path, "e.ini", INI, {"DB_HOST": "db1"}
    )


def test_ini_a_reference_to_no_key_suggests_the_environment_form(tmp_path):
    text = INI.replace("%(ENV_DB_PASSWORD)s", "%(DB_PASSWORD)s", 1)

    assert "for an environment variable write '%(ENV_DB_PASSWORD)s'" in refused(
        tmp_path, "e.ini", text
    )


def test_ini_the_yaml_style_is_refused_with_a_hint(tmp_path):
    text = INI.replace("%(ENV_DB_PASSWORD)s", "${DB_PASSWORD}", 1)

    assert "in an INI file an environment variable is written '%(ENV_NAME)s'" in refused(
        tmp_path, "e.ini", text
    )


def test_ini_keys_keep_their_case(tmp_path):
    text = INI.replace("connect_timeout = 10", "connect_timeout = 10\nsslMode = require")
    primary = loaded(tmp_path, "e.ini", text).groups[0].members[0].primary_config()

    assert primary.data_source_properties["sslMode"] == "require"


def test_ini_a_default_section_is_not_copied_into_every_section(tmp_path):
    text = "[DEFAULT]\nsurprise = 1\n\n" + INI

    assert (
        loaded(tmp_path, "e.ini", text).groups[0].members[0].config_for("jobsConfig").pool_size == 4
    )


@pytest.mark.parametrize(
    ("written_as", "becomes"),
    [
        ("10", 10),
        ('"10"', "10"),
        ("'10'", "10"),
        ("1.5", 1.5),
        ("true", True),
        ("false", False),
        ("True", "True"),
        ("yes", "yes"),
        ("require", "require"),
    ],
)
def test_ini_driver_settings_follow_the_quote_rule(tmp_path, written_as, becomes):
    text = INI.replace("connect_timeout = 10", f"probe = {written_as}")
    primary = loaded(tmp_path, "e.ini", text).groups[0].members[0].primary_config()

    assert primary.data_source_properties["probe"] == becomes
    assert type(primary.data_source_properties["probe"]) is type(becomes)


def test_ini_an_environment_value_in_driver_settings_stays_text_when_quoted(tmp_path):
    """The quote rule decides, as for any other INI value: quoted, a filled-in `123` stays the
    text `"123"`; unquoted it would be the number."""
    text = INI.replace("connect_timeout = 10", 'application_name = "%(ENV_APP)s"')
    layout = loaded(tmp_path, "e.ini", text, {**ENV, "APP": "123"})

    assert (
        layout.groups[0].members[0].primary_config().data_source_properties["application_name"]
        == "123"
    )


def test_ini_a_declared_type_is_converted_strictly(tmp_path):
    assert "must be true or false" in refused(
        tmp_path, "e.ini", INI.replace("pool_pre_ping = false", "pool_pre_ping = yes")
    )
    assert "must be a whole number" in refused(
        tmp_path, "e.ini", INI.replace("pool_size = 20", "pool_size = twenty")
    )


def test_ini_list_items_must_be_numbered_without_gaps(tmp_path):
    text = INI.replace("groups.0", "groups.1")

    assert "numbered 0, 1, 2" in refused(tmp_path, "e.ini", text)


# -- types in structured formats -------------------------------------------------------------


def test_a_value_of_the_wrong_type_is_refused_not_guessed(tmp_path):
    assert "must be a whole number" in refused(
        tmp_path, "e.yaml", YAML.replace("pool-size: 20", 'pool-size: "20"')
    )
    assert "must be a whole number" in refused(
        tmp_path, "e.yaml", YAML.replace("pool-size: 20", "pool-size: true")
    )
    assert "must be text - quote it" in refused(
        tmp_path, "e.yaml", YAML.replace("username: app", "username: 1234", 1)
    )


# -- the pool's durations --------------------------------------------------------------------

#: The primary pool in `YAML`, as its refusals name it.
PRIMARY = "e.yaml: ekbatan.sharding.groups[0].members[0].configs.primary-config"

TIMEOUT_REFUSED = (
    "must be an ISO-8601 duration such as PT30S; a bare number is refused "
    "(it used to mean seconds: 30 is PT30S)"
)
LIFETIME_REFUSED = (
    "must be an ISO-8601 duration such as PT30M; a bare number is refused "
    "(it used to mean seconds: 1800 is PT30M)"
)


def with_pool(timeout: str = "PT7.5S", lifetime: str = "PT45M") -> str:
    """`YAML`, its primary pool's two durations written as given."""
    return YAML.replace("pool-timeout: PT7.5S", f"pool-timeout: {timeout}").replace(
        "max-lifetime: PT45M", f"max-lifetime: {lifetime}"
    )


def primary(layout: ShardingConfig) -> DataSourceConfig:
    return layout.groups[0].members[0].primary_config()


@pytest.mark.parametrize(
    ("written", "seconds"),
    [
        ("PT30S", 30.0),
        ("pt0.5s", 0.5),
        ("PT0,25S", 0.25),
        ("PT10M", 600.0),
        ("PT1H30M", 5400.0),
        ("P7D", 604800.0),
        # A nanosecond, Java's precision: kept, not rounded to nothing.
        ("PT0.000000001S", 1e-9),
    ],
)
def test_pool_timeout_reads_an_iso_8601_duration_as_seconds(tmp_path, written, seconds):
    assert primary(loaded(tmp_path, "e.yaml", with_pool(timeout=written))).pool_timeout == seconds


@pytest.mark.parametrize(
    ("written", "seconds"),
    [
        ("PT30M", 1800),
        ("PT90S", 90),
        ("P7D", 604800),
        ("PT1.000S", 1),
        ("PT1S", 1),
    ],
)
def test_max_lifetime_reads_an_iso_8601_duration_as_whole_seconds(tmp_path, written, seconds):
    lifetime = primary(loaded(tmp_path, "e.yaml", with_pool(lifetime=written))).max_lifetime

    assert lifetime == seconds
    assert type(lifetime) is int


@pytest.mark.parametrize("written", ["30", "2.5", '"30"', "'2.5'", "-5", "'.5'"])
def test_pool_timeout_refuses_a_bare_number_saying_what_it_used_to_mean(tmp_path, written):
    message = refused(tmp_path, "e.yaml", with_pool(timeout=written))

    assert message == f"{PRIMARY}.pool-timeout: {TIMEOUT_REFUSED}"


@pytest.mark.parametrize("written", ["30s", "PT", "thirty seconds", "true", '""', "null", "5 s"])
def test_pool_timeout_refuses_other_text_without_a_word_about_numbers(tmp_path, written):
    """``30s`` is not a bare number: it gets the ISO-8601 example and nothing about the old unit."""
    message = refused(tmp_path, "e.yaml", with_pool(timeout=written))

    assert message == f"{PRIMARY}.pool-timeout: must be an ISO-8601 duration such as PT30S"


@pytest.mark.parametrize("written", ["1800", "1800.0", '"1800"'])
def test_max_lifetime_refuses_a_bare_number_saying_what_it_used_to_mean(tmp_path, written):
    message = refused(tmp_path, "e.yaml", with_pool(lifetime=written))

    assert message == f"{PRIMARY}.max-lifetime: {LIFETIME_REFUSED}"


@pytest.mark.parametrize("written", ["30m", "half an hour"])
def test_max_lifetime_refuses_other_text_without_a_word_about_numbers(tmp_path, written):
    message = refused(tmp_path, "e.yaml", with_pool(lifetime=written))

    assert message == f"{PRIMARY}.max-lifetime: must be an ISO-8601 duration such as PT30M"


@pytest.mark.parametrize(
    ("name", "text", "key"),
    [
        ("e.toml", TOML.replace('pool_timeout = "PT7.5S"', "pool_timeout = 30"), "pool_timeout"),
        ("e.toml", TOML.replace('pool_timeout = "PT7.5S"', 'pool_timeout = "30"'), "pool_timeout"),
        ("e.json", JSON.replace('"poolTimeout": "PT7.5S"', '"poolTimeout": 30'), "poolTimeout"),
        ("e.json", JSON.replace('"poolTimeout": "PT7.5S"', '"poolTimeout": 2.5'), "poolTimeout"),
        ("e.ini", INI.replace("pool_timeout = PT7.5S", "pool_timeout = 30"), "pool_timeout"),
        ("e.ini", INI.replace("pool_timeout = PT7.5S", 'pool_timeout = "30"'), "pool_timeout"),
        ("e.yaml", with_pool(timeout="${POOL_TIMEOUT:-30}"), "pool-timeout"),
        ("e.yaml", with_pool(timeout='"${POOL_TIMEOUT:-30}"'), "pool-timeout"),
    ],
)
def test_a_bare_number_is_refused_in_every_format_and_from_a_placeholder(tmp_path, name, text, key):
    message = refused(tmp_path, name, text)

    assert message.startswith(f"{name}: ekbatan.sharding."), message
    assert message.endswith(f".{key}: {TIMEOUT_REFUSED}"), message


@pytest.mark.parametrize("written", ["PT1.5S", "PT0.5S", "PT1.000000001S", "PT-0.5S"])
def test_max_lifetime_refuses_a_fraction_of_a_second_rather_than_rounding(tmp_path, written):
    message = refused(tmp_path, "e.yaml", with_pool(lifetime=written))

    assert message == (
        f"{PRIMARY}.max-lifetime: must be whole seconds, such as PT30M; "
        "a fraction of a second is refused, not rounded"
    )


LIFETIME_NOT_POSITIVE = (
    "must be positive; zero would make SQLAlchemy open a new connection for every use, and a "
    "negative duration would make it never replace one; for practically no limit, write a long "
    "duration such as P30D"
)


@pytest.mark.parametrize("written", ["PT0S", "P0D", "PT-1S", "-PT1S", "-P30D"])
def test_max_lifetime_refuses_zero_and_a_negative_duration(tmp_path, written):
    """SQLAlchemy reads 0 as "replace the connection at every checkout" and a negative number as
    "never replace it"; a file says which with a duration, P30D for practically no limit."""
    message = refused(tmp_path, "e.yaml", with_pool(lifetime=written))

    assert message == f"{PRIMARY}.max-lifetime: {LIFETIME_NOT_POSITIVE}"


@pytest.mark.parametrize(
    ("name", "text", "key"),
    [
        ("e.yaml", with_pool(lifetime="PT0S"), "max-lifetime"),
        ("e.toml", TOML.replace('max_lifetime = "PT45M"', 'max_lifetime = "PT0S"'), "max_lifetime"),
        ("e.json", JSON.replace('"maxLifetime": "PT45M"', '"maxLifetime": "PT0S"'), "maxLifetime"),
        ("e.ini", INI.replace("max_lifetime = PT45M", "max_lifetime = PT0S"), "max_lifetime"),
        ("e.yaml", with_pool(lifetime="${MAX_LIFETIME:-PT0S}"), "max-lifetime"),
    ],
)
def test_a_zero_max_lifetime_is_refused_in_every_format_and_from_a_placeholder(
    tmp_path, name, text, key
):
    message = refused(tmp_path, name, text)

    assert message.startswith(f"{name}: ekbatan.sharding."), message
    assert message.endswith(f".{key}: {LIFETIME_NOT_POSITIVE}"), message


RENAMED = (
    "pool_recycle is now max_lifetime, with the same meaning: how old a connection may get "
    "before it is replaced; rename the key to "
)


@pytest.mark.parametrize(
    ("name", "text", "old", "new"),
    [
        ("e.yaml", YAML.replace("max-lifetime:", "pool-recycle:"), "pool-recycle", "max-lifetime"),
        ("e.yaml", YAML.replace("max-lifetime:", "poolRecycle:"), "poolRecycle", "maxLifetime"),
        ("e.yaml", YAML.replace("max-lifetime:", "pool_recycle:"), "pool_recycle", "max_lifetime"),
        ("e.toml", TOML.replace("max_lifetime", "pool_recycle"), "pool_recycle", "max_lifetime"),
        ("e.json", JSON.replace('"maxLifetime":', '"poolRecycle":'), "poolRecycle", "maxLifetime"),
        ("e.ini", INI.replace("max_lifetime =", "pool_recycle ="), "pool_recycle", "max_lifetime"),
    ],
)
def test_the_old_name_pool_recycle_is_refused_naming_the_new_one(tmp_path, name, text, old, new):
    """Renamed, not dropped: a file that still says ``pool-recycle`` stops at startup and is told
    the key's new name in the spelling it used, rather than being called unknown."""
    message = refused(tmp_path, name, text)

    assert message.startswith(f"{name}: ekbatan.sharding."), message
    assert message.endswith(f".{old}: {RENAMED}{new}"), message


def test_the_old_name_is_refused_even_beside_the_new_one(tmp_path):
    both = "max-lifetime: PT45M\n                pool-recycle: PT1H"
    text = YAML.replace("max-lifetime: PT45M", both)

    assert refused(tmp_path, "e.yaml", text) == f"{PRIMARY}.pool-recycle: {RENAMED}max-lifetime"


@pytest.mark.parametrize("written", ["PT0S", "PT-5S", "-PT0.5S"])
def test_pool_timeout_keeps_its_rule_that_it_must_be_positive(tmp_path, written):
    message = refused(tmp_path, "e.yaml", with_pool(timeout=written))

    assert message.startswith(f"{PRIMARY}: pool_timeout must be positive"), message


def test_a_pool_timeout_too_long_for_a_number_is_refused_with_its_path(tmp_path):
    message = refused(tmp_path, "e.yaml", with_pool(timeout="PT" + "9" * 400 + "S"))

    assert message == f"{PRIMARY}.pool-timeout: is too long a duration"


def test_a_pool_duration_takes_a_placeholder_in_every_style(tmp_path):
    text = with_pool(timeout="${POOL_TIMEOUT:-PT10S}")
    ini = INI.replace("max_lifetime = PT45M", "max_lifetime = %(ENV_MAX_LIFETIME)s")

    assert primary(loaded(tmp_path, "e.yaml", text)).pool_timeout == 10.0
    assert (
        primary(loaded(tmp_path, "e.yaml", text, {**ENV, "POOL_TIMEOUT": "PT2S"})).pool_timeout
        == 2.0
    )
    assert (
        primary(loaded(tmp_path, "e.ini", ini, {**ENV, "MAX_LIFETIME": "PT1H"})).max_lifetime
        == 3600
    )


def test_driver_settings_keep_the_drivers_own_unit(tmp_path):
    # Names and units inside data-source-properties are the driver's: `connect_timeout` stays
    # the number written, and ISO-looking text there is not read as a duration.
    text = YAML.replace(
        "connect_timeout: 10", "connect_timeout: 10\n                  read_timeout: PT5S"
    )
    properties = primary(loaded(tmp_path, "e.yaml", text)).data_source_properties

    assert properties["connect_timeout"] == 10
    assert properties["read_timeout"] == "PT5S"


def test_a_pool_left_out_of_the_file_keeps_the_code_defaults(tmp_path):
    jobs = loaded(tmp_path, "e.yaml", YAML).groups[0].members[0].configs["jobsConfig"]

    assert (jobs.pool_timeout, jobs.max_lifetime) == (30.0, 1800)


# -- errors never show a value ---------------------------------------------------------------


def test_the_config_classes_refusals_carry_the_path(tmp_path):
    text = YAML.replace(
        "url: mariadb+pymysql://${DB_HOST}", f"url: mariadb+pymysql://app:{SECRET}@db1", 1
    )
    message = refused(tmp_path, "e.yaml", text)

    assert "configs.primary-config" in message
    assert "a user name and a password before an '@'" in message


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("e.yaml", f"a: b\npassword: {SECRET}: c\n"),
        ("e.yaml", f'key: "{SECRET}\n'),
        ("e.toml", f'ekbatan = "{SECRET}\n'),
        ("e.json", f'{{"ekbatan": "{SECRET}"'),
        ("e.ini", f"no section header {SECRET}\n"),
        ("e.ini", f"[a]\nb = {SECRET}\nb = {SECRET}\n"),
    ],
    ids=[
        "yaml mapping",
        "yaml unclosed quote",
        "toml",
        "json",
        "ini without a section",
        "ini duplicate key",
    ],
)
def test_a_broken_file_is_refused_without_quoting_it(tmp_path, name, text):
    message = refused(tmp_path, name, text)

    assert "not valid" in message or "not a valid" in message


@pytest.mark.parametrize(
    ("written_as", "read"),
    [
        ("useDefaultShard", UnknownShardPolicy.USE_DEFAULT_SHARD),
        ("UseDefaultShard", UnknownShardPolicy.USE_DEFAULT_SHARD),
        ("' fail '", UnknownShardPolicy.FAIL),
        ("''", UnknownShardPolicy.USE_DEFAULT_SHARD),
        ("", UnknownShardPolicy.USE_DEFAULT_SHARD),
    ],
)
def test_the_policy_in_a_file_is_read_as_java_reads_it(tmp_path, written_as, read):
    """A Java `application.yml` written as Java documents it - `useDefaultShard` - loads, and a
    padded or empty value reads as Java's does."""
    text = YAML.replace("unknown-shard-policy: fail", f"unknown-shard-policy: {written_as}")
    assert loaded(tmp_path, "ekbatan.yaml", text).unknown_shard_policy is read


# -- the environment is read by name, never held whole (EKB-0436-) ----------------------------

OTHER_SECRET = "Mk-7f3a-OTHER-SECRET"


def _holds(value: object, marker: str, depth: int = 0) -> bool:
    """Whether ``value`` - or what it holds, a few levels down - is the environment or has
    ``marker`` in it."""
    import os

    if value is os.environ or depth > 4:
        return value is os.environ
    if isinstance(value, str):
        return marker in value
    # Plain dicts only: a ConfigParser is a mapping too, and reading it would interpolate.
    if isinstance(value, dict):
        return any(_holds(v, marker, depth + 1) for v in list(value.values()))
    if isinstance(value, (list, tuple, set)):
        return any(_holds(v, marker, depth + 1) for v in value)
    if callable(value) and getattr(value, "__self__", None) is os.environ:
        return True
    held = getattr(value, "__dict__", None)
    return isinstance(held, dict) and _holds(held, marker, depth + 1)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "ekbatan.yaml",
            "ekbatan:\n  sharding:\n    default-shard: {group: 0, member: 0}\n"
            "    groups:\n      - group: 0\n        name: g\n        members:\n"
            "          - member: 0\n            name: m\n            primary-config:\n"
            "              url: postgresql://h/db\n              password: ${DB_PASSWORD}\n"
            "              username: ${NOT_SET_ANYWHERE}\n",
        ),
        (
            "ekbatan.ini",
            "[ekbatan.sharding.groups.0]\ngroup = 0\nname = g\n"
            "[ekbatan.sharding.groups.0.members.0]\nmember = 0\nname = m\n"
            "[ekbatan.sharding.groups.0.members.0.primary-config]\nurl = postgresql://h/db\n"
            "password = %(ENV_DB_PASSWORD)s\nusername = %(ENV_NOT_SET_ANYWHERE)s\n",
        ),
    ],
    ids=["yaml", "ini"],
)
def test_loading_never_holds_the_environment_and_its_error_shows_no_secret(
    tmp_path, monkeypatch, name, text
):
    """No ``environ=``: each placeholder is looked up by name. A file whose placeholder is not
    set fails while it is being filled in, and leaves a traceback whose frames hold neither
    ``os.environ`` nor a variable the file never named."""
    monkeypatch.setenv("DB_PASSWORD", SECRET)
    monkeypatch.setenv("SOME_OTHER_PASSWORD", OTHER_SECRET)
    path = tmp_path / name
    path.write_text(text)

    with pytest.raises(ValidationError) as raised:
        load_sharding_config(path)

    assert SECRET not in str(raised.value) and OTHER_SECRET not in str(raised.value)
    frames = []
    tb = raised.value.__traceback__
    while tb is not None:
        frames.append(tb.tb_frame)
        tb = tb.tb_next
    assert any(f.f_code.co_filename.endswith("ekbatan/config_files.py") for f in frames)
    holding = [
        f"{frame.f_code.co_name}.{local}"
        for frame in frames
        if frame.f_code.co_filename.endswith("ekbatan/config_files.py")
        for local, value in frame.f_locals.items()
        if _holds(value, OTHER_SECRET)
    ]
    assert holding == [], f"these hold the environment: {holding}"
