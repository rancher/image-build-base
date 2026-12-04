#!/bin/sh

export CGO_ENABLED=${CGO_ENABLED:-1}
# GOFIPS140 selects and statically links the CMVP-validated Go Cryptographic
# Module, enabling FIPS 140-3 mode by default (replaces GOEXPERIMENT=boringcrypto).
export GOFIPS140=${GOFIPS140:-certified}

if [ "${CGO_ENABLED}" != "1" ]; then
  echo "CGO_ENABLED=${CGO_ENABLED}, should be set to 1 for static compilation" >&2
  exit 1
fi

set -x

exec go build -ldflags "-linkmode=external -extldflags \"-static -Wl,--fatal-warnings\" ${GO_LDFLAGS}" "${@}"
