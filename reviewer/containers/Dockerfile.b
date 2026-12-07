# B reviewer image: official OpenCode 2.4.2, hardened for one ephemeral run.
# The multi-arch index digest was resolved from ghcr.io on 2026-12-02:
#   ghcr.io/anomalyco/opencode:2.4.2@sha256:04c029de93349712b64cc7da6c8400b9ab3e03ca068b98cfe0df11688ba51a30
# Build context: reviewer/ (same context as the C image).
FROM ghcr.io/anomalyco/opencode:2.4.2@sha256:04c029de93349712b64cc7da6c8400b9ab3e03ca068b98cfe0df11688ba51a30 AS runtime

# Nothing is written outside the tmpfs. The product config is mounted at
# runtime from reviewer/agent; no config, provider URL or key is baked in.
ENV HOME=/tmp/home \
    XDG_CONFIG_HOME=/tmp/home/.config \
    XDG_DATA_HOME=/tmp/home/.local/share \
    XDG_CACHE_HOME=/tmp/home/.cache \
    XDG_STATE_HOME=/tmp/home/.local/state \
    OPENCODE_CONFIG_DIR=/opt/reviewer/config \
    OPENCODE_DISABLE_PROJECT_CONFIG=1 \
    OPENCODE_DISABLE_CLAUDE_CODE=1 \
    OPENCODE_DISABLE_FREE_MODELS=1 \
    OPENCODE_DB=/tmp/opencode/opencode.db \
    PWD=/workspace

STOPSIGNAL SIGTERM

# The official image is Alpine and runs as root by default. Create a dedicated
# unprivileged user; B never needs root. The mount points are only anchors:
# repo/, input/ and config/ are replaced by read-only bind mounts at runtime.
RUN addgroup -S -g 10002 reviewer \
    && adduser -S -D -H -u 10002 -G reviewer reviewer \
    && mkdir -p /workspace/repo /workspace/input /opt/reviewer/config \
    && mkdir -p /tmp/home /tmp/opencode \
    && chown -R reviewer:reviewer /workspace /opt/reviewer/config /tmp/home /tmp/opencode

COPY containers/b-env.sh /usr/local/bin/b-env.sh
COPY containers/b-entrypoint.sh /usr/local/bin/reviewer-b-entrypoint.sh
RUN chmod 0555 /usr/local/bin/b-env.sh /usr/local/bin/reviewer-b-entrypoint.sh

WORKDIR /workspace
USER reviewer

# The entrypoint sources the fixed isolation env (b-env.sh), rejects C secrets
# and executes the pinned headless command. The model reference is built from
# PROVIDER_NAME/PROVIDER_MODEL at runtime (D-163), not baked in:
#   opencode run --standalone --format json --agent review-orchestrator \
#     --model "$PROVIDER_NAME/$PROVIDER_MODEL" --auto <prompt>
ENTRYPOINT ["/usr/local/bin/reviewer-b-entrypoint.sh"]
