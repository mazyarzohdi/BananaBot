#!/usr/bin/env bash
# =============================================================================
#  BananaBot — Bot Management Script
#  GitHub: https://github.com/mazyarzohdi/BananaBot
# =============================================================================

set -euo pipefail

# ── Force a UTF-8 locale ──────────────────────────────────────────────────────
# See install.sh for the full explanation: without this, `read` can corrupt
# multi-byte Persian/Arabic text typed at a prompt on systems with no locale
# configured, silently writing broken bytes into .env.
for _candidate_locale in C.UTF-8 en_US.UTF-8; do
    if locale -a 2>/dev/null | grep -qi "^${_candidate_locale//./\\.}$"; then
        export LANG="$_candidate_locale" LC_ALL="$_candidate_locale"
        break
    fi
done
unset _candidate_locale

# ------------------------------------------------------------
INSTALL_DIR="/opt/BananaBot"
WEBAPP_DIR="$INSTALL_DIR/webapp"
SERVICE_NAME="bananabot"
WEBAPP_SERVICE="bananabot-web"
WEBHOOK_SERVICE="bananabot-webhook"
ENV_FILE="$INSTALL_DIR/.env"
WEBAPP_ENV="$WEBAPP_DIR/.env"
DB_PATH="$INSTALL_DIR/data/bot.db"
BACKUP_DIR="$INSTALL_DIR/data/backups"
# lib/webapp_lib.sh (sourced below via load_webapp_lib) requires these two
# to already be set by its caller. install.sh always set them, but manage.sh
# never did — any function here that sources the lib (webapp_deploy,
# webapp_sync_after_code_update, webapp_sync_db_schema, ...) would abort
# immediately with "unbound variable" under `set -u`, since neither name was
# defined anywhere in this file.
WEBAPP_VENV="$WEBAPP_DIR/.venv"
LOG_FILE="/var/log/bananabot-manage.log"

# ------------------------------------------------------------
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BLUE='\033[0;34m'
BOLD='\033[1m'
NC='\033[0m'

