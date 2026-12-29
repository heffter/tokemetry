#!/usr/bin/env bash
#
# One-command installer for the tokemetry collector on Linux and macOS.
#
# Installs uv (if missing) and the collector, scaffolds the config, and
# registers the platform service: a systemd user unit on Linux, a launchd agent
# on macOS. Run it from a clone of the repository, as the user who runs your AI
# tools (the collector reads that user's files).
#
# See usage() below (or --help) for options. Re-running upgrades the collector,
# applies the given options to the existing config, and restarts the service.

set -euo pipefail

readonly GIT_URL="https://github.com/heffter/tokemetry.git"
# The uv to install where there is none; the same as in deploy/Dockerfile.
readonly UV_VERSION="0.11.13"
readonly SERVICE_NAME="tokemetry-collector"
readonly PLIST_LABEL="com.tokemetry.collector"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
readonly SCRIPT_DIR REPO_ROOT
readonly VENV="${XDG_DATA_HOME:-${HOME}/.local/share}/tokemetry/collector"
readonly COLLECTOR="${VENV}/bin/${SERVICE_NAME}"
readonly EXAMPLE_CONFIG="${REPO_ROOT}/deploy/collector.example.toml"
readonly SYSTEMD_UNIT="${REPO_ROOT}/deploy/collector/systemd/tokemetry-collector.service"
readonly LAUNCHD_PLIST="${REPO_ROOT}/deploy/collector/launchd/com.tokemetry.collector.plist"

# Defaults, overridable by flags.
SERVER_URL=""
API_TOKEN=""
MACHINE_NAME=""
DEFAULT_CONFIG="${XDG_CONFIG_HOME:-${HOME}/.config}/tokemetry/collector.toml"
CONFIG_PATH="${DEFAULT_CONFIG}"
FROM_GIT=0
NO_SERVICE=0
SKIP_CHECK=0
NEW_TOKEN=0
UNINSTALL=0

log()  { printf '  %s\n' "$*"; }
info() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

usage() {
    cat <<'EOF'
Install and register the tokemetry collector (Linux and macOS).

Usage:
  deploy/collector/install.sh [options]

Options:
  --server-url URL     Server base URL, e.g. http://192.168.1.20:8787
  --token TOKEN        API bearer token. Better: leave it out and type it when
                       asked, or set TOKEMETRY_TOKEN; an option stays in the
                       shell history
  --new-token          Ask for a token although the config has one
  --machine-name NAME  Machine label in the dashboard (default: this hostname)
  --config PATH        Config file path
                       (default: ~/.config/tokemetry/collector.toml)
  --from-git           Install the collector from GitHub, not from this clone
  --no-service         Install and configure only; do not register a service
  --skip-check         Register the service although the server cannot be reached
                       now; usage is queued until it can
  --uninstall          Remove the service and the collector; keep the config and
                       the queue
  -h, --help           Show this help and exit

Before it registers the service the installer asks the server whether it accepts
the token, and stops with the reason if it does not. Re-running upgrades the
collector and changes only the settings you pass.
EOF
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --server-url)   SERVER_URL="${2:?--server-url needs a value}"; shift 2 ;;
            --token)        API_TOKEN="${2:?--token needs a value}"; shift 2 ;;
            --machine-name) MACHINE_NAME="${2:?--machine-name needs a value}"; shift 2 ;;
            --config)       CONFIG_PATH="${2:?--config needs a value}"; shift 2 ;;
            --from-git)     FROM_GIT=1; shift ;;
            --no-service)   NO_SERVICE=1; shift ;;
            --skip-check)   SKIP_CHECK=1; shift ;;
            --new-token)    NEW_TOKEN=1; shift ;;
            --uninstall)    UNINSTALL=1; shift ;;
            -h|--help)      usage; exit 0 ;;
            *)              die "unknown option: $1 (try --help)" ;;
        esac
    done
}

ensure_uv() {
    info "Ensuring uv is installed"
    if have uv; then
        log "uv already present: $(command -v uv)"
        # The lock file needs uv 0.9.17 or later; an older one cannot read it.
        uv tree --quiet --frozen --project "${REPO_ROOT}" >/dev/null 2>&1 ||
            die "this uv cannot read ${REPO_ROOT}/uv.lock. Most likely it is too old: run 'uv self update' (or update it the way you installed it) and re-run"
        return
    fi
    log "installing uv ${UV_VERSION} from https://astral.sh/uv"
    curl --proto '=https' --tlsv1.2 -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" | sh
    # The installer drops uv in ~/.local/bin; make it visible to this process.
    export PATH="${HOME}/.local/bin:${PATH}"
    have uv || die "uv installation did not put 'uv' on PATH; open a new shell and re-run"
}

