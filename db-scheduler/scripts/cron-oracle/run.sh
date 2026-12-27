#!/usr/bin/env bash
# Runs CronOracle: Java db-scheduler 16.12.0's own CronSchedule (cron-utils 9.2.1 shaded inside
# it), the version Ekbatan for Java ships. Reads "style TAB pattern TAB zone TAB start TAB count"
# lines on stdin; see CronOracle.java. Needs a JDK (17+) and network access the first time.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
cache="${CRON_ORACLE_CACHE:-$here/.cache}"
mkdir -p "$cache/lib" "$cache/classes"
fetch() { # path sha1
  local jar="$cache/lib/$(basename "$1")"
  if [ ! -f "$jar" ]; then
    curl -sSfL -o "$jar.part" "https://repo1.maven.org/maven2/$1"
    mv "$jar.part" "$jar"
  fi
  echo "$2  $jar" | shasum -a 1 -c --quiet - || { rm -f "$jar"; echo "checksum mismatch: $1" >&2; exit 1; }
}
fetch com/github/kagkarlsson/db-scheduler/16.12.0/db-scheduler-16.12.0.jar 129913568e06c3fd3a3480c896d698653d2fdf74
fetch org/slf4j/slf4j-api/2.0.17/slf4j-api-2.0.17.jar d9e58ac9c7779ba3bf8142aff6c830617a7fe60f
if [ ! -f "$cache/classes/CronOracle.class" ] || [ "$here/CronOracle.java" -nt "$cache/classes/CronOracle.class" ]; then
  javac -cp "$cache/lib/*" -d "$cache/classes" "$here/CronOracle.java"
fi
exec java -cp "$cache/classes:$cache/lib/*" CronOracle
