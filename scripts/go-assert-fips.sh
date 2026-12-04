#!/bin/sh

if [ "$#" -eq 0 ]; then
    echo "usage: $0 file1 [file2 ... fileN]" >&2
    exit 1
fi

for exe in "$@"; do
    if [ ! -f "$exe" ] || [ ! -x "$exe" ]; then
        echo "$exe: not an executable file" >&2
        exit 1
    fi

    build_info=$(go version -m -- "$exe") || exit 1
    # Go records the resolved snapshot, which can include a revision suffix.
    if ! printf '%s\n' "$build_info" | grep -Eq '^[[:space:]]+build[[:space:]]+GOFIPS140=(v1\.0\.0|v1\.26\.0)(-[0-9a-f]{8})?$'; then
        echo "$exe: missing supported GOFIPS140 build info (expected v1.0.0 or v1.26.0)" >&2
        exit 1
    fi
done
