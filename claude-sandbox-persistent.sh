#!/bin/bash

# Claude Code Sandbox Runner (Persistent Container)
# Uses a named container that persists between runs, avoiding OAuth re-auth issues.
#
# Usage: ./claude-sandbox-persistent.sh <plan-file> <legacy-project-dir> <new-repo-dir>

die()  { printf %s "${@+$@$'\n'}" 1>&2 ; exit 1 ; }
see()  ( { set -x; } 2>/dev/null ; "$@" )
have() { command -v "$1" &>/dev/null; }

# Read the NUL-terminated path so even a trailing newline cannot change it.
resolve_path() {
    IFS= read -r -d '' "$1" < <(realpath -ze -- "$2") || die "Cannot resolve path: $2"
}
resolve_path SCRIPT_DIR "${BASH_SOURCE[0]}"
SCRIPT_DIR=${SCRIPT_DIR%/*}
IMAGE_NAME="claude-sandbox"
IMAGE_TAG="latest"

usage() {
    cat <<EOF
Usage: $0 <plan-file> <legacy-project-dir> <new-repo-dir>

Arguments:
  plan-file          Path to the plan/spec file (mounted read-only)
  legacy-project-dir Path to legacy codebase to reference (mounted read-only)
  new-repo-dir       Path to new repo directory (created if absent, mounted read-write)

Authentication:
  On first run, Claude will prompt for OAuth login (opens browser / shows URL).
  Auth persists in the container between runs (no re-auth needed).

Container Management:
  Container name is derived from the new-repo-dir absolute path.
  Use 'podman rm <container-name>' to remove and force re-auth.

Example:
  $0 ./plan.md ./legacy-app ./new-app
EOF
    exit 1
}

# Check prereqs
have podman || die "missing needed prog: podman"

# Check arguments
[[ $# -ge 3 ]] || usage

resolve_path PLAN_FILE "$1"
resolve_path LEGACY_DIR "$2"
[[ -n "$3" ]] || usage

# Validate inputs
[[ -f "$PLAN_FILE" ]]    || die "Plan file not found: $PLAN_FILE"
[[ -d "$LEGACY_DIR" ]]   || die "Legacy project directory not found: $LEGACY_DIR"

# Initialize new repo dir if absent or empty
if [[ ! -d "$3" ]]; then
    echo "Creating new repo directory: $3"
    mkdir -p -- "$3" || die "Failed to create $3"
fi
resolve_path NEW_REPO_DIR "$3"

entry=$(find "$NEW_REPO_DIR" -mindepth 1 -maxdepth 1 -printf x -quit) ||
    die "Cannot list $NEW_REPO_DIR"
if [[ -z "$entry" ]]; then
    echo "Initializing empty repo directory..."
    git -C "$NEW_REPO_DIR" init || die "Failed to git init in $NEW_REPO_DIR"
fi

# Track legacy repo HEAD for detecting changes between runs
DIFFS_DIR="${NEW_REPO_DIR%/*}/.current-impl-diffs-${NEW_REPO_DIR##*/}"
mkdir -p -- "$DIFFS_DIR" || die "Cannot create $DIFFS_DIR"

# State file for tracking phase progress
STATE_FILE="${NEW_REPO_DIR%/*}/.claude-state-${NEW_REPO_DIR##*/}.json"
[[ -f "$STATE_FILE" ]] || echo '{"phase":1}' > "$STATE_FILE" || die "Cannot create $STATE_FILE"

LEGACY_HEAD_FILE="$DIFFS_DIR/legacy-head"
LEGACY_CURRENT_HEAD=$(git -C "$LEGACY_DIR" rev-parse HEAD 2>/dev/null || echo "")
if [[ -n "$LEGACY_CURRENT_HEAD" ]]; then
    if [[ -f "$LEGACY_HEAD_FILE" ]]; then
        LEGACY_PREV_HEAD=$(cat "$LEGACY_HEAD_FILE")
        if [[ "$LEGACY_PREV_HEAD" != "$LEGACY_CURRENT_HEAD" ]]; then
            DIFF_FILENAME="legacy-${LEGACY_PREV_HEAD:0:8}..${LEGACY_CURRENT_HEAD:0:8}.diff"
            DIFF_FILE="$DIFFS_DIR/$DIFF_FILENAME"
            {
                echo "# Legacy repo changes: $LEGACY_PREV_HEAD -> $LEGACY_CURRENT_HEAD"
                echo ""
                echo "## Commits"
                git -C "$LEGACY_DIR" --no-pager log --oneline "${LEGACY_PREV_HEAD}..${LEGACY_CURRENT_HEAD}" 2>/dev/null || true
                echo ""
                echo "## Diff"
                git -C "$LEGACY_DIR" --no-pager diff "${LEGACY_PREV_HEAD}..${LEGACY_CURRENT_HEAD}" 2>/dev/null || true
            } > "$DIFF_FILE"
            # Symlink with stable name for Claude to find
            ln -sf "$DIFF_FILENAME" "$DIFFS_DIR/current-impl-changes.diff"
            echo "Legacy repo changed: wrote $DIFF_FILE"
        fi
    fi
    echo "$LEGACY_CURRENT_HEAD" > "$LEGACY_HEAD_FILE"
fi

# Container name from new-repo absolute path (strip /home/<user>/, replace / with -)
CONTAINER_NAME="claude-$(echo "$NEW_REPO_DIR" | sed 's|^/home/[^/]*/||; s|/|-|g')"

