#!/bin/bash
# ============================================================
# Claude Mac 工具（企业级 / 清理 + 备份 + 导入备份还原）
# ------------------------------------------------------------
# 运行先选功能：
#   [1] 清理 Claude   彻底卸载+清登录（清理前自动备份），仅保留 projects
#   [2] 导入备份(还原) 把本工具之前备份的文件自动还原回原位置；
#                      除当前账号/登录凭证/sk 外其余全部还原（旧凭证不覆盖当前登录）
#   [0] 退出
#
# 命令行参数（可选，便于自动化）：
#   --clean | --import/--restore       指定动作（不指定则交互选择）
#   --dryrun | -n                      预演：只显示将做什么，不实际改动
#   -y | --yes                         跳过确认（自动化）
#   --nobackup                         清理时不自动备份（省磁盘但无法回滚）
#   --help | -h                        显示帮助
#
# 特性：北京时间(东八区)日志长效存储、路径安全校验、清理前自动备份(失败拒删)、
#       凭证白名单(还原时保留当前账号/sk)、去Emoji文字图标、绝不裸杀 node。
# 兼容：macOS 自带 Bash 3.2+
# ============================================================

# 注意：不使用 set -u（macOS Bash 3.2 对空数组/未定义变量处理有坑）
set -o pipefail 2>/dev/null || true

# ------------------------------------------------------------
# 自愈：确保用"真正的 bash"运行（< <() 进程替换需要非 POSIX 模式 bash）
# ------------------------------------------------------------
if [ -z "$BASH_VERSION" ] || shopt -qo posix 2>/dev/null; then
    exec bash "$0" "$@"
fi

# 颜色（仅交互式 TTY）
if [ -t 1 ]; then
    RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[1;33m'
    BLUE=$'\033[0;34m'; CYAN=$'\033[0;36m'; NC=$'\033[0m'
else
    RED=''; GREEN=''; YELLOW=''; BLUE=''; CYAN=''; NC=''
fi

# 仅适用 macOS
if [ "$(uname)" != "Darwin" ]; then
    echo "${RED}[错误] 此脚本仅适用于 macOS！${NC}"
    exit 1
fi

# HOME 必须存在且非根（防空变量误删）
if [ -z "$HOME" ] || [ "$HOME" = "/" ]; then
    echo "${RED}[致命] 环境变量 HOME 为空或为根目录，已中止。${NC}"
    exit 2
fi

# 交互终端检测
INTERACTIVE=0
if [ -t 0 ] && [ -t 1 ]; then INTERACTIVE=1; fi

# 脚本所在目录 + 日志目录
SCRIPT_DIR=$(cd "$(dirname "$0")" 2>/dev/null && pwd)
if [ -z "$SCRIPT_DIR" ]; then SCRIPT_DIR="$HOME"; fi
LOG_DIR="$SCRIPT_DIR/logs"
mkdir -p "$LOG_DIR" 2>/dev/null || LOG_DIR="$HOME"

# 北京时间（东八区）
bj_now() { TZ='Asia/Shanghai' date +"$1"; }
BJ_STAMP=$(bj_now "%Y%m%d-%H%M%S")
LOG_FILE="$LOG_DIR/claude-clean-${BJ_STAMP}.log"

# 计数器
removed_count=0
skipped_count=0
failed_count=0

# 运行参数（默认值）
ACTION=""            # clean | restore
DRYRUN=0
ASSUME_YES=0
DO_BACKUP=1
SHOW_HELP=0

# 备份状态
BACKUP_ROOT=""
BACKUP_DIR=""
BACKUP_FILES=""
BACKUP_NOTES=""
BK_INIT_OK=0
BK_KEEP_COUNT=5
bk_ok=0
bk_fail=0
bk_log_fail=0

# ------------------------------------------------------------
# 解析命令行参数
# ------------------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        --clean|clean)            ACTION="clean" ;;
        --import|import|--restore|restore) ACTION="restore" ;;
        --dryrun|-n)              DRYRUN=1 ;;
        -y|--yes)                 ASSUME_YES=1 ;;
        --nobackup|--no-backup)   DO_BACKUP=0 ;;
        --help|-h|-\?)            SHOW_HELP=1 ;;
        *) : ;;  # 忽略未知参数
    esac
    shift
done

# ------------------------------------------------------------
# 日志函数：屏幕 + 文件（追加，长效存储，重启不丢）
# ------------------------------------------------------------
log() {
    local screen="$1"; local plain="$2"
    [ -z "$plain" ] && plain="$screen"
    echo "${screen}"
    printf '[%s] %s\n' "$(bj_now "%Y-%m-%d %H:%M:%S")" "$plain" >> "$LOG_FILE" 2>/dev/null
}
rawlog() {
    printf '[%s] %s\n' "$(bj_now "%Y-%m-%d %H:%M:%S")" "$1" >> "$LOG_FILE" 2>/dev/null
}
section() {
    echo ""
    echo "${BLUE}=== $1 ===${NC}"
    rawlog ""
    rawlog "=== $1 ==="
}

