#!/bin/sh
# Entrypoint for the ephemeral B review container (OpenCode 2.4.2).
#
# B is started per run by C/T-6. It gets only read-only mounts:
#   /workspace/repo    per-run checkout (ro)
#   /workspace/input   task/pr/diff/comments (ro)
#   /opt/reviewer/config  reviewer/agent (ro)
#   /opt/reviewer/ca/ca.pem  optional internal CA bundle (ro, D-111)
# and a writable tmpfs /tmp. The root filesystem is read-only.
set -eu

SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)
# Force isolation-critical env before OpenCode starts. Values from an
# inherited `docker run -e` must not weaken config isolation.
. "$SCRIPT_DIR/b-env.sh"

# Fail closed if a C-only secret leaked into the B environment. B must never
# have GitHub credentials, the database URL or the webhook secret.
for name in GITHUB_PAT GITHUB_TOKEN GH_TOKEN DATABASE_URL GITHUB_WEBHOOK_SECRET; do
    eval "value=\${$name:-}"
    if [ -n "$value" ]; then
        echo "refusing to start B: forbidden environment variable $name is set" >&2
        exit 1
    fi
done

# The config must come only from the product config dir, never from an ad-hoc
# file or inline content.
if [ -n "${OPENCODE_CONFIG:-}" ] || [ -n "${OPENCODE_CONFIG_CONTENT:-}" ]; then
    echo "refusing to start B: OPENCODE_CONFIG/OPENCODE_CONFIG_CONTENT must be unset" >&2
    exit 1
fi

: "${ALFAGEN_BASE_URL:?ALFAGEN_BASE_URL is required in B}"
: "${ALFAGEN_API_KEY:?ALFAGEN_API_KEY is required in B}"

if [ "$#" -eq 0 ]; then
    echo "usage: opencode-b <review prompt or runner arguments>" >&2
    exit 2
fi

if [ ! -f "$OPENCODE_CONFIG_DIR/opencode.jsonc" ]; then
    echo "refusing to start B: product config is not mounted at $OPENCODE_CONFIG_DIR" >&2
    exit 1
fi

# An internal CA bundle (D-111) is mounted read-only and announced through
# NODE_EXTRA_CA_CERTS (and SSL_CERT_FILE for non-Node clients). If a variable
# was announced but the file is missing or unreadable, fail closed instead of
# silently falling back to the public roots. Neither the path nor the PEM
# content is printed. Explicit checks avoid eval on operator-provided values.
if [ -n "${NODE_EXTRA_CA_CERTS:-}" ] \
    && { [ ! -f "$NODE_EXTRA_CA_CERTS" ] || [ ! -r "$NODE_EXTRA_CA_CERTS" ]; }; then
    echo "refusing to start B: NODE_EXTRA_CA_CERTS is set but the CA bundle is not readable" >&2
    exit 1
fi
if [ -n "${SSL_CERT_FILE:-}" ] \
    && { [ ! -f "$SSL_CERT_FILE" ] || [ ! -r "$SSL_CERT_FILE" ]; }; then
    echo "refusing to start B: SSL_CERT_FILE is set but the CA bundle is not readable" >&2
    exit 1
fi

# HOME and OPENCODE_DB live on the tmpfs. Create them after the tmpfs mount,
# not at image build time.
mkdir -p "$HOME" /tmp/opencode

exec opencode run \
    --standalone \
    --format json \
    --agent review-orchestrator \
    --model alfagen/VIP-EVC-DeepSeek-V4.1-Flash \
    --auto \
    "$@"
