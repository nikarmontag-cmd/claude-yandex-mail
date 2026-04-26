#!/usr/bin/env bash
# build-plugin.sh — package the configured plugin for Claude Cowork
#
# Run AFTER scripts/setup.sh has been completed. Creates a .plugin
# archive ready to drag into Cowork. Excludes venv (Cowork must run
# its own copy on the target machine), .git, and OS junk.

set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-/tmp}"
NAME="claude-yandex-mail"
ARCHIVE="${OUT_DIR%/}/${NAME}.plugin"

if [ ! -f "$PLUGIN_DIR/server/.env" ]; then
    echo "⚠  server/.env not found — run scripts/setup.sh first."
    exit 1
fi

if [ ! -f "$PLUGIN_DIR/server/venv/bin/python" ]; then
    echo "⚠  server/venv missing — run scripts/setup.sh first."
    exit 1
fi

cd "$PLUGIN_DIR"
rm -f "$ARCHIVE"
zip -r "$ARCHIVE" . \
    -x 'server/venv/*' \
    -x '.git/*' \
    -x '.github/*' \
    -x 'scripts/build-plugin.sh' \
    -x '*.DS_Store' \
    -x '*.plugin' \
    -x '__pycache__/*' \
    -x 'server/__pycache__/*' \
    > /dev/null

echo "✓ Built: $ARCHIVE"
echo ""
echo "Установка:"
echo "  • Claude Code:  claude plugin add \"$PLUGIN_DIR\""
echo "  • Cowork:       перетащи $ARCHIVE в окно приложения"
echo ""
echo "⚠  Важно: на целевой машине нужен Python 3.10+, и плагин ожидает"
echo "    что server/venv будет создан там же. Если ты пересылаешь .plugin"
echo "    на другую машину — получатель должен запустить scripts/setup.sh"
echo "    перед использованием (venv не входит в архив)."
