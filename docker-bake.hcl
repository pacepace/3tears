# Docker Bake orchestration for the 3tears + aibots platform.
#
# This file is canonically version-controlled inside the 3tears repo because
# 3tears owns the framework + its base image. The build contexts address
# every sibling repo via relative path (`../14-eng-ai-bot`, etc.) so all
# four repos must live as siblings of 3tears under the same parent
# directory (the layout used in development and CI).
#
# Invocation MUST be from THIS directory (the 3tears repo root) because
# buildx resolves a target's `context` relative to the bake file's
# directory. Running from anywhere else (or via a symlink at the parent)
# breaks the `../<repo>` paths. The hub repo ships scripts/dev-build-local.sh
# which handles the cd plus the `--allow=fs.read=..` flag buildx
# requires for contexts that read from outside the bake-file directory.
# (The hub's scripts/dev-build.sh is the RELEASED-mode build and does not
# use this file at all — it needs no 3tears checkout.)
#
# Targets and groups:
#   docker buildx bake threetears-base   # just the framework base
#   docker buildx bake aibots-base       # framework + SDK base
#   docker buildx bake base              # both bases
#   docker buildx bake hub               # hub consumer image
#   docker buildx bake admin             # admin agent consumer image
#   docker buildx bake identity          # identity-core/identity-edge consumer image
#   docker buildx bake all               # everything
#
# The cross-target `contexts` wiring (target:threetears-base, target:aibots-base)
# means local-dev `bake all` builds the bases first and consumers consume the
# in-flight target output without round-tripping through the registry.
# CI uses `--push` to publish bases first, then consumers via the registry tag.

# ---------------------------------------------------------------------------
# Variables
# ---------------------------------------------------------------------------

variable "VERSION" {
  # tracks the 3tears framework release (git tag). bump in lockstep
  # with the framework version. The cross-target ``contexts`` keys and
  # base-image ``args`` below both derive from REGISTRY + VERSION, so
  # buildx substitutes the in-flight base target (no registry round-trip)
  # without any per-Dockerfile string to keep in sync. The Dockerfile ARG
  # defaults are now neutral standalone-build fallbacks only -- bake always
  # injects the resolved value via ``args``.
  default = "v0.102.0"
}

# Registry namespace every image is tagged under and every base image is
# pulled from. This is the SINGLE knob for "where do these images live":
#   * local dev  -- leave the default. `aibots` is a bare, host-less namespace
#                   so images tag as `aibots/aibots-hub:<version>` and load into
#                   the local daemon; with no registry host they CANNOT be
#                   accidentally pushed to anyone's account.
#   * CI / cluster -- set the REGISTRY env var (bake reads it automatically),
#                   e.g. `REGISTRY=<acct>.dkr.ecr.<region>.amazonaws.com/aibots`.
# NEVER hardcode a specific (least of all a personal) registry here -- the base
# image references below derive from this variable, so one override moves the
# whole build graph, base images included.
variable "REGISTRY" {
  default = "aibots"
}

# Multi-arch: linux/amd64 (CI runners, x86 prod) + linux/arm64 (Apple Silicon
# dev, ARM cloud nodes). PLATFORMS is a comma-separated string so it can be
# overridden as a single CLI flag (--set "*.platforms=linux/amd64").
variable "PLATFORMS" {
  default = "linux/amd64,linux/arm64"
}

# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------

group "default" {
  # default build set: bases + the consumers whose contexts live in
  # repos required by the SDK README's prerequisites
  # ({3tears, 14-eng-ai-bot, 14-eng-ai-bot-agents}). admin lives in its
  # own sibling repo (14-eng-ai-bot-agent-admin) which most SDK consumers
  # do not check out -- making admin part of the default build forces an
  # otherwise-unnecessary clone and produces a "context not found" bake
  # error for anyone following the documented prerequisites. opt into
  # building admin via the explicit `admin` target or the `all` group.
  # identity is excluded for the identical reason: its context lives in
  # the separate 14-eng-ai-bot-identity sibling repo, also not one of the
  # documented prerequisites -- opt in via the explicit `identity` target
  # or the `all` group.
  targets = ["threetears-base", "aibots-base", "hub", "agent"]
}

