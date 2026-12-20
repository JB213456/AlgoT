# Postgres backend for market-data-db (Phase 1 of the DuckDB -> Postgres
# migration, see the plan in the session this was created from). Kept as its
# own tiny image, built/scanned/signed through the same pipeline as every
# other service image in this cluster -- no manifest here pulls a public
# image directly.
FROM postgres:16-bookworm@sha256:8689d381567b857f523c0ec651a5b9143b352dc8b6c96c6823c566ba54a7458a

# libpam-modules CVE-2025-6020 (directory traversal) -- the release gate in
# deployment/scripts/build-arm64-images.sh fails on any HIGH/CRITICAL CVE
# with a released fix, so pin past it. Bump when a newer fix is published.
# This cluster's egress only permits outbound 443, not 80 (same gotcha as
# ../Dockerfile's base image), so apt sources need rewriting to https://.
# Unlike that base image, this one has no ca-certificates installed at all,
# so the https fetch would otherwise fail cert verification -- bootstrap it
# with one unverified fetch (acceptable: ca-certificates' own package, only
# to get the trust store that then verifies everything after it) before
# doing a normal, verified update/upgrade.
RUN find /etc/apt \( -name '*.list' -o -name '*.sources' \) -exec sed -i \
        -e 's|http://deb.debian.org|https://deb.debian.org|g' \
        -e 's|http://apt.postgresql.org|https://apt.postgresql.org|g' {} + \
    && apt-get -o Acquire::https::Verify-Peer=false update \
    && apt-get -o Acquire::https::Verify-Peer=false install -y --no-install-recommends ca-certificates \
    && apt-get update \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*

# gosu (used only to drop from root to the postgres user) is never invoked
# here -- USER below runs the container as a non-root uid from the start,
# so the entrypoint's `[ "$(id -u)" = '0' ]` check is always false and gosu
# is skipped. Its bundled go1.24.6 runtime carries several HIGH/CRITICAL
# CVEs (CVE-2025-68121 etc.) that the release gate would otherwise fail on;
# since it's dead weight we don't use, delete it rather than try to patch a
# static binary we don't control the build of.
RUN rm -f /usr/local/bin/gosu

# Matches the StatefulSet's pod-level runAsUser/runAsGroup/fsGroup (10001).
USER 10001:10001
