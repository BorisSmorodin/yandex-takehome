#!/bin/sh
# Fixed isolation environment for the ephemeral B container.
# Sourced by b-entrypoint.sh BEFORE any OpenCode process starts.
#
# These values are deliberately not inherited from `docker run -e`: a caller
# must not be able to disable project/Claude config isolation or point the
# product config at an attacker-controlled directory.
HOME=/tmp/home
XDG_CONFIG_HOME=/tmp/home/.config
XDG_DATA_HOME=/tmp/home/.local/share
XDG_CACHE_HOME=/tmp/home/.cache
XDG_STATE_HOME=/tmp/home/.local/state
OPENCODE_CONFIG_DIR=/opt/reviewer/config
OPENCODE_DISABLE_PROJECT_CONFIG=1
OPENCODE_DISABLE_CLAUDE_CODE=1
OPENCODE_DISABLE_FREE_MODELS=1
OPENCODE_DB=/tmp/opencode/opencode.db

export HOME
export XDG_CONFIG_HOME
export XDG_DATA_HOME
export XDG_CACHE_HOME
export XDG_STATE_HOME
export OPENCODE_CONFIG_DIR
export OPENCODE_DISABLE_PROJECT_CONFIG
export OPENCODE_DISABLE_CLAUDE_CODE
export OPENCODE_DISABLE_FREE_MODELS
export OPENCODE_DB

# TLS trust for an internal CA (D-111): NODE_EXTRA_CA_CERTS and SSL_CERT_FILE
# are injected by the runner. They are never assigned here — only re-exported
# when already set — so a configured CA bundle survives this isolation reset
# and an unset value keeps the public roots of the image.
if [ -n "${NODE_EXTRA_CA_CERTS:-}" ]; then
    export NODE_EXTRA_CA_CERTS
fi
if [ -n "${SSL_CERT_FILE:-}" ]; then
    export SSL_CERT_FILE
fi

# The provider contract (D-163). Any OpenAI-compatible endpoint is addressed by
# base URL + key, and the model reference is built from name/model. The B
# entrypoint calls this after sourcing this file; keeping it a function means
# sourcing b-env.sh alone (tests, probes) does not require provider values.
# Values are never echoed: only the variable names appear in the error.
b_require_provider_env() {
    for name in PROVIDER_NAME PROVIDER_MODEL PROVIDER_BASE_URL PROVIDER_API_KEY; do
        eval "value=\${$name:-}"
        if [ -z "$value" ]; then
            echo "refusing to start B: $name is required in B" >&2
            return 1
        fi
    done
    return 0
}
