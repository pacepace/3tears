# The number service's image: one static binary on a distroless base, run as a non-root user.
#
# Built by `docker buildx bake threetears-numbers` from the 3tears root (docker-bake.hcl), for linux/amd64 and
# linux/arm64 like every image there, and published to ghcr with a 3tears release (.github/workflows/release.yml,
# `numbers-image`). scripts/numbers/check.sh builds it on every change to services/numbers (CI and locally).
#
# The binary is compiled on the build machine's own platform and cross-compiled for the target (Go needs no
# emulator for that), so a two-platform build runs no foreign-architecture code.
#
# Both base images are pinned by tag and digest, so a moved tag cannot change what is built. Move them on purpose:
# the Go tag must equal the `toolchain` line in go.mod (check.sh refuses a mismatch), and each new digest comes
# from `docker buildx imagetools inspect <image>:<tag>`.
#
# No shell, no curl, no jq in the image: the operator scripts (scripts/numbers/) run from an operator's machine and
# reach a copy over HTTP; docs/runbook-number-service.md says where each step runs.

FROM --platform=$BUILDPLATFORM golang:1.26.12-trixie@sha256:d4ca7b1da911392371dfaa6475e733b7a6426da36ab8d28ccc7b0899c8191cf9 AS build
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download && go mod verify
COPY . .
# CGO off: a static binary that needs no libc in the final image. -trimpath keeps build paths out of it; the
# module versions stay in its build info, so `govulncheck -mode=binary` can read the image's binary.
RUN CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH \
    go build -trimpath -buildvcs=false -ldflags="-s -w" -o /out/numbers ./cmd/numbers

# static-debian13:nonroot: CA certificates, time zones and a passwd entry for uid 65532, and nothing else.
FROM gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5
COPY --from=build /out/numbers /usr/local/bin/numbers
USER 65532:65532
# 8080: the HTTP API, /healthz, /readyz and /metrics (-listen). The peer port is whatever -peer-listen names;
# the deployment sets both. etcd's own client port is never opened.
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/numbers"]
