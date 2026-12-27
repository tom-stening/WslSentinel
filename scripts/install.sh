#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

APP_DIR="${HOME}/.local/share/wsl-system-guard"
INSTALL_BIN_DIR="${HOME}/.local/bin"
CONFIG_DIR="${HOME}/.config/wsl-system-guard"
STATE_DIR="${HOME}/.local/state/wsl-system-guard"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"

GUARD_BIN="${INSTALL_BIN_DIR}/wsl-system-guard"
CONFIG_PATH="${CONFIG_DIR}/config.json"
SERVICE_PATH="${SYSTEMD_USER_DIR}/wsl-system-guard.service"
SERVICE_TEMPLATE="${PROJECT_ROOT}/systemd/wsl-system-guard.service.template"

PYTHON_BIN="$(command -v python3)"
if ! "${PYTHON_BIN}" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  echo "error: Python 3.10 or later is needed, ${PYTHON_BIN} is older" >&2
  exit 1
fi

mkdir -p "${APP_DIR}" "${INSTALL_BIN_DIR}" "${CONFIG_DIR}" "${STATE_DIR}" "${SYSTEMD_USER_DIR}"

# Plain copy, no pip: the guard has no dependencies, and Ubuntu 23.04 and later
# refuse "pip install --user".
rm -rf "${APP_DIR}/wsl_system_guard"
cp -R "${PROJECT_ROOT}/src/wsl_system_guard" "${APP_DIR}/"
cat > "${APP_DIR}/run.py" <<'EOF'
from wsl_system_guard.daemon import main

raise SystemExit(main())
EOF

cat > "${GUARD_BIN}" <<EOF
#!/usr/bin/env bash
exec "${PYTHON_BIN}" "${APP_DIR}/run.py" "\$@"
EOF
chmod +x "${GUARD_BIN}"

# The guard writes ${CONFIG_PATH} with its defaults on first start.
sed \
  -e "s|{{GUARD_BIN}}|${GUARD_BIN}|g" \
  -e "s|{{CONFIG_PATH}}|${CONFIG_PATH}|g" \
  -e "s|{{STATE_DIR}}|${STATE_DIR}|g" \
  "${SERVICE_TEMPLATE}" > "${SERVICE_PATH}"

systemctl --user daemon-reload
systemctl --user enable wsl-system-guard.service
# restart, not "enable --now", which leaves an already running older version alone
systemctl --user restart wsl-system-guard.service

echo "Installed: ${GUARD_BIN}"
echo "Config: ${CONFIG_PATH}"
echo "State: ${STATE_DIR}"
echo "Service: ${SERVICE_PATH}"