install_collector() {
    info "Installing the collector"
    local source="${REPO_ROOT}" clone=""
    if [[ "${FROM_GIT}" -eq 1 ]]; then
        log "source: ${GIT_URL}"
        clone="$(mktemp -d)"
        git clone --quiet --depth 1 "${GIT_URL}" "${clone}" || die "cannot clone ${GIT_URL}"
        source="${clone}"
    else
        [[ -f "${source}/apps/collector/pyproject.toml" ]] || die "collector package not found in ${source}; run from a clone or pass --from-git"
        log "source: ${source}"
    fi
    # From the lock file: exactly the versions that were checked for known holes,
    # with their checksums verified. Our own two packages are always built anew,
    # or uv would reuse what it built from this directory before.
    UV_PROJECT_ENVIRONMENT="${VENV}" uv sync --quiet --frozen --no-dev --no-editable \
        --project "${source}" --package "${SERVICE_NAME}" \
        --reinstall-package tokemetry-collector --reinstall-package tokemetry-core
    [[ -z "${clone}" ]] || rm -rf "${clone}"
}

# Versions before this one were installed as a uv tool.
remove_old_tool() {
    if uv tool list 2>/dev/null | grep -e "^${SERVICE_NAME} " >/dev/null; then
        log "removing the copy of an earlier version"
        uv tool uninstall --quiet "${SERVICE_NAME}"
    fi
}

# Values are written into a TOML basic string.
require_plain() {
    case "$2" in
        *'"'*|*\\*|*[[:cntrl:]]*)
            die "$1 must not contain quotes, backslashes or control characters" ;;
    esac
}

ask_for_token() {
    [[ -n "${API_TOKEN}" ]] || API_TOKEN="${TOKEMETRY_TOKEN:-}"
    if [[ -z "${API_TOKEN}" && -t 0 ]] && { [[ "${NEW_TOKEN}" -eq 1 ]] || ! config_ready; }; then
        read -r -s -p "  API token for this machine (not shown): " API_TOKEN
        printf '\n'
    fi
    # Pasting often brings a space or a Windows line end along.
    API_TOKEN="${API_TOKEN//[[:space:]]/}"
}

