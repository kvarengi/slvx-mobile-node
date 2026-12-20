#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${SLVX_REPO_URL:-https://github.com/kvarengi/slvx-mobile-node.git}"
INSTALL_DIR="${SLVX_DIR:-$HOME/slvx-mobile-node}"
PORT="${SLVX_PORT:-8780}"

echo "=========================================="
echo "  SLVX :: Mobile Light Node Installer"
echo "=========================================="

# 1. Install python & git if missing (Android Termux / Linux)
if [ -n "${TERMUX_VERSION:-}" ] || [ -d "/data/data/com.termux" ]; then
  echo "[*] Detected Android Termux"
  if ! command -v python3 >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
    pkg update -y >/dev/null 2>&1 || true
    pkg install -y python git
  fi
  BIN_DIR="$PREFIX/bin"
else
  BIN_DIR="$HOME/.local/bin"
  mkdir -p "$BIN_DIR"
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[!] python3 is required. Please install Python 3 and re-run."
  exit 1
fi

# 2. Clone or update repository
if [ -d "$INSTALL_DIR/.git" ]; then
  echo "[*] Updating $INSTALL_DIR ..."
  git -C "$INSTALL_DIR" pull --ff-only || true
else
  echo "[*] Cloning $REPO_URL -> $INSTALL_DIR ..."
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

# 3. Create 'slvx' launcher shortcut
cat > "$BIN_DIR/slvx" <<EOF
#!/usr/bin/env bash
exec python3 "$INSTALL_DIR/slvx_node.py" --host 127.0.0.1 --port "\${SLVX_PORT:-$PORT}" "\$@"
EOF
chmod +x "$BIN_DIR/slvx"

URL="http://127.0.0.1:$PORT/"
echo ""
echo "[OK] Installed! Next time just run: slvx"
echo "[*] Starting SLVX Mobile Node at: $URL"
echo ""

# Open browser automatically on Android Termux if available
if command -v termux-open-url >/dev/null 2>&1; then
  (sleep 1.2 && termux-open-url "$URL") >/dev/null 2>&1 &
fi

exec python3 "$INSTALL_DIR/slvx_node.py" --host 127.0.0.1 --port "$PORT"
