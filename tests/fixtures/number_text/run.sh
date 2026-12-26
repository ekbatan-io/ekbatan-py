#!/usr/bin/env bash
# Records java.out: Jackson 3.1.8 reading each value of input.txt into a number field.
# Needs a JDK (17+) and network access the first time. Run from anywhere.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
cache="${NUMBER_TEXT_CACHE:-$here/.cache}"
mkdir -p "$cache/lib" "$cache/classes"
fetch() { # path sha1
  local jar="$cache/lib/$(basename "$1")"
  if [ ! -f "$jar" ]; then
    curl -sSfL -o "$jar.part" "https://repo1.maven.org/maven2/$1"
    mv "$jar.part" "$jar"
  fi
  echo "$2  $jar" | shasum -a 1 -c --quiet - || { rm -f "$jar"; echo "checksum mismatch: $1" >&2; exit 1; }
}
fetch tools/jackson/core/jackson-databind/3.1.8/jackson-databind-3.1.8.jar 57f38eece00f227b26916130502ec4082c1b87a5
fetch tools/jackson/core/jackson-core/3.1.8/jackson-core-3.1.8.jar 7d15ed4f722805d4d1413b9537b2f86ab76178a9
fetch com/fasterxml/jackson/core/jackson-annotations/2.21/jackson-annotations-2.21.jar b1bc1868bf02dc0bd6c7836257a036a331005309
javac -cp "$cache/lib/*" -d "$cache/classes" "$here/NumberText.java"
java -cp "$cache/classes:$cache/lib/*" NumberText "$here/input.txt" > "$here/java.out"
echo "recorded $(wc -l < "$here/java.out") lines to $here/java.out"