write_config() {
    info "Writing config ${CONFIG_PATH}"
    local source="${CONFIG_PATH}" fresh=0
    if [[ ! -f "${CONFIG_PATH}" ]]; then
        source="${EXAMPLE_CONFIG}"
        fresh=1
        [[ -f "${source}" ]] || die "example config not found at ${source}; run from a clone"
        # Give a new machine a real label even when --machine-name is omitted.
        [[ -n "${MACHINE_NAME}" ]] || MACHINE_NAME="$(uname -n)"
    fi
    if [[ "${fresh}" -eq 0 && -z "${SERVER_URL}${API_TOKEN}${MACHINE_NAME}" ]]; then
        log "exists; nothing to change"
        return
    fi
    require_plain --server-url "${SERVER_URL}"
    require_plain --token "${API_TOKEN}"
    require_plain --machine-name "${MACHINE_NAME}"
    # The queue next to the config names projects and branches.
    (umask 077 && mkdir -p "$(dirname "${CONFIG_PATH}")")
    [[ "${CONFIG_PATH}" != "${DEFAULT_CONFIG}" ]] || chmod 700 "$(dirname "${CONFIG_PATH}")"
    # Rewrite the known top-level keys from the provided flags; everything else
    # in the file stays. Values pass through the environment (not awk -v) so
    # ampersands stay literal. Empty values leave the line untouched. The new
    # file is private from the start: it holds the token.
    local staged="${CONFIG_PATH}.new"
    rm -f "${staged}"
    (
        umask 077
        TKM_URL="${SERVER_URL}" TKM_TOKEN="${API_TOKEN}" TKM_NAME="${MACHINE_NAME}" \
            awk '
                BEGIN {
                    val["server_url"] = ENVIRON["TKM_URL"]
                    val["api_token"] = ENVIRON["TKM_TOKEN"]
                    val["machine_name"] = ENVIRON["TKM_NAME"]
                }
                # A missing key must go before the first table.
                function missing(   k) {
                    for (k in val) if (val[k] != "" && !seen[k]) {
                        print k " = \"" val[k] "\""
                        seen[k] = 1
                    }
                }
                /^[ \t]*\[/ && !tables { missing(); tables = 1 }
                !tables {
                    key = $0
                    sub(/[ \t]*=.*/, "", key)
                    sub(/^[ \t]*/, "", key)
                    if ((key in val) && val[key] != "" && $0 ~ /=/) {
                        print key " = \"" val[key] "\""
                        seen[key] = 1
                        next
                    }
                }
                { print }
                END { if (!tables) missing() }
            ' "${source}" > "${staged}"
    )
    mv "${staged}" "${CONFIG_PATH}"
    log "written (readable by you only)"
}

# The config is ready to run once the placeholder token has been replaced.
config_ready() {
    [[ -f "${CONFIG_PATH}" ]] || return 1
    ! grep -qE 'tkm_replace_me|tkm_change_me' "${CONFIG_PATH}"
}

register_linux() {
    info "Registering the systemd user service"
    local bin="$1" unit_dir="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
    mkdir -p "${unit_dir}"
    # Render the shipped unit with the resolved binary and config paths.
    TKM_EXEC="\"${bin}\" --config \"${CONFIG_PATH}\"" \
        awk '/^ExecStart=/ { print "ExecStart=" ENVIRON["TKM_EXEC"]; next } { print }' \
        "${SYSTEMD_UNIT}" > "${unit_dir}/tokemetry-collector.service"
    systemctl --user daemon-reload
    systemctl --user enable "${SERVICE_NAME}"
    # restart also starts it, and makes a re-run pick up the new version.
    systemctl --user restart "${SERVICE_NAME}"
    # Keep the service running when the user is logged out (best effort; may be
    # denied without privileges).
    if ! loginctl enable-linger "${USER}" 2>/dev/null; then
        warn "could not enable linger for ${USER}; the collector stops at logout unless you run: sudo loginctl enable-linger ${USER}"
    fi
    log "started; follow logs with: journalctl --user -u ${SERVICE_NAME} -f"
}

register_macos() {
    info "Registering the launchd agent"
    local bin="$1" agent="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
    mkdir -p "${HOME}/Library/LaunchAgents" "${HOME}/Library/Logs"
    # Render the shipped plist, replacing the CHANGE_ME template paths literally
    # (lrep, so no path character is treated as a regex or replacement token).
    TKM_BIN="${bin}" TKM_CFG="${CONFIG_PATH}" TKM_HOME="${HOME}" \
        awk '
            function lrep(s, from, to,   out, p) {
                out = ""
                while ((p = index(s, from)) > 0) {
                    out = out substr(s, 1, p - 1) to
                    s = substr(s, p + length(from))
                }
                return out s
            }
            BEGIN {
                bin = ENVIRON["TKM_BIN"]; cfg = ENVIRON["TKM_CFG"];
                home = ENVIRON["TKM_HOME"]
            }
            {
                line = lrep($0, "/Users/CHANGE_ME/.local/share/tokemetry/collector/bin/tokemetry-collector", bin)
                line = lrep(line, "/Users/CHANGE_ME/.config/tokemetry/collector.toml", cfg)
                line = lrep(line, "/Users/CHANGE_ME", home)
                print line
            }
        ' "${LAUNCHD_PLIST}" > "${agent}"
    # Reload: unload first (ignore "not loaded"), then load the current plist.
    launchctl unload "${agent}" 2>/dev/null || true
    launchctl load "${agent}"
    log "loaded; follow logs with: tail -f ${HOME}/Library/Logs/tokemetry-collector.log"
}

check_server() {
    local bin="$1"
    info "Asking the server whether it accepts this machine (uploads nothing)"
    if "${bin}" --config "${CONFIG_PATH}" --check; then
        return
    fi
    if [[ "${SKIP_CHECK}" -eq 1 ]]; then
        warn "the check failed; going on because of --skip-check. Usage is queued until the server accepts it"
        return
    fi
    die "the service was NOT registered. Fix the problem above and re-run with the right --server-url or token (or --skip-check to queue usage until the server is there)"
}

uninstall() {
    info "Removing the service"
    case "$1" in
        Linux)
            systemctl --user disable --now "${SERVICE_NAME}" 2>/dev/null || log "no service was registered"
            rm -f "${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user/${SERVICE_NAME}.service"
            systemctl --user daemon-reload || true
            ;;
        Darwin)
            launchctl unload "${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist" 2>/dev/null || log "no agent was loaded"
            rm -f "${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"
            ;;
    esac
    rm -rf "${VENV}"
    export PATH="${HOME}/.local/bin:${PATH}"
    ! have uv || remove_old_tool
    info "Removed. Kept: $(dirname "${CONFIG_PATH}") (config with the token, and usage that was not uploaded yet)"
}

main() {
    parse_args "$@"

    local os
    os="$(uname -s)"
    case "${os}" in
        Linux|Darwin) : ;;
        *) die "unsupported OS '${os}'; follow the manual docs under docs/deployment/" ;;
    esac
    [[ "${EUID}" -ne 0 ]] || warn "running as root: this collects root's usage. Run it as the user who runs your AI tools, without sudo"

    # The service runs in another directory.
    [[ "${CONFIG_PATH}" == /* ]] || CONFIG_PATH="${PWD}/${CONFIG_PATH}"

    if [[ "${UNINSTALL}" -eq 1 ]]; then
        uninstall "${os}"
        return
    fi

    ensure_uv
    install_collector
    local bin="${COLLECTOR}"
    log "collector: ${bin}"
    ask_for_token
    write_config

    if ! config_ready; then
        info "Config needs values before the collector can run"
        log "finish with: ${SCRIPT_DIR}/install.sh --server-url http://YOUR-SERVER:8787"
        log "(it asks for the token)"
        return
    fi

    check_server "${bin}"

    if [[ "${NO_SERVICE}" -eq 1 ]]; then
        info "Skipping service registration (--no-service)"
        return
    fi
    case "${os}" in
        Linux)  register_linux "${bin}" ;;
        Darwin) register_macos "${bin}" ;;
    esac
    remove_old_tool
    info "Done. The collector is installed and running."
}

main "$@"