# ------------------------------------------------------------
# 路径安全校验：① 以 $HOME 或 /Applications 开头 ② 相对部分含
# claude/anthropic ③ 长度 > 10。返回 0=通过 1=拒绝
# ------------------------------------------------------------
validate_path() {
    local p="$1"
    [ -z "$p" ] && return 1
    case "$p" in
        "$HOME"/*|/Applications/*) : ;;
        *) return 1 ;;
    esac
    local rel="${p#$HOME/}"
    case "$(printf '%s' "$rel" | tr 'A-Z' 'a-z')" in
        *claude*|*anthropic*) : ;;
        *) return 1 ;;
    esac
    [ "${#p}" -gt 10 ] || return 1
    return 0
}

# ============================================================
# 备份子系统（清理前自动备份，对称 Windows 版）
# ============================================================
bklog() {
    [ -n "$BACKUP_NOTES" ] || return 0
    printf '[%s] %s\n' "$(bj_now "%Y-%m-%d %H:%M:%S")" "$1" >> "$BACKUP_NOTES" 2>/dev/null || bk_log_fail=$((bk_log_fail+1))
}

# 备份单个文件/目录（绝对路径），镜像到 BACKUP_FILES 下。0=成功(或无需) 1=失败
backup_one() {
    local src="$1" dst parent
    [ "$DO_BACKUP" = "1" ] || return 0
    [ -e "$src" ] || [ -L "$src" ] || return 0   # 不存在无需备份
    [ "$BK_INIT_OK" = "1" ] || return 1
    if [ "$DRYRUN" = "1" ]; then bklog "[Dry] WILL-BACKUP -- $src"; return 0; fi
    dst="${BACKUP_FILES}${src}"
    parent="$(dirname "$dst")"
    mkdir -p "$parent" 2>/dev/null || { bklog "[ERR] FAIL-MKPARENT -- $src"; bk_fail=$((bk_fail+1)); return 1; }
    if cp -Rp "$src" "$dst" 2>/dev/null; then
        bklog "[OK] BACKUP -- $src"; bk_ok=$((bk_ok+1)); return 0
    else
        bklog "[ERR] FAIL-COPY -- $src"; bk_fail=$((bk_fail+1)); return 1
    fi
}

# 保留最近 BK_KEEP_COUNT 份备份，更旧的删除
prune_old_backups() {
    [ -n "$BACKUP_ROOT" ] || return 0
    [ -d "$BACKUP_ROOT" ] || return 0
    local total i=0 d
    total=$(ls -1d "$BACKUP_ROOT"/claude-backup-* 2>/dev/null | wc -l | tr -d ' ')
    [ "$total" -le "$BK_KEEP_COUNT" ] && return 0
    # ls -1dt 按时间倒序（新在前），跳过前 BK_KEEP_COUNT 份，其余删除
    while IFS= read -r d; do
        [ -n "$d" ] || continue
        i=$((i+1))
        if [ "$i" -gt "$BK_KEEP_COUNT" ]; then
            case "$d" in "$BACKUP_ROOT"/claude-backup-*) rm -rf "$d" 2>/dev/null ;; esac
        fi
    done < <(ls -1dt "$BACKUP_ROOT"/claude-backup-* 2>/dev/null)
}

# 初始化备份目录 + 写说明文件头。0=就绪 1=失败(已置 DO_BACKUP=0)
init_backup() {
    [ "$DO_BACKUP" = "1" ] || return 0
    BACKUP_ROOT="$SCRIPT_DIR/backups"
    BACKUP_DIR="$BACKUP_ROOT/claude-backup-$BJ_STAMP"
    [ -e "$BACKUP_DIR" ] && BACKUP_DIR="${BACKUP_DIR}-$$"
    BACKUP_FILES="$BACKUP_DIR/files"
    BACKUP_NOTES="$BACKUP_DIR/备份说明.txt"
    mkdir -p "$BACKUP_FILES" 2>/dev/null
    if [ ! -d "$BACKUP_FILES" ]; then
        log "${RED}  [警告]${NC} 备份目录创建失败，本次关闭备份: $BACKUP_DIR" "[警告] 备份目录创建失败"
        DO_BACKUP=0; BACKUP_NOTES=""; return 1
    fi
    # 写测试
    ( : > "$BACKUP_DIR/.wtest" ) 2>/dev/null
    if [ ! -f "$BACKUP_DIR/.wtest" ]; then
        log "${RED}  [警告]${NC} 备份目录不可写，本次关闭备份: $BACKUP_DIR" "[警告] 备份目录不可写"
        DO_BACKUP=0; BACKUP_NOTES=""; return 1
    fi
    rm -f "$BACKUP_DIR/.wtest" 2>/dev/null
    # 权限加固：仅本人可读写（含敏感文件副本），对称 Windows 的 icacls
    chmod 700 "$BACKUP_DIR" 2>/dev/null
    # [015] 若经 sudo 运行，把备份归属还给真实用户（$SUDO_USER）；否则备份归 root、
    #       chmod 700 后将来不用 sudo 导入时读不到自己的备份（对称 Windows [014] 的"还原读不到"）
    if [ -n "$SUDO_USER" ]; then chown -R "$SUDO_USER" "$BACKUP_DIR" 2>/dev/null; fi
    prune_old_backups
    # 说明文件头
    {
        echo "============================================================"
        echo " Claude Mac 清理脚本 - 备份说明"
        echo "============================================================"
        echo " 本次备份时间(北京时间): $(bj_now '%Y-%m-%d %H:%M:%S')"
        echo " 主机/用户             : $(hostname 2>/dev/null) / $USER"
        echo " 备份目录              : $BACKUP_DIR"
        echo " 清理日志              : $LOG_FILE"
        echo "============================================================"
        echo ""
        echo "[目录结构]"
        echo "  files/        文件/目录备份，按原绝对路径镜像（如 files/Users/你/.claude/sessions）"
        echo "  备份说明.txt  本文件（含详细备份记录与还原指引）"
        echo ""
        echo "[如何还原]"
        echo "  1. 推荐：运行本工具选 [2] 导入备份(还原)，或命令行 bash \"$0\" --import"
        echo "     （会自动把 files/ 还原回原位置，且保留你当前的账号/登录凭证/sk 不被旧备份覆盖）"
        echo "  2. 手动：cp -Rp \"files里的某路径\" \"对应的原路径\""
        echo ""
        echo "[不可还原项 - 卸载与钥匙串]"
        echo "  卸载操作（npm/brew/pnpm/yarn/bun uninstall）无法备份，只能重装恢复。"
        echo "  macOS 钥匙串(keychain)登录凭证：本工具不备份也不还原（出于安全），"
        echo "  你当前的钥匙串凭证会原样保留；如清理时删除了，需重新登录。"
        echo ""
        echo "============================================================"
        echo " 详细备份记录 (时间 -- 动作 -- 路径)"
        echo "============================================================"
    } > "$BACKUP_NOTES" 2>/dev/null
    chmod 600 "$BACKUP_NOTES" 2>/dev/null
    BK_INIT_OK=1
    log "${GREEN}  [信息]${NC} 已建立备份目录: $BACKUP_DIR" "[信息] 备份目录: $BACKUP_DIR"
    log "${GREEN}  [信息]${NC} 备份说明文件: $BACKUP_NOTES" "[信息] 备份说明: $BACKUP_NOTES"
    return 0
}

finish_backup() {
    [ "$DO_BACKUP" = "1" ] || return 0
    [ -n "$BACKUP_NOTES" ] || return 0
    {
        echo ""
        echo "============================================================"
        echo " 备份汇总"
        echo "============================================================"
        echo " 备份成功项 : $bk_ok"
        echo " 备份失败项 : $bk_fail"
        echo " 说明写失败 : $bk_log_fail  (大于0表示磁盘可能异常)"
        echo " 结束时间(北京时间): $(bj_now '%Y-%m-%d %H:%M:%S')"
        echo "============================================================"
    } >> "$BACKUP_NOTES" 2>/dev/null
}

# ------------------------------------------------------------
# 安全删除：备份(失败拒删) + 预演 + 路径校验 + 日志 + 计数
# ------------------------------------------------------------
safe_remove() {
    local target="$1"; local desc="$2"
    if [ -z "$target" ]; then
        log "${YELLOW}  [拒绝]${NC} 目标为空，拒绝删除: $desc" "[拒绝] 目标为空: $desc"
        skipped_count=$((skipped_count + 1)); return
    fi
    if ! validate_path "$target"; then
        log "${YELLOW}  [拒绝]${NC} 路径未通过安全校验，拒绝删除: $target" "[拒绝] 校验失败: $target"
        skipped_count=$((skipped_count + 1)); return
    fi
    if [ -e "$target" ] || [ -L "$target" ]; then
        # 第1步：先备份（数据优先）
        if [ "$DO_BACKUP" = "1" ]; then
            if [ "$DRYRUN" = "1" ]; then
                backup_one "$target"   # 仅记录 WILL-BACKUP
            elif ! backup_one "$target"; then
                log "${YELLOW}  [跳删]${NC} 备份失败，跳过删除以保护数据: $desc" "[跳删] 备份失败: $target"
                skipped_count=$((skipped_count + 1)); return
            fi
        fi
        # 第2步：预演只显示不删
        if [ "$DRYRUN" = "1" ]; then
            log "${CYAN}  [预演]${NC} 将删除: $desc" "[预演] 将删除: $desc | $target"
            removed_count=$((removed_count + 1)); return
        fi
        # 第3步：真实删除
        rm -rf "$target" 2>/dev/null
        if [ ! -e "$target" ] && [ ! -L "$target" ]; then
            log "${GREEN}  [OK]${NC} 已删除: $desc" "[OK] 已删除: $desc | $target"
            removed_count=$((removed_count + 1))
        else
            log "${RED}  [失败]${NC} 删除失败（可能需 sudo 或被占用）: $desc" "[失败] $desc | $target"
            failed_count=$((failed_count + 1))
        fi
    else
        skipped_count=$((skipped_count + 1))
    fi
}

# 通配删除（如 .claude.json.bak-*）
safe_remove_glob() {
    local pattern="$1"; local desc="$2"
    local f found=0
    for f in $pattern; do
        case "$f" in *'*'*) continue ;; esac
        [ -e "$f" ] || [ -L "$f" ] || continue
        found=1
        safe_remove "$f" "$desc ($f)"
    done
    [ "$found" -eq 0 ] && skipped_count=$((skipped_count + 1))
}

# ============================================================
# 还原子系统（导入备份，对称 Windows 版）
# ============================================================
RST_LOG=""
RST_RESTORED=0
RST_PRESERVED=0
RST_FAILED=0
RST_TARGET_ROOT=""   # 仅供自动化测试重定向目标根；生产环境永远为空

rlog() {
    [ -n "$RST_LOG" ] || return 0
    printf '[%s] %s\n' "$(bj_now "%Y-%m-%d %H:%M:%S")" "$1" >> "$RST_LOG" 2>/dev/null
}

# 凭证白名单：命中返回"保护根"，否则返回空。保护根存在则该文件保留(不还原)，
# 从而保住当前机器的账号/登录凭证/sk。
restore_protect_root() {
    local t="$1" d
    case "$t" in
        */.claude/.credentials.json|*/.claude.json|*/.claude.json.backup) printf '%s' "$t"; return ;;
        */.claude.json.bak-*) printf '%s' "$t"; return ;;
        */Library/Application\ Support/Claude/Local\ State) printf '%s' "$t"; return ;;
        */Library/Cookies/com.anthropic.claudefordesktop*) printf '%s' "$t"; return ;;
        */Library/HTTPStorages/com.anthropic.claudefordesktop*) printf '%s' "$t"; return ;;
    esac
    for d in \
        "Library/Application Support/Claude/Local Storage" \
        "Library/Application Support/Claude/Session Storage" \
        "Library/Application Support/Claude/IndexedDB" \
        "Library/Application Support/Claude/Network" \
        "Library/WebKit/com.anthropic.claudefordesktop"; do
        case "$t" in
            */"$d"|*/"$d"/*) printf '%s' "${t%%"/$d"*}/$d"; return ;;
        esac
    done
    printf ''
}

# 还原引擎：遍历 BACKUP_FILES 下所有文件，重建目标路径还原；凭证白名单命中且
# 目标已存在则保留现状（不还原）。
restore_run() {
    local files_root="$BACKUP_FILES" f rel target proot parent
    RST_RESTORED=0; RST_PRESERVED=0; RST_FAILED=0
    if [ ! -d "$files_root" ]; then rlog "NO files dir: $files_root"; return; fi
    while IFS= read -r f; do
        rel="${f#$files_root}"
        target="${RST_TARGET_ROOT}${rel}"
        proot="$(restore_protect_root "$target")"
        if [ -n "$proot" ] && [ -e "$proot" ]; then
            RST_PRESERVED=$((RST_PRESERVED+1)); rlog "PRESERVE(credential,keep-current) -- $target -- root=$proot"; continue
        fi
        if [ "$DRYRUN" = "1" ]; then RST_RESTORED=$((RST_RESTORED+1)); rlog "WILL-RESTORE -- $target"; continue; fi
        parent="$(dirname "$target")"
        mkdir -p "$parent" 2>/dev/null
        if cp -Rp "$f" "$target" 2>/dev/null; then
            RST_RESTORED=$((RST_RESTORED+1)); rlog "RESTORE-OK -- $target"
        else
            RST_FAILED=$((RST_FAILED+1)); rlog "RESTORE-FAIL -- $target"
        fi
    done < <(find "$files_root" -type f 2>/dev/null)
}

# ------------------------------------------------------------
# 帮助
# ------------------------------------------------------------
show_help() {
    cat <<EOF

Claude Mac 工具 用法：

  bash clean_claude_mac.sh                运行后交互选择：清理 / 导入备份 / 退出
  bash clean_claude_mac.sh --clean        清理 Claude（彻底卸载+清登录，清理前自动备份）
  bash clean_claude_mac.sh --clean --dryrun   清理预演：只显示将删什么，不真删
  bash clean_claude_mac.sh --import       导入备份(还原)：把之前备份的文件还原回原位置
  bash clean_claude_mac.sh --import --dryrun   还原预演：只显示将还原什么，不真写入
  bash clean_claude_mac.sh --clean -y     跳过确认（自动化）
  bash clean_claude_mac.sh --clean --nobackup  关闭清理前备份
  bash clean_claude_mac.sh --help         显示本帮助

导入备份(还原)：会列出 backups/ 下所有备份（最新在前，回车默认最新），还原其
  files/ 到原位置。关键：当前机器已存在的"账号/登录凭证/sk"一律保留、不被旧备份
  覆盖（.credentials.json / .claude.json / Local Storage / Session Storage /
  Network / IndexedDB / Local State / Cookies / HTTPStorages / WebKit）；
  macOS 钥匙串(keychain)凭证不备份也不还原，当前的原样保留。

始终保留：~/.claude/projects/
日志目录：$LOG_DIR
EOF
}

# ============================================================
# 横幅
# ============================================================
banner() {
    echo ""
    echo "${BLUE}============================================================${NC}"
    echo "${BLUE}        Claude Mac 工具（清理 / 备份 / 导入备份还原）${NC}"
    echo "${BLUE}============================================================${NC}"
    echo ""
    echo "  北京时间：$(bj_now '%Y-%m-%d %H:%M:%S')"
    echo "  日志目录：$LOG_DIR"
    echo ""
}

# ============================================================
# 导入备份(还原) 流程
# ============================================================
do_restore() {
    RST_LOG="$LOG_DIR/claude-restore-${BJ_STAMP}.log"
    BACKUP_ROOT="$SCRIPT_DIR/backups"
    echo ""
    echo "${BLUE}============================================================${NC}"
    echo "${BLUE}           Claude 备份导入(还原)${NC}"
    echo "${BLUE}============================================================${NC}"
    echo "  北京时间：$(bj_now '%Y-%m-%d %H:%M:%S')"
    echo "  备份根目录：$BACKUP_ROOT"
    echo "  还原日志：$RST_LOG"
    echo ""
    if [ ! -d "$BACKUP_ROOT" ]; then
        echo "${YELLOW}  [信息] 未找到备份根目录，无可还原的备份。${NC}"
        echo "         路径：$BACKUP_ROOT"
        return 0
    fi
    # 枚举备份（最新在前）
    local n=0 d k
    while IFS= read -r d; do
        [ -n "$d" ] || continue
        n=$((n+1)); eval "BK_${n}=\"\$d\""
    done < <(ls -1dt "$BACKUP_ROOT"/claude-backup-* 2>/dev/null)
    if [ "$n" -eq 0 ]; then
        echo "${YELLOW}  [信息] backups 下没有 claude-backup-* 备份，无可还原内容。${NC}"
        return 0
    fi
    echo "  可用备份(最新在最前):"
    for k in $(seq 1 "$n"); do
        eval "echo \"    [\$k] \$(basename \"\$BK_${k}\")\""
    done
    echo ""
    # 选择
    local pick=""
    if [ "$INTERACTIVE" -eq 1 ]; then
        echo "  [提示] 直接回车=选最新的 [1]；输入 0 取消。"
        printf "请输入要还原的备份编号 (1-%s, 回车=1): " "$n"
        read pick
    else
        pick=1   # 非交互默认最新
    fi
    [ -z "$pick" ] && pick=1
    if [ "$pick" = "0" ]; then echo "已取消。"; return 0; fi
    case "$pick" in
        ''|*[!0-9]*) echo "${RED}  [错误] 编号无效：$pick${NC}"; return 0 ;;
    esac
    if [ "$pick" -lt 1 ] || [ "$pick" -gt "$n" ]; then
        echo "${RED}  [错误] 编号超出范围：$pick${NC}"; return 0
    fi
    eval "RESTORE_DIR=\"\$BK_${pick}\""
    BACKUP_FILES="$RESTORE_DIR/files"
    echo ""
    echo "  已选备份：$(basename "$RESTORE_DIR")"
    echo "  完整路径：$RESTORE_DIR"
    [ "$DRYRUN" = "1" ] && echo "${CYAN}  [预演模式] 只显示将还原什么，不实际写入任何文件！${NC}"
    echo ""
    echo "  [还原规则]"
    echo "    - files/ 下文件/目录还原回原位置（覆盖同名）"
    echo "    - 凭证保护：当前已存在的 账号/登录凭证/sk 一律保留，不被旧备份覆盖"
    echo "      (.credentials.json / .claude.json / Local Storage / Session Storage /"
    echo "       Network / IndexedDB / Local State / Cookies / HTTPStorages / WebKit)"
    echo "    - macOS 钥匙串(keychain)凭证不还原，当前的原样保留"
    echo ""
    # 确认
    if [ "$ASSUME_YES" != "1" ]; then
        if [ "$INTERACTIVE" -eq 1 ]; then
            local okr=""
            printf "确认开始还原？(y/N): "
            read okr
            case "$okr" in [Yy]) : ;; *) echo "已取消。"; return 0 ;; esac
        else
            echo "${RED}[提示] 非交互环境且未加 -y，为安全起见不自动还原。${NC}"
            echo "请在终端运行：  bash \"$0\" --import   （或加 --dryrun 预演）"
            return 0
        fi
    fi
    # 还原
    rawlog ""
    rawlog "==== RESTORE START dir=$RESTORE_DIR dryrun=$DRYRUN ===="
    rlog "==== RESTORE START dir=$RESTORE_DIR dryrun=$DRYRUN ===="
    echo "  正在还原，请稍候..."
    restore_run
    rlog "==== RESTORE END restored=$RST_RESTORED preserved=$RST_PRESERVED failed=$RST_FAILED ===="
    rawlog "==== RESTORE END restored=$RST_RESTORED preserved=$RST_PRESERVED failed=$RST_FAILED ===="
    echo ""
    echo "${BLUE}============================================================${NC}"
    echo "${GREEN}  还原完成！${NC}"
    echo "${BLUE}============================================================${NC}"
    echo "    已还原文件：${GREEN}$RST_RESTORED${NC}"
    echo "    凭证保护(保留现状)：$RST_PRESERVED"
    echo "    还原失败：${RED}$RST_FAILED${NC}"
    echo "    还原日志：$RST_LOG"
    echo ""
    # [015] 兜底诊断：三项全 0 但备份 files 下确有文件 => 多半权限读不到，明确提示而非静默0
    #       （典型：清理时用过 sudo、备份归 root，导入却没用 sudo）。对称 Windows [014]。
    _rtot=$((RST_RESTORED + RST_PRESERVED + RST_FAILED))
    if [ "$_rtot" -eq 0 ] && [ -n "$(find "$BACKUP_FILES" -type f 2>/dev/null | head -n 1)" ]; then
        echo "${YELLOW}  [警告] 备份里有文件却一个都没还原，极可能是备份目录权限读不到。${NC}"
        echo "         若当初清理用过 sudo（备份归 root），请同样用 sudo 导入：sudo bash \"$0\" --import"
        rawlog "[警告] 还原0但备份非空，疑似权限读不到（建议用与清理相同身份/sudo 重试）"
    fi
    echo "${YELLOW}  [提示] 桌面端/CLI 程序本身需重装（备份只含数据，不含已卸载的程序）。${NC}"
    echo ""
}

# ============================================================
# 清理流程
# ============================================================
do_clean() {
    echo "${YELLOW}此操作将彻底清理以下内容（清理前会自动备份，可还原）：${NC}"
    echo "   - Claude 桌面端应用 + 全部缓存/配置/日志/崩溃报告"
    echo "   - Claude Code (CLI) 程序（npm/原生/homebrew/pnpm/yarn/bun 全卸）"
    echo "   - macOS 钥匙串中的登录凭证（删后需重新登录；钥匙串不备份）"
    echo "   - 浏览器 Native Messaging 集成清单 / 启动项 / 系统级残留"
    echo ""
    echo "${GREEN}将保留：${NC} ~/.claude/projects/  (你的项目历史/记忆)"
    if [ "$DO_BACKUP" = "1" ]; then
        echo "${GREEN}备份：${NC} 已开启，清理前自动备份到 $SCRIPT_DIR/backups/（钥匙串/已卸载程序除外）"
        # 备份里有登录凭证：脚本放在同步盘里时提醒一句（只提醒，不拦）
        case "$SCRIPT_DIR" in
            */Library/Mobile\ Documents/*|*/Library/CloudStorage/*|*/Dropbox|*/Dropbox/*|*/OneDrive*|*/Google\ Drive*|*/GoogleDrive*|*/Nutstore*|*/BaiduNetdisk*)
                echo "${YELLOW}[注意]${NC} 脚本所在的文件夹看起来在同步盘里，备份里有登录凭证，会被同步上去；建议把脚本拷到不同步的本机文件夹再运行。" ;;
        esac
    else
        echo "${RED}备份：${NC} 已关闭（--nobackup），删除后无法回滚！"
    fi
    [ "$DRYRUN" = "1" ] && echo "${CYAN}[预演模式] 只显示将删/将卸载什么，不实际改动！${NC}"
    echo ""

    # 确认
    if [ "$ASSUME_YES" != "1" ]; then
        if [ "$INTERACTIVE" -eq 1 ]; then
            local confirm=""
            printf "确认继续？(y/N): "
            read confirm
            case "$confirm" in [Yy]) : ;; *) echo "已取消。"; exit 0 ;; esac
        else
            echo "${RED}[提示] 非交互环境且未加 -y，为安全起见不自动执行清理。${NC}"
            echo "请在终端中运行：  bash \"$0\" --clean   （或加 --dryrun 预演）"
            exit 0
        fi
    fi

    echo ""
    log "${BLUE}开始清理...${NC}" "开始清理"
    rawlog "============================================================"
    rawlog "Claude Mac 清理脚本 运行日志"
    rawlog "开始时间(北京时间): $(bj_now '%Y-%m-%d %H:%M:%S')"
    rawlog "主机: $(hostname 2>/dev/null)   用户: $USER"
    rawlog "HOME=$HOME   DryRun=$DRYRUN   Backup=$DO_BACKUP"
    rawlog "macOS: $(sw_vers -productVersion 2>/dev/null)"
    rawlog "============================================================"

    # 初始化备份（失败且非 --nobackup 则中止，数据优先）
    if [ "$DO_BACKUP" = "1" ]; then
        section "[备份] 初始化清理前备份"
        if ! init_backup; then
            log "${RED}  [致命]${NC} 备份不可用且本次要求备份，为防不可逆误删已中止。" "[致命] 备份不可用，中止清理"
            log "         如确认无需备份，请加 --nobackup 重跑；或换一个可写目录。" ""
            exit 3
        fi
    fi

    # ========================================================
    # 1. 关闭 Claude 相关进程（不裸杀 node）
    # ========================================================
    section "[1/10] 关闭 Claude 相关进程"
    if [ "$DRYRUN" = "1" ]; then
        log "${CYAN}  [预演]${NC} 将优雅退出桌面端并结束 Claude 进程（不裸杀 node）" "[预演] 关闭进程"
    else
        log "  [信息] 优雅退出桌面端并结束 Claude 进程（绝不裸杀 node）" "[信息] 关闭进程"
        osascript -e 'tell application "Claude" to quit' >/dev/null 2>&1
        sleep 1
        SELF_PID=$$
        EXCLUDE_PIDS=" $SELF_PID "
        _p=$$
        while [ "$_p" -gt 1 ] 2>/dev/null; do
            EXCLUDE_PIDS="$EXCLUDE_PIDS $_p "
            _p=$(ps -o ppid= -p "$_p" 2>/dev/null | tr -d ' ')
            [ -z "$_p" ] && break
        done
        for pid in $(pgrep -f '/Applications/Claude.app' 2>/dev/null); do
            case "$EXCLUDE_PIDS" in *" $pid "*) continue ;; esac
            kill -TERM "$pid" 2>/dev/null
        done
        sleep 1
        for pid in $(pgrep -f '/Applications/Claude.app' 2>/dev/null); do
            case "$EXCLUDE_PIDS" in *" $pid "*) continue ;; esac
            kill -9 "$pid" 2>/dev/null
        done
        for name in claude claude.exe; do
            for pid in $(pgrep -x "$name" 2>/dev/null); do
                case "$EXCLUDE_PIDS" in *" $pid "*) continue ;; esac
                kill -TERM "$pid" 2>/dev/null; sleep 1; kill -9 "$pid" 2>/dev/null
            done
        done
        for pid in $(pgrep -f '@anthropic-ai/claude-code' 2>/dev/null); do
            case "$EXCLUDE_PIDS" in *" $pid "*) continue ;; esac
            kill -9 "$pid" 2>/dev/null
        done
        pkill -9 -f 'com.anthropic.claudefordesktop.ShipIt' 2>/dev/null
        log "  [OK] 进程清理完成（已排除脚本自身与父进程链，未裸杀 node）" "[OK] 进程清理完成"
    fi

    # ========================================================
    # 2. 卸载 Claude Code (CLI) 程序（覆盖全部安装方式）
    #    注意：卸载操作无法备份/还原，只能重装
    # ========================================================
    section "[2/10] 卸载 Claude Code (CLI) 程序"
    if [ "$DRYRUN" = "1" ]; then
        log "${CYAN}  [预演]${NC} 将卸载 npm/brew/pnpm/yarn/bun 全局 claude-code（无法备份，重装恢复）" "[预演] 卸载 CLI"
    else
        if command -v npm >/dev/null 2>&1; then
            if npm list -g --depth=0 2>/dev/null | grep -q "@anthropic-ai/claude-code"; then
                log "  [信息] npm 全局发现 claude-code，正在卸载..." "[信息] npm 卸载"
                npm uninstall -g @anthropic-ai/claude-code >/dev/null 2>&1
                log "  [OK] 已卸载 npm 全局 @anthropic-ai/claude-code" "[OK] npm 卸载完成"
            else
                log "  [跳过] npm 全局未发现 claude-code" "[跳过] npm"
            fi
        else
            log "  [跳过] 未安装 npm" "[跳过] 无 npm"
        fi
        if command -v brew >/dev/null 2>&1; then
            log "  [信息] 检测到 Homebrew，尝试卸载 claude-code cask..." "[信息] brew 卸载"
            brew uninstall --cask claude-code >/dev/null 2>&1
            brew uninstall --cask claude-code@latest >/dev/null 2>&1
            brew cleanup claude-code >/dev/null 2>&1
            log "  [OK] Homebrew 卸载已执行（若未安装则为空操作）" "[OK] brew 卸载完成"
        else
            log "  [跳过] 未安装 Homebrew" "[跳过] 无 brew"
        fi
        if command -v pnpm >/dev/null 2>&1; then
            pnpm remove -g @anthropic-ai/claude-code >/dev/null 2>&1
            log "  [OK] pnpm 卸载已执行" "[OK] pnpm 卸载完成"
        fi
        if command -v yarn >/dev/null 2>&1; then
            yarn global remove @anthropic-ai/claude-code >/dev/null 2>&1
            log "  [OK] yarn 卸载已执行" "[OK] yarn 卸载完成"
        fi
        # bun 全局安装：只在它的全局目录里确实有 claude-code 时才调用 bun
        BUN_GLOBAL_PKG="${BUN_INSTALL:-$HOME/.bun}/install/global/node_modules/@anthropic-ai/claude-code"
        if command -v bun >/dev/null 2>&1 && [ -e "$BUN_GLOBAL_PKG" ]; then
            bun remove -g @anthropic-ai/claude-code >/dev/null 2>&1
            log "  [OK] bun 卸载已执行" "[OK] bun 卸载完成"
        fi
    fi
    # 原生安装器路径（文件，可备份还原）
    safe_remove "$HOME/.local/bin/claude"      "CLI 原生二进制 (.local/bin/claude)"
    safe_remove "$HOME/.local/share/claude"    "CLI 原生数据目录 (.local/share/claude)"
    safe_remove "$HOME/.local/state/claude"    "CLI 原生状态目录 (.local/state/claude)"

    # ========================================================
    # 3. 删除 Claude 桌面端应用
    # ========================================================
    section "[3/10] 删除 Claude 桌面端应用"
    safe_remove "/Applications/Claude.app"        "Claude 桌面端 App"
    safe_remove "$HOME/Applications/Claude.app"   "Claude 桌面端 App (用户级)"

    # ========================================================
    # 4. 清理 Claude Code (CLI) 数据目录（保留 projects）
    # ========================================================
    section "[4/10] 清理 Claude Code (CLI) 数据（保留 projects）"
    safe_remove "$HOME/Library/Caches/claude-cli-nodejs" "Claude Code CLI 缓存(MCP日志, Library/Caches)"
    if [ -d "$HOME/.claude" ]; then
        PROJ_BACKUP="$HOME/.claude_projects_backup_$$"
        PROJ_GUARD_OK=1
        if [ -d "$HOME/.claude/projects" ]; then
            log "  ${YELLOW}[信息]${NC} 发现 projects 目录，备份保护中..." "[信息] 备份 projects"
            if [ "$DRYRUN" = "1" ]; then
                log "  ${CYAN}[预演]${NC} 将临时移出 projects 并在删 .claude 后移回（预演不实际移动）" "[预演] projects 保护"
                PROJ_GUARD_OK=2   # 预演：不真移动，下面用 glob 跳过 projects
            elif mv "$HOME/.claude/projects" "$PROJ_BACKUP"; then
                log "  ${GREEN}[OK]${NC} projects 已安全备份至: $PROJ_BACKUP" "[OK] projects 备份成功"
            else
                PROJ_GUARD_OK=0
                log "  ${RED}[严重]${NC} projects 备份失败！为保护数据，已跳过删除 .claude" "[严重] projects 备份失败"
                failed_count=$((failed_count + 1))
            fi
        fi
        if [ "$PROJ_GUARD_OK" = "1" ]; then
            safe_remove "$HOME/.claude" "Claude CLI 数据目录（projects 除外）"
            if [ -d "$PROJ_BACKUP" ]; then
                mkdir -p "$HOME/.claude"
                if mv "$PROJ_BACKUP" "$HOME/.claude/projects"; then
                    log "  ${GREEN}[OK]${NC} projects 目录已恢复至: $HOME/.claude/projects" "[OK] projects 已恢复"
                else
                    log "  ${RED}[警告]${NC} projects 恢复失败！项目历史保存在: $PROJ_BACKUP" "[警告] projects 恢复失败: $PROJ_BACKUP"
                    failed_count=$((failed_count + 1))
                fi
            fi
        elif [ "$PROJ_GUARD_OK" = "2" ]; then
            # 预演：逐项预览 .claude 下除 projects 外的内容
            for item in "$HOME/.claude"/* "$HOME/.claude"/.[!.]*; do
                [ -e "$item" ] || continue
                case "$item" in "$HOME/.claude/projects") continue ;; esac
                safe_remove "$item" ".claude/$(basename "$item")"
            done
        fi
    fi
    safe_remove "$HOME/.claude.json"          "CLI 全局配置 .claude.json"
    safe_remove "$HOME/.claude.json.backup"   "CLI 配置备份 .claude.json.backup"
    safe_remove_glob "$HOME/.claude.json.bak-*"       "CLI 配置时间戳备份"
    safe_remove_glob "$HOME/.claude.json.corrupted*"  "CLI 配置损坏副本"
    safe_remove "$HOME/.config/claude"        ".config/claude (XDG配置)"
    safe_remove "$HOME/.config/claude-code"   ".config/claude-code (XDG配置)"
    safe_remove "$HOME/.cache/claude"         ".cache/claude (XDG缓存)"
    safe_remove "$HOME/.cache/claude-code"    ".cache/claude-code (XDG缓存)"

    # ========================================================
    # 5. 删除 macOS 钥匙串登录凭证（不备份；删后需重新登录）
    # ========================================================
    section "[5/10] 删除 macOS 钥匙串登录凭证"
    if [ "$DRYRUN" = "1" ]; then
        log "${CYAN}  [预演]${NC} 将删除钥匙串中 Claude 登录凭证（不可备份，删后需重新登录）" "[预演] 钥匙串"
    elif command -v security >/dev/null 2>&1; then
        kc_hit=0
        for svc in "Claude Code-credentials" "Claude Code"; do
            # 迭代上限保护：防止 find 始终成功而 delete 不实际移除时的死循环（防御性硬化）
            kc_guard=0
            while security find-generic-password -s "$svc" >/dev/null 2>&1; do
                security delete-generic-password -s "$svc" >/dev/null 2>&1 || break
                log "  ${GREEN}[OK]${NC} 已删除钥匙串项: $svc" "[OK] 钥匙串删除: $svc"
                removed_count=$((removed_count + 1)); kc_hit=1
                kc_guard=$((kc_guard + 1)); [ "$kc_guard" -ge 100 ] && break
            done
            kc_guard=0
            while security find-generic-password -s "$svc" -a "$USER" >/dev/null 2>&1; do
                security delete-generic-password -s "$svc" -a "$USER" >/dev/null 2>&1 || break
                removed_count=$((removed_count + 1)); kc_hit=1
                kc_guard=$((kc_guard + 1)); [ "$kc_guard" -ge 100 ] && break
            done
        done
        [ "$kc_hit" -eq 0 ] && log "  [跳过] 钥匙串中未发现 Claude 登录凭证" "[跳过] 钥匙串无凭证"
    else
        log "  [跳过] 未找到 security 命令" "[跳过] 无 security"
    fi

    # ========================================================
    # 6. 清理桌面端 Application Support / Caches
    # ========================================================
    section "[6/10] 清理桌面端 Application Support / Caches"
    safe_remove "$HOME/Library/Application Support/Claude" "桌面端主数据目录(含MCP配置/缓存/会话)"
    safe_remove "$HOME/Library/Application Support/com.anthropic.claudefordesktop" "桌面端配置(bundle id)"
    safe_remove "$HOME/Library/Application Support/Caches/com.anthropic.claudefordesktop" "桌面端 AppSupport 缓存"
    safe_remove "$HOME/Library/Caches/Claude" "Claude 缓存(按名)"
    safe_remove "$HOME/Library/Caches/com.anthropic.claudefordesktop" "桌面端缓存(bundle id)"
    safe_remove "$HOME/Library/Caches/com.anthropic.claudefordesktop.ShipIt" "ShipIt 更新器缓存"

    # ========================================================
    # 7. 清理偏好设置 / 日志 / 状态 / Cookies / WebKit
    # ========================================================
    section "[7/10] 清理偏好设置 / 日志 / 状态 / Cookies"
    safe_remove "$HOME/Library/Preferences/com.anthropic.claudefordesktop.plist" "桌面端偏好设置"
    safe_remove "$HOME/Library/Preferences/com.anthropic.claudefordesktop.helper.plist" "Helper 偏好设置"
    safe_remove_glob "$HOME/Library/Preferences/ByHost/com.anthropic.claudefordesktop.*.plist" "ByHost 偏好设置"
    safe_remove "$HOME/Library/Logs/Claude" "桌面端日志(按名)"
    safe_remove "$HOME/Library/Logs/com.anthropic.claudefordesktop" "桌面端日志(bundle id)"
    safe_remove "$HOME/Library/Saved Application State/com.anthropic.claudefordesktop.savedState" "窗口恢复状态"
    safe_remove "$HOME/Library/HTTPStorages/com.anthropic.claudefordesktop" "HTTP 存储"
    safe_remove "$HOME/Library/HTTPStorages/com.anthropic.claudefordesktop.binarycookies" "HTTP Cookies"
    safe_remove "$HOME/Library/Cookies/com.anthropic.claudefordesktop.binarycookies" "系统级 Cookies"
    safe_remove "$HOME/Library/WebKit/com.anthropic.claudefordesktop" "WebKit 数据"
    safe_remove_glob "$HOME/Library/Logs/DiagnosticReports/Claude-*.ips"   "崩溃报告(.ips)"
    safe_remove_glob "$HOME/Library/Logs/DiagnosticReports/Claude-*.crash" "崩溃报告(.crash)"

    # ========================================================
    # 8. 清理浏览器 Native Messaging 集成清单
    # ========================================================
    section "[8/10] 清理浏览器 Native Messaging 集成"
    # 清单有两份：桌面端登记的 claude_browser_extension、Claude Code 登记的 claude_code_browser_extension
    BROWSER_DIRS="
$HOME/Library/Application Support/Google/Chrome/NativeMessagingHosts
$HOME/Library/Application Support/Google/Chrome Beta/NativeMessagingHosts
$HOME/Library/Application Support/Google/Chrome Canary/NativeMessagingHosts
$HOME/Library/Application Support/Arc/User Data/NativeMessagingHosts
$HOME/Library/Application Support/Microsoft Edge/NativeMessagingHosts
$HOME/Library/Application Support/BraveSoftware/Brave-Browser/NativeMessagingHosts
$HOME/Library/Application Support/Chromium/NativeMessagingHosts
$HOME/Library/Application Support/Vivaldi/NativeMessagingHosts
$HOME/Library/Application Support/com.operasoftware.Opera/NativeMessagingHosts
"
    for NM_FILE in "com.anthropic.claude_browser_extension.json" "com.anthropic.claude_code_browser_extension.json"; do
    while IFS= read -r d; do
        [ -z "$d" ] && continue
        if [ -e "$d/$NM_FILE" ]; then
            if [ "$DRYRUN" = "1" ]; then
                log "${CYAN}  [预演]${NC} 将删除浏览器集成清单: $d/$NM_FILE" "[预演] NativeMessaging: $d"
                removed_count=$((removed_count + 1))
            else
                # 浏览器集成清单也备份（在校验白名单内：路径含 anthropic）
                if [ "$DO_BACKUP" = "1" ]; then backup_one "$d/$NM_FILE"; fi
                if rm -f "$d/$NM_FILE" 2>/dev/null; then
                    log "  ${GREEN}[OK]${NC} 已删除浏览器集成清单: $d/$NM_FILE" "[OK] NativeMessaging: $d"
                    removed_count=$((removed_count + 1))
                fi
            fi
        fi
    done < <(printf '%s\n' "$BROWSER_DIRS")
    done
    log "  [信息] 浏览器 Native Messaging 集成清单扫描完成" "[信息] NativeMessaging 扫描完成"

    # ========================================================
    # 9. 清理启动项 / LaunchAgents
    # ========================================================
    section "[9/10] 清理启动项 / LaunchAgents"
    if [ "$DRYRUN" = "1" ]; then
        log "${CYAN}  [预演]${NC} 将从 launchd 卸载 Claude 启动项并删除 LaunchAgents" "[预演] 启动项"
    else
        if command -v launchctl >/dev/null 2>&1; then
            for label in $(launchctl list 2>/dev/null | grep -iE 'anthropic|claudefordesktop' | awk '{print $3}' | grep -v '^-$'); do
                [ -z "$label" ] && continue
                launchctl bootout "gui/$(id -u)/$label" >/dev/null 2>&1 || launchctl remove "$label" >/dev/null 2>&1
                log "  ${GREEN}[OK]${NC} 已从 launchd 卸载: $label" "[OK] launchctl bootout: $label"
            done
        fi
    fi
    safe_remove "$HOME/Library/LaunchAgents/com.anthropic.claudefordesktop.plist" "桌面端启动代理"
    safe_remove "$HOME/Library/LaunchAgents/com.anthropic.claudefordesktop.helper.plist" "Helper 启动代理"
    echo "  ${YELLOW}[提示]${NC} 如曾设置开机自启，请到 系统设置 > 通用 > 登录项 中手动移除 Claude。"
    rawlog "[提示] 登录项需用户在 系统设置>登录项 手动移除"
    LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/LaunchServices.framework/Versions/A/Support/lsregister"
    if [ "$DRYRUN" != "1" ] && [ -x "$LSREGISTER" ]; then
        "$LSREGISTER" -kill -r -domain local -domain system -domain user >/dev/null 2>&1
        log "  [OK] 已刷新 Launch Services 数据库" "[OK] lsregister 刷新"
    fi

    # ========================================================
    # 10. 验证与汇总
    # ========================================================
    section "[10/10] 验证与汇总"
    if [ -d "$HOME/.claude/projects" ]; then
        pc=$(find "$HOME/.claude/projects" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l | tr -d ' ')
        log "  ${GREEN}[OK]${NC} 项目目录已保留：$HOME/.claude/projects (含 $pc 个项目)" "[OK] projects 保留: $pc 个"
    else
        log "  [信息] 未发现项目目录（可能原本就没有）" "[信息] 无 projects"
    fi
    if command -v claude >/dev/null 2>&1; then
        cp=$(which -a claude 2>/dev/null | tr '\n' ' ')
        log "  ${YELLOW}[警告]${NC} PATH 中仍能找到 claude: $cp （可能还有其它安装，请重开终端核对）" "[警告] claude 仍在 PATH: $cp"
    else
        log "  ${GREEN}[OK]${NC} PATH 中已无 claude 命令" "[OK] claude 已不在 PATH"
    fi

    # 备份收尾
    if [ "$DO_BACKUP" = "1" ]; then finish_backup; fi

    rawlog "------------------------------------------------------------"
    rawlog "结束时间(北京时间): $(bj_now '%Y-%m-%d %H:%M:%S')"
    rawlog "已删除: $removed_count  已跳过: $skipped_count  失败: $failed_count"
    rawlog "备份成功: $bk_ok  备份失败: $bk_fail"
    rawlog "============================================================"

    echo ""
    echo "${BLUE}============================================================${NC}"
    echo "${GREEN}  清理完成！${NC}"
    echo "${BLUE}============================================================${NC}"
    echo "    已删除项：${GREEN}$removed_count${NC}"
    echo "    已跳过项：$skipped_count   (不存在或被安全校验保护)"
    echo "    失败项　：${RED}$failed_count${NC}   (可能需 sudo 或文件被占用)"
    if [ "$DO_BACKUP" = "1" ]; then
        echo "    备份成功：$bk_ok   备份失败：$bk_fail"
        echo "    备份目录：$BACKUP_DIR"
    fi
    echo "    日志文件：$LOG_FILE"
    echo ""
    echo "${YELLOW}提示：${NC}"
    echo "   1. 重装桌面端：https://claude.ai/download"
    echo "   2. 重装 CLI ：curl -fsSL https://claude.ai/install.sh | bash"
    echo "                或  npm install -g @anthropic-ai/claude-code"
    echo "   3. 如需还原本次清理的数据：运行本工具选 [2] 导入备份，或 bash \"$0\" --import"
    echo "   4. 若有失败项，多为权限/占用，可 sudo 重跑或重启后再跑。"
    echo ""
}

# ============================================================
# 主入口：帮助 / 顶层功能菜单 / 路由
# ============================================================
if [ "$SHOW_HELP" -eq 1 ]; then
    show_help
    exit 0
fi

banner

# 未指定动作：交互选择；非交互则提示
if [ -z "$ACTION" ]; then
    if [ "$INTERACTIVE" -eq 1 ]; then
        echo "------------------------------------------------------------"
        echo "  请选择要执行的功能："
        echo ""
        echo "    [1] 清理 Claude"
        echo "        彻底卸载+清登录（清理前自动备份），仅保留 projects"
        echo ""
        echo "    [2] 导入备份(还原)"
        echo "        把本工具之前备份的文件自动还原回原位置；"
        echo "        除当前账号/登录凭证/sk 外，其余全部还原（旧凭证不覆盖当前登录）"
        echo ""
        echo "    [0] 取消退出"
        echo "------------------------------------------------------------"
        printf "请输入 1 / 2 / 0 后回车: "
        read menu_choice
        case "$menu_choice" in
            1) ACTION="clean" ;;
            2) ACTION="restore" ;;
            0|"") echo "已取消。"; exit 0 ;;
            *) echo "${RED}输入无效。${NC}"; exit 0 ;;
        esac
    else
        echo "${RED}[提示] 检测到非交互环境，请在终端中运行并选择功能：${NC}"
        echo "  清理：    bash \"$0\" --clean"
        echo "  导入备份：bash \"$0\" --import   （可加 --dryrun 预演）"
        exit 0
    fi
fi

if [ "$ACTION" = "restore" ]; then
    do_restore
    if [ "$INTERACTIVE" -eq 1 ]; then printf "按回车键关闭..."; read _dummy; fi
    exit 0
fi

# 默认/clean
do_clean
if [ "$INTERACTIVE" -eq 1 ]; then printf "按回车键关闭..."; read _dummy; fi
exit 0
