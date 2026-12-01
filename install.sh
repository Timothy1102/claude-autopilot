#!/usr/bin/env bash
# Installs the autopilot CLI and the /autopilot-* skills for every repo on this machine.
set -euo pipefail
KIT="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
SKILLS_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills"

mkdir -p "$BIN_DIR" "$SKILLS_DIR"
chmod +x "$KIT/autopilot.py"
ln -sf "$KIT/autopilot.py" "$BIN_DIR/autopilot"
skills=()
for dir in "$KIT"/skills/*/; do
  name="$(basename "$dir")"
  rm -rf "${SKILLS_DIR:?}/$name"
  cp -R "${dir%/}" "$SKILLS_DIR/$name"
  skills+=("/$name")
done

echo "Installed:"
echo "  CLI    -> $BIN_DIR/autopilot $("$KIT/autopilot.py" --version | cut -d' ' -f2) (make sure $BIN_DIR is on your PATH)"
echo "  Skills -> $SKILLS_DIR (use ${skills[*]} in Claude Code)"
command -v claude >/dev/null && echo "  claude $(claude --version)" || echo "  warning: 'claude' not found on PATH"
if command -v herdr >/dev/null; then
  echo "  herdr  $(herdr --version)"
else
  echo "  note: herdr not found. For overnight runs install it: brew install herdr (https://herdr.dev)"
fi