# ------------------------------------------------------------
log()    { echo -e "${CYAN}[INFO]${NC}  $*"; }
success(){ echo -e "${GREEN}[OK]${NC}    $*"; }
warn()   { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error()  { echo -e "${RED}[ERROR]${NC} $*"; }

check_root() {
    if [[ $EUID -ne 0 ]]; then
        error "This script must be run as root."
        echo "    sudo bash manage.sh"
        exit 1
    fi
}

check_installed() {
    if [[ ! -d "$INSTALL_DIR" ]]; then
        error "BananaBot is not installed. Run install.sh first."
        exit 1
    fi
}

get_env_value() {
    local key="$1"
    grep -E "^${key}=" "$ENV_FILE" 2>/dev/null | cut -d'=' -f2- | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^["'\'']//' -e 's/["'\'']$//' || echo ""
}

set_env_value() {
    local key="$1"
    local value="$2"
    value=$(echo "$value" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^["'\'']//' -e 's/["'\'']$//')
    if grep -qE "^${key}=" "$ENV_FILE" 2>/dev/null; then
        sed -i "s|^${key}=.*|${key}=${value}|" "$ENV_FILE"
    else
        echo "${key}=${value}" >> "$ENV_FILE"
    fi
}

bot_status() {
    if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
        echo -e "  Bot Status:        ${GREEN}● Running${NC}"
    else
        echo -e "  Bot Status:        ${RED}● Stopped${NC}"
    fi
}

webapp_status_line() {
    if systemctl is-active --quiet "$WEBAPP_SERVICE" 2>/dev/null; then
        echo -e "  Web Panel Status:  ${GREEN}● Running${NC}"
    elif [[ -f "$WEBAPP_ENV" ]]; then
        echo -e "  Web Panel Status:  ${RED}● Stopped${NC}"
    else
        echo -e "  Web Panel Status:  ${YELLOW}● Not configured${NC}"
    fi
}

webhook_status_line() {
    if systemctl is-active --quiet "$WEBHOOK_SERVICE" 2>/dev/null; then
        echo -e "  Webhook Status:    ${GREEN}● Running${NC}"
    elif [[ -f "/etc/systemd/system/${WEBHOOK_SERVICE}.service" ]]; then
        echo -e "  Webhook Status:    ${RED}● Stopped${NC}"
    else
        echo -e "  Webhook Status:    ${YELLOW}● Not configured${NC}"
    fi
}

db_status_line() {
    local cur_db
    cur_db=$(get_env_value "DB_TYPE")
    cur_db="${cur_db:-sqlite}"
    if [[ "$cur_db" == "postgres" ]]; then
        echo -e "  Database Engine:   ${CYAN}🐘 PostgreSQL${NC}"
    else
        echo -e "  Database Engine:   ${CYAN}🗃️  SQLite${NC}"
    fi
}

print_header() {
    clear
    echo -e "${BOLD}${BLUE}"
    echo "  ╔══════════════════════════════════════════╗"
    echo "  ║       BananaBot — Bot Management Panel       ║"
    echo "  ╚══════════════════════════════════════════╝"
    echo -e "${NC}"
    bot_status
    webapp_status_line
    webhook_status_line
    db_status_line
    echo ""
}

# ------------------------------------------------------------
main_menu() {
    print_header
    echo -e "  ${BOLD}━━━ Bot Control ━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo "   [1] ▶  Start Bot"
    echo "   [2] ■  Stop Bot"
    echo "   [3] ↺  Restart Bot"
    echo "   [4] 📜 View Live Logs"
    echo "   [5] 📋 View Last 50 Log Lines"
    echo ""
    echo -e "  ${BOLD}━━━ Settings ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo "   [6] 🔑 Change Bot Token"
    echo "   [7] 👤 Change Admin ID"
    echo "   [8] 💳 Change Card Number"
    echo "   [9] 📢 Change Required Channel"
    echo "   [10] ⚙️  View Current Settings"
    echo ""
    echo -e "  ${BOLD}━━━ Web Panel (Telegram Mini App) ━━━━━━━━━━━━━${NC}"
    echo "   [11] ℹ️  Web Panel Status & Info"
    echo "   [12] ▶  Start Web Panel"
    echo "   [13] ■  Stop Web Panel"
    echo "   [14] ↺  Restart Web Panel"
    echo "   [15] ⚙️  Setup / Reconfigure Web Panel (domain, port, path, SSL)"
    echo ""
    echo -e "  ${BOLD}━━━ Auto-Payment Webhook (Bank SMS) ━━━━━━━━━━━${NC}"
    echo "   [16] ℹ️  Webhook Status & Info"
    echo "   [17] ↺  Restart Webhook Service"
    echo "   [18] ■  Stop Webhook Service"
    echo "   [19] 📜 View Webhook Live Logs"
    echo "   [20] 📋 View Webhook Last 50 Log Lines"
    echo ""
    echo -e "  ${BOLD}━━━ Database ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo "   [21] 💾 Backup Database"
    echo "   [22] ♻️  Restore Database from Backup"
    echo "   [23] 🩺 Check / Repair Database Schema"
    echo "   [24] 🔀 Migrate Database (SQLite <-> PostgreSQL)"
    echo ""
    echo -e "  ${BOLD}━━━ Advanced Operations ━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo "   [25] 🔄 Update Bot from GitHub"
    echo "   [26] 🔧 Update THIS Management Menu (manage.sh) from GitHub"
    echo "   [27] 🗑️  Completely Remove Bot"
    echo ""
    echo "   [0] 🚪 Exit"
    echo ""
    echo -e "  ${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -n "  Choose an option: "
}

# ------------------------------------------------------------
action_start() {
    log "Starting bot..."
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        warn "Bot is already running."
    else
        systemctl start "$SERVICE_NAME"
        sleep 1
        if systemctl is-active --quiet "$SERVICE_NAME"; then
            success "Bot started successfully. ✅"
        else
            error "Bot failed to start! Check the logs."
        fi
    fi
}

# ------------------------------------------------------------
action_stop() {
    log "Stopping bot..."
    if ! systemctl is-active --quiet "$SERVICE_NAME"; then
        warn "Bot is already stopped."
    else
        systemctl stop "$SERVICE_NAME"
        success "Bot stopped. ■"
    fi
}

# ------------------------------------------------------------
action_restart() {
    log "Restart Bot..."
    systemctl restart "$SERVICE_NAME"
    sleep 1
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        success "Bot restarted. ↺"
    else
        error "Bot failed to start after restart!"
    fi
}

# ------------------------------------------------------------
action_live_log() {
    echo -e "${YELLOW}Press Ctrl+C to exit the logs.${NC}"
    echo ""
    journalctl -u "$SERVICE_NAME" -f --no-pager
}

# ------------------------------------------------------------
action_last_logs() {
    echo ""
    journalctl -u "$SERVICE_NAME" -n 50 --no-pager
    echo ""
    read -rp "Press Enter to return..."
}

# ------------------------------------------------------------
action_change_token() {
    echo ""
    echo -e "${CYAN}Current token:${NC} $(get_env_value 'BOT_TOKEN')"
    echo ""
    echo -e "${CYAN}Enter new token (from @BotFather):${NC}"
    read -rp "  BOT_TOKEN: " NEW_TOKEN
    NEW_TOKEN="${NEW_TOKEN// /}"
    if [[ -z "$NEW_TOKEN" || "$NEW_TOKEN" == "your_bot_token_here" ]]; then
        warn "Invalid token. No changes made."
        return
    fi
    set_env_value "BOT_TOKEN" "$NEW_TOKEN"
    success "Token saved."

    # The web panel (if installed) keeps its own copy of BOT_TOKEN in
    # webapp/.env to verify Telegram Mini App initData (HMAC signed with the
    # bot token). If we don't sync it here too, the panel keeps validating
    # against the OLD token forever and Mini App auto-login breaks silently
    # with no obvious error pointing back to "you changed the token" —
    # it just looks like a generic "connection error" to the end user.
    if [[ -f "$WEBAPP_ENV" ]]; then
        if grep -qE '^BOT_TOKEN=' "$WEBAPP_ENV" 2>/dev/null; then
            sed -i "s|^BOT_TOKEN=.*|BOT_TOKEN=${NEW_TOKEN}|" "$WEBAPP_ENV"
        else
            echo "BOT_TOKEN=${NEW_TOKEN}" >> "$WEBAPP_ENV"
        fi
        success "Web panel token synced too."
        if systemctl is-active --quiet "$WEBAPP_SERVICE" 2>/dev/null; then
            log "Restarting web panel so it picks up the new token..."
            systemctl restart "$WEBAPP_SERVICE"
            sleep 1
            if systemctl is-active --quiet "$WEBAPP_SERVICE"; then
                success "Web panel restarted."
            else
                error "Web panel failed to restart. Check: journalctl -u $WEBAPP_SERVICE -n 50"
            fi
        fi
    fi

    echo -n "  Restart the bot? [y/N]: "
    read -r RESTART_CHOICE
    if [[ "$RESTART_CHOICE" =~ ^[yY]$ ]]; then
        action_restart
    fi
}

# ------------------------------------------------------------
action_change_admin() {
    echo ""
    echo -e "${CYAN}Current admin IDs:${NC} $(get_env_value 'ADMIN_IDS')"
    echo ""
    echo -e "${CYAN}Enter new admin ID(s) (comma-separated):${NC}"
    echo -e "${YELLOW}Example: 123456789 or 123456789,987654321${NC}"
    read -rp "  ADMIN_IDS: " NEW_ADMIN
    # Remove all spaces and strip any brackets the user may have typed
    NEW_ADMIN="${NEW_ADMIN// /}"
    NEW_ADMIN="${NEW_ADMIN#[}"
    NEW_ADMIN="${NEW_ADMIN%]}"
    if [[ ! "$NEW_ADMIN" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
        warn "Invalid format. Only numbers and commas are allowed."
        return
    fi
    # Wrap in brackets automatically
    NEW_ADMIN="[${NEW_ADMIN}]"
    set_env_value "ADMIN_IDS" "$NEW_ADMIN"
    success "Admin ID saved: $NEW_ADMIN"
    echo -n "  Restart the bot? [y/N]: "
    read -r RESTART_CHOICE
    if [[ "$RESTART_CHOICE" =~ ^[yY]$ ]]; then
        action_restart
    fi
}

# ------------------------------------------------------------
action_change_card() {
    echo ""
    echo -e "${CYAN}Current card number:${NC} $(get_env_value 'CARD_NUMBER')"
    echo -e "${CYAN}Current card holder:${NC} $(get_env_value 'CARD_HOLDER')"
    echo ""
    echo -e "${CYAN}New card number (Enter to skip):${NC}"
    read -rp "  CARD_NUMBER: " NEW_CARD
    NEW_CARD="${NEW_CARD// /}"
    if [[ -n "$NEW_CARD" ]]; then
        set_env_value "CARD_NUMBER" "$NEW_CARD"
        echo -e "${CYAN}New card holder:${NC}"
        read -rp "  CARD_HOLDER: " NEW_HOLDER
        set_env_value "CARD_HOLDER" "$NEW_HOLDER"
        if ! python3 -c "open('$ENV_FILE', encoding='utf-8').read()" 2>/dev/null; then
            error ".env now contains invalid UTF-8 bytes — the bot will crash on restart. Try entering the card holder name again."
        fi
        success "Card information saved."
        echo -n "  Restart the bot? [y/N]: "
        read -r RESTART_CHOICE
        if [[ "$RESTART_CHOICE" =~ ^[yY]$ ]]; then
            action_restart
        fi
    else
        warn "No changes made."
    fi
}

# ------------------------------------------------------------
action_change_channel() {
    echo ""
    echo -e "${CYAN}Current required channel:${NC} $(get_env_value 'REQUIRED_CHANNEL')"
    echo ""
    echo -e "${CYAN}New channel address (Example: @mychannel — leave blank to remove):${NC}"
    read -rp "  REQUIRED_CHANNEL: " NEW_CHANNEL
    NEW_CHANNEL="${NEW_CHANNEL// /}"
    set_env_value "REQUIRED_CHANNEL" "$NEW_CHANNEL"
    if [[ -z "$NEW_CHANNEL" ]]; then
        success "Required channel removed."
    else
        success "Required channel changed to «$NEW_CHANNEL» updated."
    fi
    echo -n "  Restart the bot? [y/N]: "
    read -r RESTART_CHOICE
    if [[ "$RESTART_CHOICE" =~ ^[yY]$ ]]; then
        action_restart
    fi
}

# ------------------------------------------------------------
action_show_config() {
    echo ""
    echo -e "${BOLD}  ═══ Settings Current ═══${NC}"
    echo ""
    # نمایش توکن با مخفی‌سازی وسط
    TOKEN=$(get_env_value 'BOT_TOKEN')
    if [[ ${#TOKEN} -gt 10 ]]; then
        MASKED_TOKEN="${TOKEN:0:6}****${TOKEN: -4}"
    else
        MASKED_TOKEN="$TOKEN"
    fi
    echo -e "  BOT_TOKEN:         ${CYAN}$MASKED_TOKEN${NC}"
    echo -e "  ADMIN_IDS:         ${CYAN}$(get_env_value 'ADMIN_IDS')${NC}"
    echo -e "  DATABASE_PATH:     ${CYAN}$(get_env_value 'DATABASE_PATH')${NC}"
    echo -e "  DEFAULT_LANG:      ${CYAN}$(get_env_value 'DEFAULT_LANG')${NC}"
    echo -e "  CARD_NUMBER:       ${CYAN}$(get_env_value 'CARD_NUMBER')${NC}"
    echo -e "  CARD_HOLDER:       ${CYAN}$(get_env_value 'CARD_HOLDER')${NC}"
    echo -e "  REQUIRED_CHANNEL:  ${CYAN}$(get_env_value 'REQUIRED_CHANNEL')${NC}"
    local cur_db
    cur_db=$(get_env_value 'DB_TYPE')
    cur_db="${cur_db:-sqlite}"
    echo -e "  DB_TYPE:           ${CYAN}${cur_db}${NC}"
    echo -e "  PANEL_URL:         ${CYAN}$(get_env_value 'PANEL_URL')${NC}"
    echo ""
    if [[ -f "$DB_PATH" ]] && command -v sqlite3 >/dev/null 2>&1; then
        local ap_enabled ap_port
        ap_enabled=$(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='auto_payment_enabled'" 2>/dev/null)
        ap_port=$(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='auto_payment_port'" 2>/dev/null)
        echo -e "  AUTO_PAYMENT:      ${CYAN}$([[ "$ap_enabled" == "1" ]] && echo enabled || echo disabled)${NC}"
        echo -e "  AUTO_PAYMENT_PORT: ${CYAN}${ap_port:-8100}${NC}"
        echo ""
    fi
    read -rp "  Press Enter to return..."
}

# ------------------------------------------------------------
action_webhook_info() {
    echo ""
    if systemctl is-active --quiet "$WEBHOOK_SERVICE" 2>/dev/null; then
        success "Webhook service is running."
    else
        warn "Webhook service is NOT running."
    fi
    if [[ -f "$DB_PATH" ]] && command -v sqlite3 >/dev/null 2>&1; then
        local ap_enabled ap_port ap_secret
        ap_enabled=$(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='auto_payment_enabled'" 2>/dev/null)
        ap_port=$(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='auto_payment_port'" 2>/dev/null)
        ap_secret=$(sqlite3 "$DB_PATH" "SELECT value FROM settings WHERE key='auto_payment_secret'" 2>/dev/null)
        echo -e "  Auto-payment enabled: ${CYAN}$([[ "$ap_enabled" == "1" ]] && echo yes || echo no)${NC}"
        echo -e "  Listening port:       ${CYAN}${ap_port:-8100}${NC}"
        echo -e "  Secret configured:    ${CYAN}$([[ -n "$ap_secret" ]] && echo yes || echo no)${NC}"
    fi
    echo ""
    echo -e "  Both the enable/disable toggle and the port are changed from inside the bot itself:"
    echo -e "  ${CYAN}Admin menu → ⚙️ Bot Settings → 🤖 Auto Payment / 🔑 Webhook Secret / 🔌 Webhook Port${NC}"
    echo -e "  Changing the port automatically restarts this service."
    echo ""
    echo -e "  Recent logs:"
    journalctl -u "$WEBHOOK_SERVICE" -n 15 --no-pager 2>/dev/null
    echo ""
    read -rp "  Press Enter to return..."
}

action_webhook_restart() {
    echo ""
    log "Restarting webhook service..."
    systemctl restart "$WEBHOOK_SERVICE"
    sleep 1
    if systemctl is-active --quiet "$WEBHOOK_SERVICE"; then
        success "Webhook service restarted."
    else
        error "Webhook service failed to restart. Check: journalctl -u $WEBHOOK_SERVICE -n 30"
    fi
}

action_webhook_stop() {
    echo ""
    if [[ ! -f "/etc/systemd/system/${WEBHOOK_SERVICE}.service" ]]; then
        warn "Webhook service is not set up yet."
        return
    fi
    if ! systemctl is-active --quiet "$WEBHOOK_SERVICE" 2>/dev/null; then
        warn "Webhook service is already stopped."
        return
    fi
    log "Stopping webhook service..."
    systemctl stop "$WEBHOOK_SERVICE"
    if ! systemctl is-active --quiet "$WEBHOOK_SERVICE" 2>/dev/null; then
        success "Webhook service stopped."
        warn "Auto-payment (bank SMS) approval will NOT work while this is stopped — deposits will need manual admin approval instead. Use option [22] to start it again."
    else
        error "Webhook service failed to stop. Check: journalctl -u $WEBHOOK_SERVICE -n 30"
    fi
}

action_webhook_live_log() {
    if [[ ! -f "/etc/systemd/system/${WEBHOOK_SERVICE}.service" ]]; then
        warn "Webhook service is not set up yet."
        return
    fi
    echo -e "${YELLOW}Press Ctrl+C to exit the logs.${NC}"
    echo ""
    journalctl -u "$WEBHOOK_SERVICE" -f --no-pager
}

action_webhook_last_logs() {
    echo ""
    if [[ ! -f "/etc/systemd/system/${WEBHOOK_SERVICE}.service" ]]; then
        warn "Webhook service is not set up yet."
        return
    fi
    journalctl -u "$WEBHOOK_SERVICE" -n 50 --no-pager
    echo ""
    read -rp "Press Enter to return..."
}

# ------------------------------------------------------------
action_update() {
    echo ""
    warn "Updating will not modify the .env file."
    echo -n "  Are you sure? [y/N]: "
    read -r CONFIRM
    if [[ ! "$CONFIRM" =~ ^[yY]$ ]]; then
        return
    fi

    # --- Stop everything that touches bot.db BEFORE changing anything ---
    # The update pulls new code (git reset --hard) and reconcile() runs
    # ALTER TABLE / CREATE TABLE against the live database. If the bot,
    # web panel, or auto-payment webhook server are still running while
    # that happens, they're issuing concurrent reads/writes against the
    # exact same WAL-mode file while its structure is being rebuilt out
    # from under them — a well-known way to corrupt SQLite. All three
    # get stopped first and restarted at the end, exactly like restore.
    local bot_was_running=0 web_was_running=0 webhook_was_running=0
    if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
        bot_was_running=1
        log "Stopping bot..."
        systemctl stop "$SERVICE_NAME"
    fi
    if systemctl is-active --quiet "$WEBAPP_SERVICE" 2>/dev/null; then
        web_was_running=1
        log "Stopping web panel..."
        systemctl stop "$WEBAPP_SERVICE"
    fi
    if systemctl is-active --quiet "$WEBHOOK_SERVICE" 2>/dev/null; then
        webhook_was_running=1
        log "Stopping auto-payment webhook service..."
        systemctl stop "$WEBHOOK_SERVICE"
    fi

    # --- Safety backup, taken with everything stopped (quiescent DB) ---
    local safety_dest=""
    local had_existing_db=0
    local cur_db_type
    cur_db_type=$(get_env_value "DB_TYPE")
    cur_db_type="${cur_db_type:-sqlite}"

    if [[ "$cur_db_type" == "postgres" ]]; then
        local safety_ts
        safety_ts=$(date +%Y%m%d_%H%M%S)
        safety_dest="$BACKUP_DIR/bot_pg_${safety_ts}_before-update.sql"
        mkdir -p "$BACKUP_DIR"
        local db_name db_user db_pass db_host db_port
        db_name=$(get_env_value "DB_NAME"); db_name="${db_name:-bananabot}"
        db_user=$(get_env_value "DB_USER"); db_user="${db_user:-bananabot}"
        db_pass=$(get_env_value "DB_PASS" | tr -d '"'\'' ')
        db_host=$(get_env_value "DB_HOST"); db_host="${db_host:-127.0.0.1}"
        db_port=$(get_env_value "DB_PORT"); db_port="${db_port:-5432}"

        if PGPASSWORD="$db_pass" pg_dump -h "$db_host" -p "$db_port" -U "$db_user" -d "$db_name" --clean --if-exists > "$safety_dest" 2>/dev/null || \
           runuser -u postgres -- pg_dump "$db_name" --clean --if-exists > "$safety_dest" 2>/dev/null; then
            success "Safety copy of PostgreSQL database saved to: $safety_dest"
            had_existing_db=1
        else
            warn "Could not take PostgreSQL safety backup before update — continuing anyway."
        fi
    elif [[ -f "$DB_PATH" ]]; then
        local safety_ts
        safety_ts=$(date +%Y%m%d_%H%M%S)
        safety_dest="$BACKUP_DIR/bot_${safety_ts}_before-update.db"
        mkdir -p "$BACKUP_DIR"
        if _sqlite_backup_file "$DB_PATH" "$safety_dest"; then
            success "Safety copy of the current database saved to: $safety_dest"
            had_existing_db=1
        else
            warn "Could not take a safety copy of the database with sqlite3 — backing up directly."
            if cp "$DB_PATH" "$safety_dest" 2>/dev/null; then
                had_existing_db=1
                success "Safety copy of the current database saved to: $safety_dest"
            else
                warn "Could not take a safety copy of the database before updating — continuing anyway."
            fi
        fi

        # Backup to /tmp as additional emergency safeguard
        cp "$DB_PATH" "/tmp/.bot.db.bananabot.bak" 2>/dev/null || true

        pre_integrity=$("$INSTALL_DIR/.venv/bin/python" -c "
import sqlite3
con = sqlite3.connect('$DB_PATH')
try:
    print(con.execute('PRAGMA integrity_check').fetchone()[0])
finally:
    con.close()
" 2>&1) || pre_integrity="check failed to run: $pre_integrity"
        if [[ "$pre_integrity" != "ok" ]]; then
            warn "Database integrity check BEFORE update reports: $pre_integrity"
            warn "This pre-dates the update — worth investigating regardless."
        fi
    fi

    log "Fetching latest version from GitHub..."
    # پشتیبان از .env
    cp "$ENV_FILE" "/tmp/.env.bananabot.bak"
    [[ -f "$WEBAPP_ENV" ]] && cp "$WEBAPP_ENV" "/tmp/.env.webapp.bak"

    git -C "$INSTALL_DIR" fetch origin >> /dev/null 2>&1
    git -C "$INSTALL_DIR" reset --hard origin/main >> /dev/null 2>&1

    # بازگرداندن .env
    cp "/tmp/.env.bananabot.bak" "$ENV_FILE"
    rm -f "/tmp/.env.bananabot.bak"
    if [[ -f "/tmp/.env.webapp.bak" ]]; then
        cp "/tmp/.env.webapp.bak" "$WEBAPP_ENV"
        rm -f "/tmp/.env.webapp.bak"
    fi

    # Sync DB_TYPE, credentials, and production DJANGO_DEBUG=0 into WEBAPP_ENV
    if [[ -f "$WEBAPP_ENV" ]]; then
        load_webapp_lib
        webapp_set_env_value "DJANGO_DEBUG" "0"
        webapp_set_env_value "DB_TYPE" "$cur_db_type"
        for key in DB_NAME DB_USER DB_PASS DB_HOST DB_PORT; do
            val=$(get_env_value "$key")
            [[ -n "$val" ]] && webapp_set_env_value "$key" "$val"
        done
    fi

    if [[ "$cur_db_type" != "postgres" ]]; then
        # بازگرداندن دیتابیس فعال از روی نسخه بک‌آپ گرفته‌شده (فقط برای SQLite)
        if [[ "$had_existing_db" -eq 1 && -n "$safety_dest" && -f "$safety_dest" ]]; then
            log "Restoring active database from pre-update backup..."
            rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
            cp "$safety_dest" "$DB_PATH"
            success "Active database restored from pre-update backup."
        elif [[ -f "/tmp/.bot.db.bananabot.bak" ]]; then
            log "Restoring active database from temporary backup..."
            rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
            cp "/tmp/.bot.db.bananabot.bak" "$DB_PATH"
            success "Active database restored from temporary backup."
        fi
        rm -f "/tmp/.bot.db.bananabot.bak"
    fi

    # به‌روزرسانی کتابخانه‌ها
    log "Updating Python libraries..."
    "$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/requirements.txt" --quiet
    log "Checking/repairing database schema..."
    if [[ "$cur_db_type" == "postgres" ]]; then
        "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/db_schema.py"
    else
        "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/db_schema.py" "$DB_PATH"
        if [[ -f "$DB_PATH" ]]; then
            post_integrity=$("$INSTALL_DIR/.venv/bin/python" -c "
import sqlite3
con = sqlite3.connect('$DB_PATH')
try:
    print(con.execute('PRAGMA integrity_check').fetchone()[0])
finally:
    con.close()
" 2>&1) || post_integrity="check failed to run: $post_integrity"
            if [[ "$post_integrity" == "ok" ]]; then
                success "Database integrity check after update: ok."
            else
                error "Database integrity check AFTER update reports: $post_integrity"
                error "If this looks wrong, restore the safety copy taken above:"
                error "  cp \"${safety_dest:-<safety file>}\" \"$DB_PATH\""
            fi
        fi
    fi

    # A code update can bring new webapp dependencies, new Django-level
    # schema (auth/session tables db_schema.py doesn't own), or new static
    # assets. Skipped entirely if the web panel was never set up.
    if [[ -f "$WEBAPP_ENV" ]]; then
        load_webapp_lib
        webapp_sync_after_code_update
    fi

    if [[ ! -f "/etc/systemd/system/${WEBHOOK_SERVICE}.service" ]]; then
        log "Setting up the auto-payment webhook service (new since your last install)..."
        cat > "/etc/systemd/system/${WEBHOOK_SERVICE}.service" << EOF
[Unit]
Description=BananaBot — Auto-Payment Webhook (bank SMS)
After=network.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${INSTALL_DIR}/.env
ExecStart=${INSTALL_DIR}/.venv/bin/python payment_webhook_server.py
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=${WEBHOOK_SERVICE}
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
        systemctl daemon-reload
        systemctl enable "$WEBHOOK_SERVICE" >> /dev/null 2>&1
        webhook_was_running=1  # brand new service — start it below along with everything else
        success "Auto-payment webhook service created (see menu option 16 for status, and AUTO_PAYMENT_SETUP.md to configure)."
    fi

    success "Update completed."

    # --- Restart whatever was running before, automatically ---
    if [[ "$bot_was_running" -eq 1 ]]; then
        log "Starting bot..."
        systemctl start "$SERVICE_NAME"
        sleep 1
        if systemctl is-active --quiet "$SERVICE_NAME"; then
            success "Bot started."
        else
            error "Bot failed to start after update. Check: journalctl -u $SERVICE_NAME -n 50"
        fi
    fi
    if [[ "$web_was_running" -eq 1 ]]; then
        log "Starting web panel..."
        systemctl start "$WEBAPP_SERVICE"
        sleep 1
        if systemctl is-active --quiet "$WEBAPP_SERVICE"; then
            success "Web panel started."
        else
            error "Web panel failed to start after update. Check: journalctl -u $WEBAPP_SERVICE -n 50"
        fi
    fi
    if [[ "$webhook_was_running" -eq 1 ]]; then
        log "Starting auto-payment webhook service..."
        systemctl start "$WEBHOOK_SERVICE"
        sleep 1
        if systemctl is-active --quiet "$WEBHOOK_SERVICE"; then
            success "Auto-payment webhook service started."
        else
            error "Webhook service failed to start after update. Check: journalctl -u $WEBHOOK_SERVICE -n 50"
        fi
    fi

    # The git reset --hard above already wrote a fresh manage.sh to disk,
    # but THIS running process is still executing the old in-memory copy
    # (bash doesn't hot-reload a script mid-run) — so any new menu options
    # or fixes wouldn't show up until the admin manually exits and re-runs
    # it. `exec` replaces this process with a fresh run of the just-updated
    # script, so the very next menu screen is already up to date.
    echo ""
    log "Reloading the management menu with the freshly-updated script..."
    sleep 1
    exec bash "$INSTALL_DIR/manage.sh"
}

# ------------------------------------------------------------
action_update_manage_script() {
    echo ""
    echo -e "  ${BOLD}This updates ONLY manage.sh (and lib/) from GitHub —${NC}"
    echo -e "  ${BOLD}the bot's code, database, and running services are not touched.${NC}"
    echo -n "  Continue? [y/N]: "
    read -r CONFIRM
    if [[ ! "$CONFIRM" =~ ^[yY]$ ]]; then
        return
    fi

    log "Fetching the latest management menu from GitHub..."
    if ! git -C "$INSTALL_DIR" fetch origin >> /dev/null 2>&1; then
        error "git fetch failed — check the server's internet connection and try again."
        return
    fi
    if ! git -C "$INSTALL_DIR" checkout origin/main -- manage.sh lib/ >> /dev/null 2>&1; then
        error "Could not check out the latest manage.sh/lib from origin/main."
        error "Your local manage.sh was NOT modified."
        return
    fi
    chmod +x "$INSTALL_DIR/manage.sh"
    success "manage.sh and lib/ updated to the latest version from GitHub."

    echo ""
    log "Reloading the management menu..."
    sleep 1
    exec bash "$INSTALL_DIR/manage.sh"
}

# ------------------------------------------------------------
action_uninstall() {
    echo ""
    echo -e "${RED}${BOLD}  ⚠️  Warning: This action cannot be undone!${NC}"
    echo -e "${RED}  ربات، configuration files and database will be removed.${NC}"
    echo ""
    echo -n "  Type 'DELETE' to confirm: "
    read -r CONFIRM_TEXT
    if [[ "$CONFIRM_TEXT" != "DELETE" ]]; then
        warn "Operation cancelled."
        return
    fi

    log "Stopping services..."
    systemctl stop "$SERVICE_NAME" 2>/dev/null || true
    systemctl disable "$SERVICE_NAME" 2>/dev/null || true
    systemctl stop "$WEBHOOK_SERVICE" 2>/dev/null || true
    systemctl disable "$WEBHOOK_SERVICE" 2>/dev/null || true
    systemctl stop "$WEBAPP_SERVICE" 2>/dev/null || true
    systemctl disable "$WEBAPP_SERVICE" 2>/dev/null || true

    log "Removing systemd service files..."
    rm -f "/etc/systemd/system/${SERVICE_NAME}.service"
    rm -f "/etc/systemd/system/${WEBHOOK_SERVICE}.service"
    rm -f "/etc/systemd/system/${WEBAPP_SERVICE}.service"
    systemctl daemon-reload

    log "Removing project files..."
    rm -rf "$INSTALL_DIR"

    success "BananaBot completely removed."
    echo ""
    exit 0
}

# ------------------------------------------------------------
# Runs a single sqlite3 ".backup" (a proper hot-backup: safe even while the
# bot has the DB open, unlike a plain file copy which could grab it
# mid-write) if the sqlite3 CLI is available, otherwise falls back to cp.
_sqlite_backup_file() {
    local src="$1" dest="$2"
    if command -v sqlite3 >/dev/null 2>&1; then
        sqlite3 "$src" ".backup '$dest'"
    else
        cp "$src" "$dest"
    fi
}

action_backup_db() {
    echo ""
    local target_type="${1:-}"
    local cur_db_type
    if [[ -n "$target_type" ]]; then
        cur_db_type="$target_type"
    else
        cur_db_type=$(get_env_value "DB_TYPE")
        cur_db_type="${cur_db_type:-sqlite}"
    fi
    mkdir -p "$BACKUP_DIR"

    local ts
    ts=$(date +%Y%m%d_%H%M%S)

    if [[ "$cur_db_type" == "postgres" ]]; then
        local dest="$BACKUP_DIR/bot_pg_${ts}.sql"
        local db_name db_user db_pass db_host db_port
        db_name=$(get_env_value "DB_NAME"); db_name="${db_name:-bananabot}"
        db_user=$(get_env_value "DB_USER"); db_user="${db_user:-bananabot}"
        db_pass=$(get_env_value "DB_PASS" | tr -d '"'\'' ')
        db_host=$(get_env_value "DB_HOST"); db_host="${db_host:-127.0.0.1}"
        db_port=$(get_env_value "DB_PORT"); db_port="${db_port:-5432}"

        log "Backing up PostgreSQL database ($db_name)..."
        if PGPASSWORD="$db_pass" pg_dump -h "$db_host" -p "$db_port" -U "$db_user" -d "$db_name" --clean --if-exists > "$dest" 2>/dev/null; then
            success "PostgreSQL backup saved: $dest ($(du -h "$dest" | cut -f1))"
        elif runuser -u postgres -- pg_dump "$db_name" --clean --if-exists > "$dest" 2>/dev/null; then
            success "PostgreSQL backup saved: $dest ($(du -h "$dest" | cut -f1))"
        else
            error "PostgreSQL backup failed."
            rm -f "$dest"
            return
        fi

        local count
        count=$(ls -1 "$BACKUP_DIR"/bot_pg_*.sql 2>/dev/null | wc -l || true)
        if [[ "$count" -gt 15 ]]; then
            ls -1t "$BACKUP_DIR"/bot_pg_*.sql 2>/dev/null | tail -n +16 | xargs -r rm -f || true
            log "Older PostgreSQL backups trimmed (keeping the 15 most recent)."
        fi
    else
        if [[ ! -f "$DB_PATH" ]]; then
            error "No database found at $DB_PATH yet."
            return
        fi
        local dest="$BACKUP_DIR/bot_${ts}.db"

        log "Backing up SQLite database..."
        if _sqlite_backup_file "$DB_PATH" "$dest"; then
            success "Backup saved: $dest ($(du -h "$dest" | cut -f1))"
        else
            error "Backup failed."
            return
        fi

        local count
        count=$(ls -1 "$BACKUP_DIR"/bot_*.db 2>/dev/null | wc -l || true)
        if [[ "$count" -gt 15 ]]; then
            ls -1t "$BACKUP_DIR"/bot_*.db 2>/dev/null | tail -n +16 | xargs -r rm -f || true
            log "Older backups trimmed (keeping the 15 most recent)."
        fi
    fi
}

action_restore_db() {
    echo ""
    mkdir -p "$BACKUP_DIR"
    local cur_db_type
    cur_db_type=$(get_env_value "DB_TYPE")
    cur_db_type="${cur_db_type:-sqlite}"

    local backups=()
    if [[ "$cur_db_type" == "postgres" ]]; then
        while IFS= read -r f; do backups+=("$f"); done < <(ls -1t "$BACKUP_DIR"/bot_pg_*.sql 2>/dev/null)
        if [[ ${#backups[@]} -eq 0 ]]; then
            warn "No PostgreSQL backups found in $BACKUP_DIR yet."
            warn "Use 'Backup Database' first or place a .sql backup in $BACKUP_DIR."
            return
        fi
    else
        while IFS= read -r f; do backups+=("$f"); done < <(ls -1t "$BACKUP_DIR"/bot_*.db 2>/dev/null)
        if [[ ${#backups[@]} -eq 0 ]]; then
            warn "No SQLite backups found in $BACKUP_DIR yet. Use 'Backup Database' first,"
            warn "or copy an older bot.db file into that folder before restoring."
            return
        fi
    fi

    echo -e "  ${BOLD}Available backups (${cur_db_type}):${NC}"
    local i=1
    for f in "${backups[@]}"; do
        echo "   [$i] $(basename "$f")  ($(du -h "$f" | cut -f1))"
        i=$((i+1))
    done
    echo ""
    echo -n "  Select a backup to restore (0 to cancel): "
    read -r SEL
    if [[ ! "$SEL" =~ ^[0-9]+$ ]] || [[ "$SEL" -lt 1 ]] || [[ "$SEL" -gt ${#backups[@]} ]]; then
        warn "Cancelled."
        return
    fi
    local chosen="${backups[$((SEL-1))]}"

    echo ""
    warn "This will REPLACE the current database with: $(basename "$chosen")"
    warn "A safety copy of the CURRENT database is taken first, just in case."
    echo -n "  Type 'RESTORE' to confirm: "
    read -r CONFIRM_TEXT
    if [[ "$CONFIRM_TEXT" != "RESTORE" ]]; then
        warn "Cancelled."
        return
    fi

    local bot_was_running=0 web_was_running=0 webhook_was_running=0
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        bot_was_running=1
        log "Stopping bot..."
        systemctl stop "$SERVICE_NAME"
    fi
    if systemctl is-active --quiet "$WEBAPP_SERVICE" 2>/dev/null; then
        web_was_running=1
        log "Stopping web panel..."
        systemctl stop "$WEBAPP_SERVICE"
    fi
    if systemctl is-active --quiet "$WEBHOOK_SERVICE" 2>/dev/null; then
        webhook_was_running=1
        log "Stopping auto-payment webhook service..."
        systemctl stop "$WEBHOOK_SERVICE"
    fi

    if [[ "$cur_db_type" == "postgres" ]]; then
        log "Taking safety backup of current PostgreSQL database..."
        action_backup_db

        log "Restoring PostgreSQL database from $(basename "$chosen")..."
        local db_name db_user db_pass db_host db_port
        db_name=$(get_env_value "DB_NAME"); db_name="${db_name:-bananabot}"
        db_user=$(get_env_value "DB_USER"); db_user="${db_user:-bananabot}"
        db_pass=$(get_env_value "DB_PASS" | tr -d '"'\'' ')
        db_host=$(get_env_value "DB_HOST"); db_host="${db_host:-127.0.0.1}"
        db_port=$(get_env_value "DB_PORT"); db_port="${db_port:-5432}"

        if PGPASSWORD="$db_pass" psql -h "$db_host" -p "$db_port" -U "$db_user" -d "$db_name" < "$chosen" >/dev/null 2>&1; then
            success "PostgreSQL database restored successfully."
        elif runuser -u postgres -- psql -d "$db_name" < "$chosen" >/dev/null 2>&1; then
            success "PostgreSQL database restored successfully."
        else
            error "PostgreSQL restore failed."
        fi

        log "Checking/repairing PostgreSQL schema and syncing sequences..."
        "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/db_schema.py"
    else
        if [[ -f "$DB_PATH" ]]; then
            local safety_ts safety_dest
            safety_ts=$(date +%Y%m%d_%H%M%S)
            safety_dest="$BACKUP_DIR/bot_${safety_ts}_before-restore.db"
            _sqlite_backup_file "$DB_PATH" "$safety_dest" \
                && log "Current database saved to: $safety_dest"
        fi

        log "Restoring $(basename "$chosen")..."
        rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
        cp "$chosen" "$DB_PATH"
        success "Database file restored."

        log "Verifying restored database integrity..."
        integrity_result=$("$INSTALL_DIR/.venv/bin/python" -c "
import sqlite3
con = sqlite3.connect('$DB_PATH')
try:
    print(con.execute('PRAGMA integrity_check').fetchone()[0])
finally:
    con.close()
" 2>&1) || integrity_result="check failed to run: $integrity_result"
        if [[ "$integrity_result" == "ok" ]]; then
            success "Integrity check passed."
        else
            error "Integrity check FAILED: $integrity_result"
        fi

        log "Checking/repairing database schema against the current code..."
        "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/db_schema.py" "$DB_PATH"
    fi

    if [[ -f "$WEBAPP_ENV" ]]; then
        load_webapp_lib
        webapp_sync_db_schema
    fi

    if [[ "$bot_was_running" -eq 1 ]]; then
        log "Starting bot..."
        systemctl start "$SERVICE_NAME"
    fi
    if [[ "$web_was_running" -eq 1 ]]; then
        log "Starting web panel..."
        systemctl start "$WEBAPP_SERVICE"
    fi
    if [[ "$webhook_was_running" -eq 1 ]]; then
        log "Starting auto-payment webhook service..."
        systemctl start "$WEBHOOK_SERVICE"
    fi
    success "Restore complete."
}

action_check_db_schema() {
    echo ""
    local cur_db_type
    cur_db_type=$(get_env_value "DB_TYPE")
    cur_db_type="${cur_db_type:-sqlite}"

    if [[ "$cur_db_type" == "postgres" ]]; then
        log "Checking PostgreSQL database schema against the current code..."
        "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/db_schema.py"
    else
        if [[ ! -f "$DB_PATH" ]]; then
            error "No database found at $DB_PATH yet."
            return
        fi
        log "Checking SQLite database schema against the current code..."
        "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/db_schema.py" "$DB_PATH"
    fi

    if [[ -f "$WEBAPP_ENV" ]]; then
        load_webapp_lib
        webapp_sync_db_schema
    fi
    success "Done. Safe to run any time — e.g. right after 'Update Bot from GitHub'."
}

# ------------------------------------------------------------
webapp_lib_loaded="no"
load_webapp_lib() {
    if [[ "$webapp_lib_loaded" != "yes" ]]; then
        # shellcheck source=/dev/null
        source "$INSTALL_DIR/lib/webapp_lib.sh"
        webapp_lib_loaded="yes"
    fi
}

action_webapp_info() {
    echo ""
    echo -e "${BOLD}  ═══ Web Panel ═══${NC}"
    echo ""
    if [[ ! -f "$WEBAPP_ENV" ]]; then
        warn "Web panel is not configured yet. Use option [15] to set it up."
        echo ""
        read -rp "  Press Enter to return..."
        return
    fi

    load_webapp_lib
    local domain port path_ cert
    domain=$(webapp_get_env_value "WEB_DOMAIN")
    port=$(webapp_get_env_value "WEB_PORT")
    path_=$(webapp_get_env_value "WEB_PATH")
    cert=$(webapp_get_env_value "SSL_CERT")
    local proto="http"
    [[ -n "$cert" && -f "$cert" ]] && proto="https"

    echo -e "  Domain:     ${CYAN}${domain}${NC}"
    echo -e "  Port:       ${CYAN}${port}${NC}"
    echo -e "  Path:       ${CYAN}${path_}${NC}"
    echo -e "  URL:        ${CYAN}${proto}://${domain}:${port}${path_}/${NC}"
    echo -e "  SSL:        ${CYAN}$([[ "$proto" == "https" ]] && echo "Enabled" || echo "Disabled")${NC}"
    echo -e "  PANEL_URL in bot .env: ${CYAN}$(get_env_value 'PANEL_URL')${NC}"
    if [[ "$proto" != "https" ]]; then
        warn "Telegram requires HTTPS for the in-chat Mini App button — it's hidden until SSL is set."
    fi
    echo ""
    if systemctl is-active --quiet "$WEBAPP_SERVICE" 2>/dev/null; then
        success "Service status: running"
    else
        error "Service status: stopped"
    fi
    echo ""
    read -rp "  Press Enter to return..."
}

action_webapp_start() {
    if [[ ! -f "$WEBAPP_ENV" ]]; then
        warn "Web panel is not configured yet. Use option [15] to set it up first."
        return
    fi
    log "Starting web panel..."
    systemctl start "$WEBAPP_SERVICE"
    sleep 1
    if systemctl is-active --quiet "$WEBAPP_SERVICE"; then
        success "Web panel started."
    else
        error "Web panel failed to start. Check: journalctl -u $WEBAPP_SERVICE -n 50"
    fi
}

action_webapp_stop() {
    if ! systemctl is-active --quiet "$WEBAPP_SERVICE" 2>/dev/null; then
        warn "Web panel is already stopped."
        return
    fi
    log "Stopping web panel..."
    systemctl stop "$WEBAPP_SERVICE"
    success "Web panel stopped."
}

action_webapp_restart() {
    if [[ ! -f "$WEBAPP_ENV" ]]; then
        warn "Web panel is not configured yet. Use option [15] to set it up first."
        return
    fi
    log "Restarting web panel..."
    systemctl restart "$WEBAPP_SERVICE"
    sleep 1
    if systemctl is-active --quiet "$WEBAPP_SERVICE"; then
        success "Web panel restarted."
    else
        error "Web panel failed to start after restart. Check: journalctl -u $WEBAPP_SERVICE -n 50"
    fi
}

action_webapp_configure() {
    load_webapp_lib
    echo ""
    echo -e "${BOLD}  ═══ Web Panel Setup / Reconfigure ═══${NC}"
    echo ""

    local cur_domain cur_port cur_path cur_cert cur_key
    cur_domain=$(webapp_get_env_value "WEB_DOMAIN")
    cur_port=$(webapp_get_env_value "WEB_PORT"); cur_port="${cur_port:-8080}"
    cur_path=$(webapp_get_env_value "WEB_PATH"); cur_path="${cur_path:-/panel}"
    cur_cert=$(webapp_get_env_value "SSL_CERT")
    cur_key=$(webapp_get_env_value "SSL_KEY")

    echo -e "${CYAN}Domain or IP for the web panel [current: ${cur_domain:-none}]:${NC}"
    read -rp "  DOMAIN: " WEB_DOMAIN
    WEB_DOMAIN="${WEB_DOMAIN// /}"
    WEB_DOMAIN="${WEB_DOMAIN:-$cur_domain}"
    if [[ -z "$WEB_DOMAIN" ]]; then
        warn "A domain/IP is required. Cancelled."
        return
    fi

    echo -e "${CYAN}Port [current: ${cur_port}]:${NC}"
    read -rp "  PORT: " WEB_PORT
    WEB_PORT="${WEB_PORT// /}"
    WEB_PORT="${WEB_PORT:-$cur_port}"

    echo -e "${CYAN}URL path [current: ${cur_path}]:${NC}"
    read -rp "  WEB_PATH: " WEB_PATH
    WEB_PATH="${WEB_PATH// /}"
    WEB_PATH="${WEB_PATH:-$cur_path}"
    [[ "${WEB_PATH:0:1}" != "/" ]] && WEB_PATH="/${WEB_PATH}"

    echo -e "${CYAN}SSL certificate path (Enter to keep current: ${cur_cert:-none}):${NC}"
    read -rp "  SSL_CERT: " SSL_CERT
    SSL_CERT="${SSL_CERT// /}"
    SSL_CERT="${SSL_CERT:-$cur_cert}"

    if [[ -n "$SSL_CERT" ]]; then
        echo -e "${CYAN}SSL private key path (Enter to keep current: ${cur_key:-none}):${NC}"
        read -rp "  SSL_KEY: " SSL_KEY
        SSL_KEY="${SSL_KEY// /}"
        SSL_KEY="${SSL_KEY:-$cur_key}"
    else
        SSL_KEY=""
    fi

    if [[ -n "$SSL_CERT" && ! -f "$SSL_CERT" ]]; then
        warn "Certificate file not found at that path — continuing without SSL for now."
        SSL_CERT=""
        SSL_KEY=""
    fi

    # webapp_deploy (from lib) needs these bot-side values too.
    BOT_TOKEN=$(get_env_value "BOT_TOKEN")
    ADMIN_IDS=$(get_env_value "ADMIN_IDS")

    echo ""
    webapp_deploy
    echo ""
    echo -n "  Restart the bot now so it picks up the new panel URL? [y/N]: "
    read -r RESTART_CHOICE
    if [[ "$RESTART_CHOICE" =~ ^[yY]$ ]]; then
        action_restart
    fi
    echo ""
    read -rp "  Press Enter to return..."
}

action_migrate_db() {
    echo ""
    echo -e "${BOLD}Database Migration (SQLite <-> PostgreSQL)${NC}"
    echo "1) SQLite to PostgreSQL (Migrate to Postgres)"
    echo "2) PostgreSQL to SQLite (Revert to SQLite)"
    echo -n "Select direction (1/2 or 0 to cancel): "
    read -r DIR_CHOICE
    
    local direction=""
    local old_type=""
    local new_type=""
    if [[ "$DIR_CHOICE" == "1" ]]; then
        direction="sqlite_to_pg"
        old_type="sqlite"
        new_type="postgres"
    elif [[ "$DIR_CHOICE" == "2" ]]; then
        direction="pg_to_sqlite"
        old_type="postgres"
        new_type="sqlite"
    else
        echo "Cancelled."
        return
    fi
    
    # Send a backup to the admin on Telegram before migration
    action_backup_db "$old_type"
    local latest_backup=""
    local backup_caption=""
    if [[ "$old_type" == "sqlite" ]]; then
        latest_backup=$(ls -1t "$BACKUP_DIR"/bot_*.db 2>/dev/null | head -n 1 || true)
        backup_caption="Backup before migration to Postgres (SQLite)"
    else
        latest_backup=$(ls -1t "$BACKUP_DIR"/bot_pg_*.sql 2>/dev/null | head -n 1 || true)
        backup_caption="Backup before migration to SQLite (PostgreSQL)"
    fi
    if [[ -n "$latest_backup" && -f "$latest_backup" ]]; then
        log "Sending backup to Telegram admin..."
        local token
        token=$(get_env_value "BOT_TOKEN")
        local admin_ids
        admin_ids=$(get_env_value "ADMIN_IDS" | tr -d '[]' | cut -d',' -f1)
        
        if [[ -n "$token" && -n "$admin_ids" ]]; then
            curl -s -F chat_id="$admin_ids" -F document=@"$latest_backup" -F caption="$backup_caption" "https://api.telegram.org/bot${token}/sendDocument" > /dev/null || true
            success "Backup sent to Telegram."
        else
            warn "Could not send backup: Token or Admin ID missing."
        fi
    fi
    
    # If migrating to Postgres, configure, grant permissions, and test auth
    local current_db_type
    current_db_type=$(get_env_value "DB_TYPE")
    current_db_type="${current_db_type:-sqlite}"

    local db_pass db_user db_name db_host db_port
    db_pass=$(get_env_value "DB_PASS" | tr -d '"'\'' ')
    db_user=$(get_env_value "DB_USER"); db_user="${db_user:-bananabot}"
    db_name=$(get_env_value "DB_NAME"); db_name="${db_name:-bananabot}"
    db_host=$(get_env_value "DB_HOST"); db_host="${db_host:-127.0.0.1}"
    db_port=$(get_env_value "DB_PORT"); db_port="${db_port:-5432}"
    
    if [[ "$new_type" == "postgres" ]]; then
        log "Setting up and verifying PostgreSQL..."
        for pg_bin in /usr/pgsql-*/bin; do
            if [[ -d "$pg_bin" ]]; then
                export PATH="$pg_bin:$PATH"
                break
            fi
        done
        
        if ! command -v psql &>/dev/null; then
            log "Installing PostgreSQL server and client..."
            if command -v apt-get &>/dev/null; then
                apt-get update -qq && apt-get install -y -qq postgresql postgresql-contrib
            else
                yum install -y postgresql-server postgresql-contrib
            fi
        fi
        
        if command -v systemctl &>/dev/null; then
            if ! systemctl is-active --quiet postgresql; then
                if command -v postgresql-setup &>/dev/null; then
                    postgresql-setup initdb >> "$LOG_FILE" 2>&1 || true
                fi
                systemctl enable postgresql >> "$LOG_FILE" 2>&1 || true
                systemctl start postgresql >> "$LOG_FILE" 2>&1 || true
                sleep 2
            fi
        fi
        
        run_pg_cmd() {
            local sql="$1"
            local db="${2:-postgres}"
            if command -v runuser &>/dev/null; then
                runuser -u postgres -- psql -d "$db" -c "$sql"
            elif command -v sudo &>/dev/null; then
                sudo -u postgres psql -d "$db" -c "$sql"
            elif command -v su &>/dev/null; then
                su - postgres -c "psql -d '$db' -c \"$sql\""
            else
                psql -U postgres -d "$db" -c "$sql"
            fi
        }
        
        local db_pass
        db_pass=$(get_env_value "DB_PASS" | tr -d '"'\'' ')
        if [[ -z "$db_pass" ]]; then
            db_pass=$(openssl rand -hex 16)
        fi
        
        log "Configuring PostgreSQL user and database..."
        run_pg_cmd "DO \$\$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'bananabot') THEN
        CREATE ROLE bananabot WITH LOGIN PASSWORD '$db_pass';
    ELSE
        ALTER ROLE bananabot WITH LOGIN PASSWORD '$db_pass';
    END IF;
END
\$\$;" >> "$LOG_FILE" 2>&1 || {
            run_pg_cmd "CREATE USER bananabot WITH PASSWORD '$db_pass';" >> "$LOG_FILE" 2>&1 || true
            run_pg_cmd "ALTER USER bananabot WITH PASSWORD '$db_pass';" >> "$LOG_FILE" 2>&1 || true
        }
        
        if ! run_pg_cmd "SELECT 1 FROM pg_database WHERE datname = 'bananabot';" 2>/dev/null | grep -q 1; then
            run_pg_cmd "CREATE DATABASE bananabot OWNER bananabot;" >> "$LOG_FILE" 2>&1 || true
        fi
        
        run_pg_cmd "ALTER DATABASE bananabot OWNER TO bananabot;" >> "$LOG_FILE" 2>&1 || true
        run_pg_cmd "GRANT ALL PRIVILEGES ON DATABASE bananabot TO bananabot;" >> "$LOG_FILE" 2>&1 || true
        run_pg_cmd "ALTER SCHEMA public OWNER TO bananabot;" "bananabot" >> "$LOG_FILE" 2>&1 || true
        run_pg_cmd "GRANT ALL ON SCHEMA public TO bananabot;" "bananabot" >> "$LOG_FILE" 2>&1 || true
        
        # Ensure pg_hba.conf allows local password auth
        local hba_file
        hba_file=$(run_pg_cmd "SHOW hba_file;" 2>/dev/null | grep -E "^/.*pg_hba.conf" | tr -d ' ' || echo "")
        if [[ -n "$hba_file" && -f "$hba_file" ]]; then
            if ! grep -qE "host\s+all\s+bananabot\s+127\.0\.0\.1/32\s+(md5|scram-sha-256|trust)" "$hba_file"; then
                log "Configuring $hba_file for password authentication..."
                sed -i '1ihost    all             bananabot       127.0.0.1/32            md5' "$hba_file"
                sed -i '1ihost    all             bananabot       ::1/128                 md5' "$hba_file"
                systemctl reload postgresql >> "$LOG_FILE" 2>&1 || systemctl restart postgresql >> "$LOG_FILE" 2>&1 || true
            fi
        fi
        
        # Pre-flight authentication test
        log "Verifying PostgreSQL authentication..."
        export PGPASSWORD="$db_pass"
        local pg_check
        if ! pg_check=$(psql -h 127.0.0.1 -U bananabot -d bananabot -c "SELECT 1;" 2>&1); then
            error "PostgreSQL authentication check failed!"
            echo -e "${RED}$pg_check${NC}"
            echo -e "Details logged in $LOG_FILE"
            return 1
        fi
        success "PostgreSQL authentication verified successfully!"
    fi
        
    log "Stopping bot services to prevent data corruption during migration..."
    systemctl stop "$SERVICE_NAME" 2>/dev/null || true
    systemctl stop "$WEBAPP_SERVICE" 2>/dev/null || true
    systemctl stop "$WEBHOOK_SERVICE" 2>/dev/null || true
    
    log "Running migration script ($direction)..."
    if "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/database/migrate_db.py" --direction "$direction"; then
        if [[ "$new_type" == "postgres" ]]; then
            set_env_value "DB_TYPE" "postgres"
            set_env_value "DB_NAME" "bananabot"
            set_env_value "DB_USER" "bananabot"
            set_env_value "DB_PASS" "$db_pass"
            set_env_value "DB_HOST" "127.0.0.1"
            set_env_value "DB_PORT" "5432"

            if [[ -f "$WEBAPP_ENV" ]]; then
                load_webapp_lib
                webapp_set_env_value "DB_TYPE" "postgres"
                webapp_set_env_value "DB_NAME" "bananabot"
                webapp_set_env_value "DB_USER" "bananabot"
                webapp_set_env_value "DB_PASS" "$db_pass"
                webapp_set_env_value "DB_HOST" "127.0.0.1"
                webapp_set_env_value "DB_PORT" "5432"
            fi
        else
            set_env_value "DB_TYPE" "sqlite"
            if [[ -f "$WEBAPP_ENV" ]]; then
                load_webapp_lib
                webapp_set_env_value "DB_TYPE" "sqlite"
            fi
        fi
        success "Migration completed successfully!"
        action_restart
        action_webapp_restart
        systemctl restart "$WEBHOOK_SERVICE" 2>/dev/null || true
    else
        error "Migration failed! Database type remains unchanged (${current_db_type:-sqlite})."
        action_restart
        action_webapp_restart
        systemctl restart "$WEBHOOK_SERVICE" 2>/dev/null || true
    fi
}

# ------------------------------------------------------------
run() {
    check_root
    check_installed

    while true; do
        main_menu
        read -r CHOICE
        echo ""

        case "$CHOICE" in
            1)  action_start ;;
            2)  action_stop ;;
            3)  action_restart ;;
            4)  action_live_log ;;
            5)  action_last_logs ;;
            6)  action_change_token ;;
            7)  action_change_admin ;;
            8)  action_change_card ;;
            9)  action_change_channel ;;
            10) action_show_config ;;
            11) action_webapp_info ;;
            12) action_webapp_start ;;
            13) action_webapp_stop ;;
            14) action_webapp_restart ;;
            15) action_webapp_configure ;;
            16) action_webhook_info ;;
            17) action_webhook_restart ;;
            18) action_webhook_stop ;;
            19) action_webhook_live_log ;;
            20) action_webhook_last_logs ;;
            21) action_backup_db ;;
            22) action_restore_db ;;
            23) action_check_db_schema ;;
            24) action_migrate_db ;;
            25) action_update ;;
            26) action_update_manage_script ;;
            27) action_uninstall ;;
            0)  echo "Goodbye! 👋"; exit 0 ;;
            *)  warn "Invalid selection." ;;
        esac

        if [[ "$CHOICE" != "4" && "$CHOICE" != "5" && "$CHOICE" != "10" && "$CHOICE" != "11" && "$CHOICE" != "15" && "$CHOICE" != "16" && "$CHOICE" != "19" && "$CHOICE" != "20" ]]; then
            echo ""
            read -rp "  Press Enter to return to menu..."
        fi
    done
}

run "$@"
