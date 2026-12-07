#!/bin/sh

if [ "${GOFIPS140+x}" = x ]; then
  case "$GOFIPS140" in
    v1.0.0|v1.26.0|certified) ;;
    *)
      echo "GOFIPS140=${GOFIPS140}: expected v1.0.0, v1.26.0, or certified" >&2
      exit 1
      ;;
  esac

  export CGO_ENABLED=${CGO_ENABLED:-0}
  case "$CGO_ENABLED" in
    0|1) ;;
    *)
      echo "CGO_ENABLED=${CGO_ENABLED}: expected 0 or 1 for native FIPS compilation" >&2
      exit 1
      ;;
  esac

  experiments=$(go env GOEXPERIMENT) || exit 1
  case ",$experiments," in
    *,boringcrypto,*)
      echo "GOFIPS140 cannot be used with GOEXPERIMENT=boringcrypto; remove boringcrypto from GOEXPERIMENT" >&2
      exit 1
      ;;
  esac

  gofips140=$(go env GOFIPS140) || exit 1
  if [ "$gofips140" != "$GOFIPS140" ]; then
    echo "The Go toolchain does not recognize GOFIPS140=${GOFIPS140}" >&2
    exit 1
  fi

  if [ "$CGO_ENABLED" = 0 ]; then
    set -x
    exec go build -ldflags "${GO_LDFLAGS}" "$@"
  fi
else
  export CGO_ENABLED=${CGO_ENABLED:-1}
  export GOEXPERIMENT=boringcrypto

  if [ "${CGO_ENABLED}" != "1" ]; then
    echo "CGO_ENABLED=${CGO_ENABLED}, should be set to 1 for static goboring compilation" >&2
    exit 1
  fi
fi

set -x

exec go build -ldflags "-linkmode=external -extldflags \"-static -Wl,--fatal-warnings\" ${GO_LDFLAGS}" "${@}"
