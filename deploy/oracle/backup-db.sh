#!/bin/bash
# 活動記録マップのデータベースをバックアップする。
#   - mysqldump を gzip 圧縮して backups/ に日付付きで保存
#   - メールで送る用に、あいさつ回りの名簿（visit_*）を除いたものも作る（send-backup.py が送る）
#   - KEEP_DAYS 日より古いバックアップを削除
# パスワードは MySQL コンテナ内の環境変数を使うため、このスクリプトには書かない。
#
# 使い方:  ./backup-db.sh [保存先フォルダ]   （省略時はこのスクリプトと同じ場所の backups/）
# cron 例: 30 2 * * * /home/ubuntu/fastapi_nginx_project/deploy/oracle/backup-db.sh
set -euo pipefail

MYSQL_CONTAINER="team_activity_mysql"
KEEP_DAYS=14
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKUP_DIR="${1:-$SCRIPT_DIR/backups}"
LOG="$BACKUP_DIR/backup.log"

mkdir -p "$BACKUP_DIR"
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

FILE="$BACKUP_DIR/activity_$(date '+%Y%m%d_%H%M%S').sql.gz"
TMP="$FILE.tmp"

# 途中で失敗した書きかけファイルを残さない
trap 'rm -f "$TMP"' EXIT

if ! docker exec "$MYSQL_CONTAINER" sh -c \
    'exec mysqldump --single-transaction --no-tablespaces -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE"' \
    2>>"$LOG" | gzip > "$TMP"; then
    log "ERROR: mysqldump に失敗しました"
    exit 1
fi

# 壊れた・中身のないバックアップを成功扱いにしない
# （grep -q だと途中で読むのをやめて gunzip が中断扱いになるため、-c で最後まで読む）
if ! gzip -t "$TMP" 2>>"$LOG" || ! gunzip -c "$TMP" | grep -c "CREATE TABLE" >/dev/null; then
    log "ERROR: バックアップの内容を確認できませんでした"
    exit 1
fi

mv "$TMP" "$FILE"
log "バックアップ完了: $(basename "$FILE") ($(du -h "$FILE" | cut -f1))"

# メールで送る用（支援者の名簿は、暗号化してあってもサーバーの外に出さない）
MAIL_FILE="$BACKUP_DIR/mail_$(basename "$FILE" .sql.gz | sed 's/^activity_//').sql.gz"
MAIL_TMP="$MAIL_FILE.tmp"
trap 'rm -f "$TMP" "$MAIL_TMP"' EXIT
if docker exec "$MYSQL_CONTAINER" sh -c \
    'exec mysqldump --single-transaction --no-tablespaces -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" \
       --ignore-table="$MYSQL_DATABASE.visit_lists" --ignore-table="$MYSQL_DATABASE.visit_people" \
       --ignore-table="$MYSQL_DATABASE.visit_routes" "$MYSQL_DATABASE"' \
    2>>"$LOG" | gzip > "$MAIL_TMP" && gzip -t "$MAIL_TMP" && ! gunzip -c "$MAIL_TMP" | grep -q "CREATE TABLE \`visit_"; then
    mv "$MAIL_TMP" "$MAIL_FILE"
    log "メール用（名簿を除く）: $(basename "$MAIL_FILE")"
else
    log "ERROR: メール用のバックアップを作れませんでした"
fi

find "$BACKUP_DIR" \( -name 'activity_*.sql.gz' -o -name 'mail_*.sql.gz' \) -mtime +"$KEEP_DAYS" -delete
