#!/usr/bin/env bash
# claude-yandex-mail — interactive setup
#
# Creates Python venv, installs deps, prompts for Yandex credentials
# and signature configuration. Idempotent — safe to re-run.

set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVER_DIR="$PLUGIN_DIR/server"
ASSETS_DIR="$PLUGIN_DIR/assets"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
info() { printf '\033[36m→\033[0m %s\n' "$*"; }
ok()   { printf '\033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '\033[33m⚠\033[0m %s\n' "$*"; }
err()  { printf '\033[31m✗\033[0m %s\n' "$*" >&2; }

bold "════════════════════════════════════════════════"
bold "  claude-yandex-mail — Setup"
bold "════════════════════════════════════════════════"
echo ""

# ── 1. Python check ────────────────────────────────────────────────────────
if ! command -v python3 >/dev/null 2>&1; then
    err "Python 3 не найден. Установи Python 3.10+ и повтори."
    exit 1
fi
PY_VERSION=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
ok "Python $PY_VERSION найден"

# ── 2. Virtual environment ─────────────────────────────────────────────────
if [ ! -d "$SERVER_DIR/venv" ]; then
    info "Создаю venv в server/venv ..."
    python3 -m venv "$SERVER_DIR/venv"
    ok "venv создан"
else
    ok "venv уже существует"
fi

info "Устанавливаю зависимости ..."
"$SERVER_DIR/venv/bin/pip" install --upgrade pip --quiet
"$SERVER_DIR/venv/bin/pip" install -r "$SERVER_DIR/requirements.txt" --quiet
ok "Зависимости установлены"

# ── 3. Yandex credentials ──────────────────────────────────────────────────
echo ""
if [ -f "$SERVER_DIR/.env" ]; then
    warn ".env уже существует — пропускаю настройку кредов"
    warn "(удали server/.env и перезапусти, если хочешь сменить)"
else
    bold "─── Шаг 1/2: Креды Яндекса ────────────────────"
    echo ""
    echo "Нужен пароль приложения (НЕ обычный пароль аккаунта)."
    echo "Получить: https://id.yandex.ru/security/app-passwords"
    echo "(требует включённую двухфакторную аутентификацию)"
    echo ""

    read -p "  Yandex email (например you@yandex.ru): " YANDEX_EMAIL
    read -s -p "  App password (16 символов, ввод скрыт): " YANDEX_APP_PASSWORD
    echo ""

    if [ -z "$YANDEX_EMAIL" ] || [ -z "$YANDEX_APP_PASSWORD" ]; then
        err "Email или пароль пусты — прерываю"
        exit 1
    fi

    cat > "$SERVER_DIR/.env" <<EOF
YANDEX_EMAIL=$YANDEX_EMAIL
YANDEX_APP_PASSWORD=$YANDEX_APP_PASSWORD
EOF
    chmod 600 "$SERVER_DIR/.env"
    ok "Креды записаны в server/.env (chmod 600)"
fi

# ── 4. Signature ───────────────────────────────────────────────────────────
echo ""
if [ -f "$ASSETS_DIR/signature.html" ]; then
    warn "signature.html уже существует — пропускаю настройку подписи"
    warn "(удали assets/signature.html и .txt, если хочешь пересоздать)"
else
    bold "─── Шаг 2/2: Фирменная подпись ────────────────"
    echo ""
    echo "Подпись будет встраиваться в HTML-версию писем."
    echo "Поля можно оставить пустыми — пропустят строку."
    echo ""

    read -p "  Имя и фамилия: " SIG_NAME
    read -p "  Должность: " SIG_POSITION
    read -p "  Компания (с правовой формой): " SIG_COMPANY
    read -p "  Рабочий email: " SIG_EMAIL
    read -p "  Телефон (Enter — пропустить): " SIG_PHONE
    read -p "  Сайт (Enter — пропустить): " SIG_SITE
    echo ""
    read -p "  Путь к логотипу .jpg/.png (Enter — без лого): " SIG_LOGO

    # Logo
    LOGO_CELL=""
    if [ -n "$SIG_LOGO" ]; then
        if [ ! -f "$SIG_LOGO" ]; then
            warn "Файл $SIG_LOGO не найден — подпись будет без лого"
        else
            ext="${SIG_LOGO##*.}"
            cp "$SIG_LOGO" "$ASSETS_DIR/logo.${ext,,}"
            ok "Лого скопировано в assets/logo.${ext,,}"
            LOGO_CELL='<td style="padding-right: 16px; vertical-align: top;"><img src="cid:plugin-logo" alt="Logo" style="height: 56px; display: block;"></td>'
        fi
    fi

    # Phone/Site fragments
    PHONE_HTML=""
    PHONE_TXT=""
    if [ -n "$SIG_PHONE" ]; then
        PHONE_HTML=" · $SIG_PHONE"
        PHONE_TXT=" · $SIG_PHONE"
    fi
    SITE_HTML=""
    SITE_TXT=""
    if [ -n "$SIG_SITE" ]; then
        # strip protocol for display, keep https:// in href
        SITE_HREF="$SIG_SITE"
        if [[ ! "$SITE_HREF" =~ ^https?:// ]]; then
            SITE_HREF="https://$SITE_HREF"
        fi
        SITE_DISPLAY="${SIG_SITE#https://}"
        SITE_DISPLAY="${SITE_DISPLAY#http://}"
        SITE_HTML="<br><a href=\"$SITE_HREF\" style=\"color: #4188C6; text-decoration: none;\">$SITE_DISPLAY</a>"
        SITE_TXT="
$SITE_HREF"
    fi

    # Generate HTML
    sed \
        -e "s|{{LOGO_CELL}}|$LOGO_CELL|g" \
        -e "s|{{NAME}}|$SIG_NAME|g" \
        -e "s|{{POSITION}}|$SIG_POSITION|g" \
        -e "s|{{COMPANY}}|$SIG_COMPANY|g" \
        -e "s|{{EMAIL}}|$SIG_EMAIL|g" \
        -e "s|{{PHONE_HTML}}|$PHONE_HTML|g" \
        -e "s|{{SITE_HTML}}|$SITE_HTML|g" \
        "$ASSETS_DIR/signature.template.html" > "$ASSETS_DIR/signature.html"

    # Generate plain — use python for safer multiline substitution
    python3 - "$ASSETS_DIR/signature.template.txt" "$ASSETS_DIR/signature.txt" <<PYEOF
import sys, pathlib
src = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')
out = (src
    .replace('{{NAME}}', """$SIG_NAME""")
    .replace('{{POSITION}}', """$SIG_POSITION""")
    .replace('{{COMPANY}}', """$SIG_COMPANY""")
    .replace('{{EMAIL}}', """$SIG_EMAIL""")
    .replace('{{PHONE_TXT}}', """$PHONE_TXT""")
    .replace('{{SITE_TXT}}', """$SITE_TXT"""))
pathlib.Path(sys.argv[2]).write_text(out, encoding='utf-8')
PYEOF

    ok "Подпись создана: assets/signature.html и assets/signature.txt"
fi

# ── 5. Smoke test ──────────────────────────────────────────────────────────
echo ""
info "Проверяю подключение к Яндексу ..."
if "$SERVER_DIR/venv/bin/python" -c "
import asyncio, sys
sys.path.insert(0, '$SERVER_DIR')
import server
async def main():
    folders = await server.list_folders()
    print(f'  → найдено папок: {len(folders)}')
asyncio.run(main())
" 2>&1; then
    ok "IMAP-подключение работает"
else
    warn "Smoke-test не прошёл — проверь .env и доступ IMAP в настройках Яндекса"
    warn "(Все настройки → Почтовые программы → ☑ С сервера imap.yandex.ru по протоколу IMAP)"
fi

# ── 6. Done ────────────────────────────────────────────────────────────────
echo ""
bold "════════════════════════════════════════════════"
bold "  Setup готов ✓"
bold "════════════════════════════════════════════════"
echo ""
echo "Что дальше:"
echo ""
echo "  Claude Code:"
echo "    claude plugin add \"$PLUGIN_DIR\""
echo ""
echo "  Cowork (упаковать в .plugin):"
echo "    cd \"$PLUGIN_DIR\" && zip -r /tmp/claude-yandex-mail.plugin . \\"
echo "      -x 'server/venv/*' -x '.git/*' -x '*.DS_Store' -x '*.plugin'"
echo "    Затем перетащи /tmp/claude-yandex-mail.plugin в окно Cowork."
echo ""
echo "После установки — попробуй:"
echo "    «проверь почту»  →  скилл check-inbox"
echo "    «напиши письмо ...»  →  скилл compose-email"
echo "    «ответь ...»  →  скилл reply-to-email"
echo ""