cat <<EOF
=== Claude Sandbox Configuration (Persistent) ===
Plan file:      $PLAN_FILE -> /workspace/CLAUDE.md (ro)
Legacy project: $LEGACY_DIR -> /workspace/current-implementation (ro)
New repo:       $NEW_REPO_DIR -> /workspace/new-implementation-repo (rw)
Diffs dir:      $DIFFS_DIR -> /workspace/.current-impl-diffs (ro)
State file:     $STATE_FILE -> /workspace/claude-phase.json (rw)
Container:      $CONTAINER_NAME
==================================================
EOF

# Build image if needed (uses cache, fast if unchanged)
build_image() {
    echo "Building/verifying container image..."

    podman build -t "${IMAGE_NAME}:${IMAGE_TAG}" -f - "$SCRIPT_DIR" <<'DOCKERFILE' || die "Failed to build container image"
FROM node:20-slim

# Install system dependencies Claude Code commonly needs
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ripgrep \
    curl \
    jq \
    ca-certificates \
    openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Install pnpm globally
RUN corepack enable && corepack prepare pnpm@latest --activate

# Install Playwright with Chromium for browser testing
RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 \
    && npm install -g playwright && playwright install --with-deps chromium

# Firebase emulators require Java
RUN apt-get update && apt-get install -y --no-install-recommends default-jre-headless

# Firebase CLI
RUN npm install -g firebase-tools

# Create home directory for non-root user (used with --userns=keep-id)
RUN mkdir -p /home/claude && chmod 777 /home/claude

# Entrypoint script that installs/updates Claude Code on every container start
# Uses --prefix to install to user home (avoids permission issues with --userns=keep-id)
RUN printf '#!/bin/bash\necho "Installing latest claude-code..."\nnpm install -g @anthropic-ai/claude-code@latest --prefix $HOME/.local\ncd /workspace\nexec "$@"\n' > /entrypoint.sh && chmod +x /entrypoint.sh

ENV PATH="/home/claude/.local/bin:$PATH"

ENTRYPOINT ["/entrypoint.sh"]

WORKDIR /workspace

# Hook scripts for session state tracking
RUN printf '%s\n' \
  '#!/bin/sh' \
  'phase=$(jq -r ".phase" /workspace/claude-phase.json 2>/dev/null || echo 1)' \
  'echo ""' \
  'echo "═══════════════════════════════════════════════════"' \
  'echo "CURRENT STATE: Phase $phase"' \
  'echo "Re-read /workspace/CLAUDE.md section \"Phase $phase\" before proceeding."' \
  'echo "═══════════════════════════════════════════════════"' \
  > /usr/local/bin/hook-session-start && chmod +x /usr/local/bin/hook-session-start

RUN printf '%s\n' \
  '#!/bin/sh' \
  'phase=$(jq -r ".phase" /workspace/claude-phase.json 2>/dev/null || echo 1)' \
  'echo "{\"hookSpecificOutput\":{\"hookEventName\":\"PreCompact\",\"additionalContext\":\"CRITICAL: Current phase is $phase. Your full plan is in /workspace/CLAUDE.md. Re-read it before continuing.\"}}"' \
  > /usr/local/bin/hook-precompact && chmod +x /usr/local/bin/hook-precompact

# Project-level hooks config referencing the scripts
RUN mkdir -p /workspace/.claude && echo '{"hooks":{"SessionStart":[{"matcher":"","hooks":[{"type":"command","command":"/usr/local/bin/hook-session-start"}]}],"PreCompact":[{"matcher":"","hooks":[{"type":"command","command":"/usr/local/bin/hook-precompact"}]}]}}' > /workspace/.claude/settings.json

CMD ["claude", "--dangerously-skip-permissions"]
DOCKERFILE

    echo "Image ready: ${IMAGE_NAME}:${IMAGE_TAG}"
}

build_image

CONTAINER_HOME="/home/claude"

# A persistent container keeps its original mounts, even across restarts.
check_mount() {
    local actual
    actual=$(podman container inspect --format "{{range .Mounts}}{{if eq .Destination \"$1\"}}{{.Source}}/{{end}}{{end}}" "$CONTAINER_NAME") ||
        die "Cannot inspect mounts for $CONTAINER_NAME"
    [[ "$actual" == "$2/" ]] || die "Existing container $CONTAINER_NAME has a different mount for $1"
}

if podman container exists "$CONTAINER_NAME" 2>/dev/null; then
    check_mount /workspace/CLAUDE.md "$PLAN_FILE"
    check_mount /workspace/current-implementation "$LEGACY_DIR"
    check_mount /workspace/new-implementation-repo "$NEW_REPO_DIR"
    check_mount /workspace/.current-impl-diffs "$DIFFS_DIR"
    check_mount /workspace/claude-phase.json "$STATE_FILE"
    echo "Using existing container: $CONTAINER_NAME"

    # Check if it's running
    if podman ps -q -f "name=$CONTAINER_NAME" | grep -q .; then
        echo "Container is already running. Attaching..."
        see podman attach "$CONTAINER_NAME"
    else
        echo "Starting stopped container..."
        see podman start -ai "$CONTAINER_NAME"
    fi
else
    echo "Creating new container: $CONTAINER_NAME"

    see podman run \
        -it \
        --name "$CONTAINER_NAME" \
        --userns=keep-id \
        -e "HOME=${CONTAINER_HOME}" \
        -v "${PLAN_FILE}:/workspace/CLAUDE.md:ro" \
        -v "${LEGACY_DIR}:/workspace/current-implementation:ro" \
        -v "${NEW_REPO_DIR}:/workspace/new-implementation-repo:rw" \
        -v "${DIFFS_DIR}:/workspace/.current-impl-diffs:ro" \
        -v "${STATE_FILE}:/workspace/claude-phase.json:rw" \
        -w "/workspace" \
        ${IMAGE_NAME}:${IMAGE_TAG}
fi

echo ""
echo "Container: $CONTAINER_NAME"
echo "To remove: podman rm $CONTAINER_NAME"
