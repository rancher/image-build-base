#!/bin/sh

if [ -z "$*" ]; then
    echo "usage: $0 file1 [file2 ... fileN]"
fi

for exe in "${@}"; do
    if [ ! -x "${exe}" ]; then
        echo "$exe: file not found" >&2
        exit 1
    fi

    # Verify the binary was built with the native Go FIPS 140-3 Cryptographic
    # Module (GOFIPS140), rather than BoringCrypto/goboring symbols.
    if ! go version -m "${exe}" | grep -qE '^[[:space:]]*build[[:space:]]+GOFIPS140='; then
        echo "${exe}: missing GOFIPS140 build info" >&2
        exit 1
    fi
done