group "base" {
  targets = ["threetears-base", "aibots-base"]
}

group "consumers" {
  # every consumer image; requires the admin and identity repos as siblings
  targets = ["hub", "admin", "agent", "identity"]
}

group "all" {
  # everything (bases + every consumer); requires the admin and identity
  # repos as siblings. invoke explicitly when you want admin/identity built
  # locally
  targets = ["threetears-base", "aibots-base", "hub", "admin", "agent", "identity"]
}

# ---------------------------------------------------------------------------
# Common settings (HCL inheritance via target "common")
# ---------------------------------------------------------------------------

target "common" {
  platforms = split(",", PLATFORMS)
}

# ---------------------------------------------------------------------------
# Base images
# ---------------------------------------------------------------------------

target "threetears-base" {
  inherits   = ["common"]
  context    = "../3tears"
  dockerfile = "docker/Dockerfile"
  tags = [
    "${REGISTRY}/threetears-base:${VERSION}",
    "${REGISTRY}/threetears-base:latest",
  ]
}

target "aibots-base" {
  inherits   = ["common"]
  context    = "../14-eng-ai-bot-agents"
  dockerfile = "docker/Dockerfile"
  contexts = {
    # Wires the in-flight threetears-base target as a build context, so
    # `bake all` builds the framework base then immediately consumes it
    # without a registry round-trip during local development. The key MUST
    # equal the THREETEARS_BASE arg below verbatim (both derive from the
    # same REGISTRY + VERSION vars, so they stay in lockstep by construction).
    "${REGISTRY}/threetears-base:${VERSION}" = "target:threetears-base"
  }
  args = {
    THREETEARS_BASE = "${REGISTRY}/threetears-base:${VERSION}"
  }
  tags = [
    "${REGISTRY}/aibots-base:${VERSION}",
    "${REGISTRY}/aibots-base:latest",
  ]
}

# ---------------------------------------------------------------------------
# Consumer images
# ---------------------------------------------------------------------------

target "hub" {
  inherits   = ["common"]
  context    = "../14-eng-ai-bot"
  dockerfile = "Dockerfile"
  contexts = {
    "${REGISTRY}/aibots-base:${VERSION}" = "target:aibots-base"
  }
  args = {
    AIBOTS_BASE = "${REGISTRY}/aibots-base:${VERSION}"
  }
  tags = [
    "${REGISTRY}/aibots-hub:${VERSION}",
    "${REGISTRY}/aibots-hub:latest",
  ]
}

target "admin" {
  inherits   = ["common"]
  context    = "../14-eng-ai-bot-agent-admin"
  dockerfile = "Dockerfile"
  contexts = {
    "${REGISTRY}/aibots-base:${VERSION}" = "target:aibots-base"
  }
  args = {
    AIBOTS_BASE = "${REGISTRY}/aibots-base:${VERSION}"
  }
  tags = [
    "${REGISTRY}/aibots-admin:${VERSION}",
    "${REGISTRY}/aibots-admin:latest",
  ]
}

# generic declarative-agent image: aibots-base + the SDK's generic runner CMD.
# any config-only agent (e.g. ots) runs on this; no per-agent image needed.
target "agent" {
  inherits   = ["common"]
  context    = "../14-eng-ai-bot-agents"
  dockerfile = "docker/agent/Dockerfile"
  contexts = {
    "${REGISTRY}/aibots-base:${VERSION}" = "target:aibots-base"
  }
  args = {
    AIBOTS_BASE = "${REGISTRY}/aibots-base:${VERSION}"
  }
  tags = [
    "${REGISTRY}/aibots-agent:${VERSION}",
    "${REGISTRY}/aibots-agent:latest",
  ]
}

# identity-core (NATS-native RPC service) + identity-edge (thin HTTP relay), two
# processes from one image (CMD defaults to identity-core; override to identity-edge
# at deploy time). Unlike every other consumer target above, this one does NOT consume
# aibots-base: its own Dockerfile's docstring documents that this repo is deliberately
# NOT part of the 3tears/docker-bake.hcl shared-base-image pipeline -- its dependencies
# resolve entirely from published PyPI packages (plain registry pins, no
# [tool.uv.sources] path override), so a plain standalone python base image is
# sufficient. No `contexts`/`args` block, therefore -- there is no aibots-base to wire in.
target "identity" {
  inherits   = ["common"]
  context    = "../14-eng-ai-bot-identity"
  dockerfile = "Dockerfile"
  contexts = {
    # Same wiring as aibots-base: identity inherits threetears-base, so a local
    # `bake` builds the framework base from source and consumes it with no
    # registry round-trip. The key MUST equal the THREETEARS_BASE arg verbatim.
    "${REGISTRY}/threetears-base:${VERSION}" = "target:threetears-base"
  }
  args = {
    THREETEARS_BASE = "${REGISTRY}/threetears-base:${VERSION}"
  }
  # ONE image, FOUR tags. identity-core and identity-edge are the same artifact
  # differing only in CMD (the Dockerfile says so), and the compose files consume
  # them under those two names -- so tagging only `aibots-identity` left compose
  # asking for a tag nothing ever wrote, which surfaces as "pull access denied"
  # and reads like an auth problem. Both names are produced here.
  tags = [
    "${REGISTRY}/aibots-identity-core:${VERSION}",
    "${REGISTRY}/aibots-identity-core:latest",
    "${REGISTRY}/aibots-identity-edge:${VERSION}",
    "${REGISTRY}/aibots-identity-edge:latest",
  ]
}

# ---------------------------------------------------------------------------
# 3tears-scrape's nodriver sidecar (AGPL-3.0 isolation boundary)
# ---------------------------------------------------------------------------

# Standalone, genuinely separate-process HTTP wrapper around nodriver
# (AGPL-3.0) -- never imported as a Python library by 3tears-scrape (MIT).
# In-repo context (unlike the cross-repo consumer targets above), its own
# base image (python:3.12-slim-bookworm, not threetears-base/aibots-base),
# not wired into any group by default -- opt in explicitly, the same way
# `admin` is, since not every 3tears-scrape consumer needs the sidecar
# backend (CamoufoxDriver is a fully in-process alternative).
target "nodriver-sidecar" {
  inherits   = ["common"]
  context    = "packages/scrape/sidecar"
  dockerfile = "Dockerfile"
  tags = [
    "${REGISTRY}/nodriver-sidecar:${VERSION}",
    "${REGISTRY}/nodriver-sidecar:latest",
  ]
}

# ---------------------------------------------------------------------------
# The number service (services/numbers: Go, etcd inside)
# ---------------------------------------------------------------------------

# In-repo context like the sidecar, its own base images (a Go build stage and a
# distroless runtime; services/numbers/Dockerfile), in no group, and published
# with a release the way the sidecar is (release.yml, `numbers-image`).
# scripts/numbers/check.sh builds it, with no output, on every change to
# services/numbers.
target "threetears-numbers" {
  inherits   = ["common"]
  context    = "services/numbers"
  dockerfile = "Dockerfile"
  tags = [
    "${REGISTRY}/threetears-numbers:${VERSION}",
    "${REGISTRY}/threetears-numbers:latest",
  ]
}

# the messaging service (services/messaging): the base image with the command that serves
target "threetears-messaging" {
  inherits   = ["common"]
  context    = "services/messaging"
  dockerfile = "Dockerfile"
  contexts = {
    "${REGISTRY}/threetears-base:${VERSION}" = "target:threetears-base"
  }
  args = {
    THREETEARS_BASE = "${REGISTRY}/threetears-base:${VERSION}"
  }
  tags = [
    "${REGISTRY}/threetears-messaging:${VERSION}",
    "${REGISTRY}/threetears-messaging:latest",
  ]
}
