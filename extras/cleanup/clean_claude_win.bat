@echo off
chcp 936 >nul 2>&1
title Claude Windows 清理脚本

REM ---------- 防闪退保护壳 ----------
REM 原理：双击 .bat 时 Windows 用 cmd /c 执行,脚本结束/崩溃/被杀软中断时窗口立刻关闭。
REM 这里检测到是首次启动时,用 cmd /k 重新启动自己——cmd /k 执行完命令后保持窗口打开,
REM 即使脚本异常退出/语法错误/被杀软中断,cmd /k 也会停在提示符,窗口不闪退。
REM 第二次进入时 _CL_WRAP 已设,正常往下走;脚本正常结束时主体用 exit 关闭 cmd /k 窗口(干净关窗)。
if not defined _CL_WRAP (
    set "_CL_WRAP=1"
    cmd /k call "%~f0" %*
    REM 子进程已结束,清掉泄漏到调用方环境的标记,防同窗复跑时跳过保护壳误关用户终端
    set "_CL_WRAP="
    exit /b
)
setlocal EnableExtensions EnableDelayedExpansion

REM ============================================================
REM   Claude Windows 全面清理脚本 (通用版 / 兼容 Win7-Win11)
REM ------------------------------------------------------------
REM   作用：清理 Claude 桌面端(Desktop) 与 Claude Code(CLI) 的
REM         缓存、残留、配置、程序，并按需保留你的项目目录。
REM   保留：%USERPROFILE%\.claude\projects  (你的项目历史/记忆)
REM
REM   三档力度(运行时选择)：
REM     [1] 安全清理 - 只清缓存/日志，保留全部数据/配置/登录/程序
REM     [2] 完全清理 - 卸载程序+删残留，保留 projects 与你的配置/登录
REM     [3] 彻底重置 - 删除几乎所有 Claude 数据，仅保留 projects
REM
REM   特性：东八区(北京时间)日志长效存储、三重防误删校验、
REM         清理前自动备份(含说明.txt)、备份失败拒绝删除以保护数据、
REM         兼容老/新两种桌面端(Squirrel 与 MSIX)、不杀 node.exe、
REM         保留企业策略键、无需联网、单文件可分发。
REM
REM   命令行参数(可选,用于自动化)：
REM     /cache  /full  /reset   指定力度  |  /y 跳过确认  |  /? 帮助
REM     /dryrun (或 /n)         预演模式:只显示将删除什么,不真正删除(建议首次使用)
REM     /nobackup               关闭清理前备份(默认开启,会显著增加磁盘占用)
REM ============================================================

REM ---------- 0. 基础环境与致命前置校验 ----------
REM 双击检测：被资源管理器双击时 %cmdcmdline% 含本脚本名,结尾需暂停以便查看结果
set "DBLCLICK=0"
echo %cmdcmdline% | find "%~nx0" >nul 2>&1 && set "DBLCLICK=1"
set "SCRIPT_DIR=%~dp0"
set "LOG_DIR=%SCRIPT_DIR%logs"
set "MODE="
set "ACTION=clean"
set "ASSUME_YES=0"
set "IS_ADMIN=0"
set "DRYRUN=0"
set /a REMOVED=0
set /a SKIPPED=0
set /a FAILED=0
set "BJ_NOW="

REM 备份相关变量(默认开启;/nobackup 可关)
set "DO_BACKUP=1"
set "BK_INIT_OK=0"
set /a BK_OK=0
set /a BK_FAIL=0
set /a BK_REG_SEQ=0
set /a BK_LOG_FAIL=0
set "BACKUP_ROOT="
set "BACKUP_DIR="
set "BACKUP_FILES="
set "BACKUP_REG_DIR="
set "BACKUP_NOTES="
REM 备份目录最多保留份数(超过则自动归档最旧的)
set "BK_KEEP_COUNT=5"

REM 参数冲突检测计数(防 /full /reset 误覆盖)
set /a MODE_SET_COUNT=0
set /a DRYRUN_SET_COUNT=0

REM winget/npm 路径缓存(防 PATH 劫持,首次 where 之后用全路径)
set "WINGET_PATH="
set "NPM_PATH="
set "PNPM_PATH="
set "YARN_PATH="
set "BUN_PATH="

REM 关键环境变量必须存在,否则一切路径都不可信,直接中止(防空变量误删)
if not defined USERPROFILE   ( echo [致命] 环境变量 USERPROFILE 未定义,已中止. & goto fatal )
if not defined APPDATA       ( echo [致命] 环境变量 APPDATA 未定义,已中止. & goto fatal )
if not defined LOCALAPPDATA  ( echo [致命] 环境变量 LOCALAPPDATA 未定义,已中止. & goto fatal )

REM ---------- 0.1 解析命令行参数 ----------
:parse_args
if "%~1"=="" goto args_done
if /i "%~1"=="/?"        goto show_help
if /i "%~1"=="/help"     goto show_help
if /i "%~1"=="-h"        goto show_help
if /i "%~1"=="/cache"    ( set "MODE=cache" & set /a MODE_SET_COUNT+=1 )
if /i "%~1"=="/full"     ( set "MODE=full"  & set /a MODE_SET_COUNT+=1 )
if /i "%~1"=="/reset"    ( set "MODE=reset" & set /a MODE_SET_COUNT+=1 )
if /i "%~1"=="/y"        set "ASSUME_YES=1"
if /i "%~1"=="/yes"      set "ASSUME_YES=1"
if /i "%~1"=="/dryrun"   ( set "DRYRUN=1" & set /a DRYRUN_SET_COUNT+=1 )
if /i "%~1"=="/n"        ( set "DRYRUN=1" & set /a DRYRUN_SET_COUNT+=1 )
if /i "%~1"=="/import"   set "ACTION=restore"
if /i "%~1"=="/restore"  set "ACTION=restore"
if /i "%~1"=="/nobackup" set "DO_BACKUP=0"
if /i "%~1"=="/no-backup" set "DO_BACKUP=0"
shift
goto parse_args
:args_done

REM 参数冲突检测:多档力度同时传入 = 用户认知不清,中止执行(防误删)
if %MODE_SET_COUNT% gtr 1 (
    echo [致命] 检测到多个清理力度参数^(/cache /full /reset^),只能选一个^^!
    echo        实际生效的会是最后一个,为防认知误差,本次中止.
    goto fatal
)
if %DRYRUN_SET_COUNT% gtr 1 (
    echo [致命] 检测到多个预演参数^(/dryrun /n^),只能传一个^^!
    goto fatal
)

REM ---------- 0.2 检测管理员权限(用于系统级/HKLM/服务清理) ----------
net session >nul 2>&1
if "%errorlevel%"=="0" set "IS_ADMIN=1"

REM ---------- 0.3 取北京时间用于日志文件名 ----------
set "BJ_FILE="
for /f "usebackq delims=" %%T in (`powershell -NoProfile -Command "[System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow,'China Standard Time').ToString('yyyyMMdd-HHmmss')" 2^>nul`) do set "BJ_FILE=%%T"
if not defined BJ_FILE set "BJ_FILE=local-time"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%" >nul 2>&1
set "LOG_FILE=%LOG_DIR%\claude-clean-%BJ_FILE%.log"
call :stamp

REM ============================================================
REM   横幅
REM ============================================================
echo.
echo ============================================================
echo            Claude Windows 全面清理脚本 (通用版)
echo ============================================================
echo.
if "%IS_ADMIN%"=="1" (
    echo   当前权限：管理员  ^(可清理系统级/HKLM/服务残留^)
) else (
    echo   当前权限：普通用户  ^(系统级残留将跳过;如需彻底,请右键"以管理员身份运行"^)
)
echo   北京时间：%BJ_NOW%
echo   日志文件：%LOG_FILE%
if "%DO_BACKUP%"=="1" (
    echo   备份功能：已开启  ^(清理前自动备份到 %SCRIPT_DIR%backups\^)
) else (
    echo   备份功能：已关闭  ^(/nobackup 已生效;清理后无法回滚^)
)
REM 备份里有登录凭证:脚本放在同步盘里时提醒一句,只提醒不拦
set "IN_SYNC_DIR=0"
echo "%SCRIPT_DIR%"| findstr /i /c:"OneDrive" /c:"Dropbox" /c:"iCloudDrive" /c:"Nutstore" /c:"BaiduSyncdisk" /c:"Google Drive" >nul 2>&1
if not errorlevel 1 set "IN_SYNC_DIR=1"
if "%DO_BACKUP%"=="1" if "%IN_SYNC_DIR%"=="1" echo   [注意] 脚本所在的文件夹看起来在同步盘里,备份里有登录凭证,会被同步上去;建议把脚本拷到不同步的本机文件夹再运行
echo.

REM ============================================================
REM   选择清理力度(若未通过参数指定)
REM ============================================================
REM ===== 顶层功能选择(清理 / 导入备份还原) =====
if /i "%ACTION%"=="restore" goto do_restore
if defined MODE goto mode_ready
:choose_action
echo ------------------------------------------------------------
echo   请选择要执行的功能:
echo.
echo     [1] 清理 Claude
echo         卸载/清缓存/重置(进入三档力度选择)
echo.
echo     [2] 导入备份(还原)
echo         把本工具之前备份的文件/注册表自动还原回原位置;
echo         除当前账号/登录凭证/sk 外,其余全部还原(旧凭证不覆盖当前登录)
echo.
echo     [0] 取消退出
echo ------------------------------------------------------------
set "CHOICE="
set /p "CHOICE=请输入 1 / 2 / 0 后回车: "
if "%CHOICE%"=="1" goto choose_mode
if "%CHOICE%"=="2" goto do_restore
if "%CHOICE%"=="0" ( echo 已取消。 & goto the_end )
echo   输入无效,请重新选择。
echo.
goto choose_action
:choose_mode
echo ------------------------------------------------------------
echo   请选择清理力度：
echo.
echo     [1] 安全清理(推荐)
echo         只清缓存与日志;保留全部数据、配置、登录状态和程序本身
echo.
echo     [2] 完全清理
echo         卸载 Claude 桌面端与 CLI,删除残留;
echo         保留 projects 项目目录 + 你的配置(CLAUDE.md/settings)和登录
echo.
echo     [3] 彻底重置(危险)
echo         卸载并删除几乎所有 Claude 数据;仅保留 projects 项目目录;
echo         注意：会删除全部 CLAUDE.md、登录凭证、本地命令^^!
echo.
echo     [0] 取消退出
echo ------------------------------------------------------------
set "CHOICE="
set /p "CHOICE=请输入 1 / 2 / 3 / 0 后回车: "
if "%CHOICE%"=="1" ( set "MODE=cache" & goto mode_ready )
if "%CHOICE%"=="2" ( set "MODE=full"  & goto mode_ready )
if "%CHOICE%"=="3" ( set "MODE=reset" & goto mode_ready )
if "%CHOICE%"=="0" ( echo 已取消。 & goto the_end )
echo   输入无效,请重新选择
echo.
goto choose_mode

:mode_ready
set "MODE_DESC="
if "%MODE%"=="cache" set "MODE_DESC=安全清理(只清缓存/日志,保留全部数据)"
if "%MODE%"=="full"  set "MODE_DESC=完全清理(卸载程序+删残留,保留projects与配置/登录)"
if "%MODE%"=="reset" set "MODE_DESC=彻底重置(仅保留projects,其余全部删除)"
REM 力度三选其一不合法(空或拼写错)立刻中止,防止陷入危险删除分支
if not defined MODE_DESC (
    echo [致命] 无效的清理力度: [%MODE%]  可选值: cache / full / reset
    goto the_end
)
echo.
echo   已选清理力度：[%MODE%] %MODE_DESC%
if "%DRYRUN%"=="1" echo   [预演模式] 只显示将删什么,不真正做删除/卸载任何动作^^!
if "%DO_BACKUP%"=="1" (
    echo   [备份]     已开启 - 清理前会把要删的文件/目录/注册表先备份一份
) else (
    echo   [备份]     已关闭 - 删除后无法回滚,请确认^^!
)
echo   始终保留：%USERPROFILE%\.claude\projects
echo.

REM ---------- 确认 ----------
if "%ASSUME_YES%"=="1" goto confirmed
set "OK="
set /p "OK=确认开始清理? (y/N): "
if /i not "%OK%"=="y" ( echo 已取消。 & goto the_end )

REM 彻底重置二次确认
if "%MODE%"=="reset" (
    echo.
    echo   [警告] 彻底重置将删除全部 CLAUDE.md、登录凭证、本地命令,不可恢复^^!
    set "OK2="
    set /p "OK2=请确认彻底重置,请大写输入 RESET 后回车: "
    if not "!OK2!"=="RESET" ( echo 未输入 RESET,已取消。 & goto the_end )
)
:confirmed

REM ---------- 建立备份目录与说明文件 ----------
call :init_backup

REM ---------- 写日志头 ----------
call :rawlog "============================================================"
call :rawlog "Claude Windows 清理脚本 运行日志"
call :rawlog "开始时间(北京时间): %BJ_NOW%"
call :rawlog "清理力度: %MODE% (%MODE_DESC%)"
call :rawlog "管理员权限: %IS_ADMIN%  (1=是 0=否)"
call :rawlog "预演模式(DryRun): %DRYRUN%  (1=只预演不删除 0=实际执行)"
call :rawlog "备份功能(Backup): %DO_BACKUP%  (1=开启 0=关闭)"
call :rawlog "备份目录: %BACKUP_DIR%"
call :rawlog "电脑名称: %COMPUTERNAME%   用户: %USERNAME%"
call :rawlog "USERPROFILE=%USERPROFILE%"
call :rawlog "APPDATA=%APPDATA%"
call :rawlog "LOCALAPPDATA=%LOCALAPPDATA%"
call :rawlog "============================================================"

echo.
echo 开始清理...
echo.

REM ============================================================
REM   [1/9] 关闭 Claude 相关进程(不杀 node.exe)
REM ============================================================
call :stamp
call :section "[1/9] 关闭 Claude 相关进程"
echo   说明：仅关闭明显属于 Claude 桌面端和 Claude Code 会话,绝不碰 node.exe
call :log "  [信息] 关闭进程前提示：仅终结 claude.exe 与 Cowork 相关进程,不触碰 node.exe"
REM 桌面端 GUI 和 CLI 原生入口都是(均为 claude.exe);/T 杀子进程
if "%DRYRUN%"=="1" call :log "  [预演] 将结束 claude.exe 与 Cowork 进程/服务 (跳过实际操作)"
if "%DRYRUN%"=="0" taskkill /F /IM claude.exe /T >nul 2>&1
REM Cowork(新版桌面端的 VM 服务)子进程清扫
if "%DRYRUN%"=="0" powershell -NoProfile -Command "Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -like 'cowork*' } | Stop-Process -Force -ErrorAction SilentlyContinue" >nul 2>&1
REM 即将卸载或重置,且为管理员时,停止并删除 Cowork 服务(不可还原,记 UNINSTALL 日志)
if "%DRYRUN%"=="1" if not "%MODE%"=="cache" if "%IS_ADMIN%"=="1" call :uninstall_log "Service CoworkVMService (sc delete,此操作不可还原)"
if "%DRYRUN%"=="0" if not "%MODE%"=="cache" if "%IS_ADMIN%"=="1" (
    sc query CoworkVMService >nul 2>&1
    if not errorlevel 1 (
        sc stop CoworkVMService >nul 2>&1
        sc delete CoworkVMService >nul 2>&1
        call :log "  [ OK ] 已停止并删除服务 CoworkVMService"
        call :uninstall_log "Service CoworkVMService (sc delete,此操作不可还原)"
    )
)
call :log "  [ OK ] 进程清理完毕 (绝不触碰 node.exe,避免误杀其他程序)"
echo.

REM ============================================================
REM   [2/9] 卸载 Claude 桌面端程序(仅 完全/重置 力度)
REM   注意：卸载属于不可备份操作,只能记录到说明文件
REM ============================================================
call :stamp
call :section "[2/9] 卸载 Claude 桌面端程序"
if "%MODE%"=="cache" (
    call :log "  [跳过] 安全清理力度不卸载程序"
) else (
    REM 2a. 新版 MSIX/商店版 -> Remove-AppxPackage (Win8+)  不可还原
    if "%DRYRUN%"=="1" call :log "  [预演] 将卸载 MSIX/商店版桌面端 (跳过)"
    if "%DRYRUN%"=="1" call :uninstall_log "MSIX/AppxPackage *Claude* (Remove-AppxPackage,不可还原)"
    if "%DRYRUN%"=="0" powershell -NoProfile -Command "$a=Get-AppxPackage *Claude* -ErrorAction SilentlyContinue | Where-Object { $_.Name -eq 'Claude' -or $_.Name -eq 'AnthropicPBC.Claude' -or $_.Publisher -match 'Anthropic' }; if($a){ $a | ForEach-Object { Remove-AppxPackage $_.PackageFullName -ErrorAction SilentlyContinue } ; 'appx-removed' }" >nul 2>&1
    if "%DRYRUN%"=="0" call :log "  [ OK ] 已尝试卸载 MSIX/商店版桌面端 (不可还原)"
    if "%DRYRUN%"=="0" call :uninstall_log "MSIX/AppxPackage *Claude* (Remove-AppxPackage,不可还原)"
    REM 2b. winget 卸载(Win10 1709+/Win11)  用全路径调用防 PATH 劫持
    call :resolve_path winget WINGET_PATH
    if defined WINGET_PATH (
        if "%DRYRUN%"=="1" call :log "  [预演] 将 winget 卸载桌面端 Anthropic.Claude (跳过)"
        if "%DRYRUN%"=="1" call :uninstall_log "winget Anthropic.Claude (不可还原)"
        REM WINGET_PATH 是在本括号块里才解析出来的,要用延迟展开取值,写成百分号在整块读入时就是空的
        if "%DRYRUN%"=="0" "!WINGET_PATH!" uninstall --id Anthropic.Claude -e --silent --accept-source-agreements >nul 2>&1
        if "%DRYRUN%"=="0" call :log "  [ OK ] 已尝试 winget 卸载桌面端 Anthropic.Claude (不可还原)"
        if "%DRYRUN%"=="0" call :uninstall_log "winget Anthropic.Claude (不可还原)"
    )
    REM 2c. 老版 Squirrel .exe 自带卸载器  不可还原
    if exist "%LOCALAPPDATA%\AnthropicClaude\Update.exe" (
        call :log "  [信息] 发现 Squirrel 卸载器"
        if "%DRYRUN%"=="1" call :log "  [预演] 将执行 Update.exe --uninstall (跳过)"
        if "%DRYRUN%"=="1" call :uninstall_log "Squirrel Update.exe --uninstall (不可还原)"
        if "%DRYRUN%"=="0" "%LOCALAPPDATA%\AnthropicClaude\Update.exe" --uninstall -s >nul 2>&1
        if "%DRYRUN%"=="0" call :log "  [ OK ] Squirrel 卸载器已执行(残留目录稍后清理)"
        if "%DRYRUN%"=="0" call :uninstall_log "Squirrel Update.exe --uninstall (不可还原)"
    )
)
echo.

REM ============================================================
REM   [3/9] 卸载 Claude Code (CLI) 程序(仅 完全/重置 力度)
REM ============================================================
call :stamp
call :section "[3/9] 卸载 Claude Code (CLI) 程序"
if "%MODE%"=="cache" (
    call :log "  [跳过] 安全清理力度不卸载程序"
) else (
    REM 3a. npm 全局安装  用全路径调用防 PATH 劫持
    call :resolve_path npm NPM_PATH
    if defined NPM_PATH (
        call :log "  [信息] 检测到 npm,尝试卸载全局 @anthropic-ai/claude-code"
        if "%DRYRUN%"=="1" call :log "  [预演] 将 npm 卸载 @anthropic-ai/claude-code (跳过)"
        if "%DRYRUN%"=="1" call :uninstall_log "npm -g @anthropic-ai/claude-code (不可还原)"
        REM NPM_PATH 同上,用延迟展开取值
        if "%DRYRUN%"=="0" call "!NPM_PATH!" uninstall -g @anthropic-ai/claude-code >nul 2>&1
        if "%DRYRUN%"=="0" call :log "  [ OK ] npm 卸载已执行(若未安装则为空操作)"
        if "%DRYRUN%"=="0" call :uninstall_log "npm -g @anthropic-ai/claude-code (不可还原)"
    ) else (
        call :log "  [跳过] 未检测到 npm"
    )
    REM 3a2. pnpm / yarn / bun 全局安装  同样用全路径调用,输入接到 nul 防它们停下来等回答
    call :resolve_path pnpm PNPM_PATH
    if defined PNPM_PATH (
        if "%DRYRUN%"=="1" call :log "  [预演] 将 pnpm 卸载 @anthropic-ai/claude-code (跳过)"
        if "%DRYRUN%"=="1" call :uninstall_log "pnpm -g @anthropic-ai/claude-code (不可还原)"
        if "%DRYRUN%"=="0" call "!PNPM_PATH!" remove -g @anthropic-ai/claude-code <nul >nul 2>&1
        if "%DRYRUN%"=="0" call :log "  [ OK ] pnpm 卸载已执行(若未安装则为空操作)"
        if "%DRYRUN%"=="0" call :uninstall_log "pnpm -g @anthropic-ai/claude-code (不可还原)"
    )
    call :resolve_path yarn YARN_PATH
    if defined YARN_PATH (
        if "%DRYRUN%"=="1" call :log "  [预演] 将 yarn 卸载 @anthropic-ai/claude-code (跳过)"
        if "%DRYRUN%"=="1" call :uninstall_log "yarn -g @anthropic-ai/claude-code (不可还原)"
        if "%DRYRUN%"=="0" call "!YARN_PATH!" global remove @anthropic-ai/claude-code <nul >nul 2>&1
        if "%DRYRUN%"=="0" call :log "  [ OK ] yarn 卸载已执行(若未安装则为空操作)"
        if "%DRYRUN%"=="0" call :uninstall_log "yarn -g @anthropic-ai/claude-code (不可还原)"
    )
    call :resolve_path bun BUN_PATH
    if defined BUN_PATH (
        if "%DRYRUN%"=="1" call :log "  [预演] 将 bun 卸载 @anthropic-ai/claude-code (跳过)"
        if "%DRYRUN%"=="1" call :uninstall_log "bun -g @anthropic-ai/claude-code (不可还原)"
        if "%DRYRUN%"=="0" call "!BUN_PATH!" remove -g @anthropic-ai/claude-code <nul >nul 2>&1
        if "%DRYRUN%"=="0" call :log "  [ OK ] bun 卸载已执行(若未安装则为空操作)"
        if "%DRYRUN%"=="0" call :uninstall_log "bun -g @anthropic-ai/claude-code (不可还原)"
    )
    REM 3b. winget 安装的 CLI  WINGET_PATH 已在 [2/9] 解析,这里复用
    if defined WINGET_PATH (
        if "%DRYRUN%"=="1" call :log "  [预演] 将 winget 卸载 CLI Anthropic.ClaudeCode (跳过)"
        if "%DRYRUN%"=="1" call :uninstall_log "winget Anthropic.ClaudeCode (不可还原)"
        if "%DRYRUN%"=="0" "%WINGET_PATH%" uninstall --id Anthropic.ClaudeCode -e --silent --accept-source-agreements >nul 2>&1
        if "%DRYRUN%"=="0" call :log "  [ OK ] 已尝试 winget 卸载 CLI Anthropic.ClaudeCode (不可还原)"
        if "%DRYRUN%"=="0" call :uninstall_log "winget Anthropic.ClaudeCode (不可还原)"
    )
    REM 3c. 原生安装器(irm install.ps1)的二进制和数据
    call :safe_del  "%USERPROFILE%\.local\bin\claude.exe"   "CLI 原生二进制 (.local\bin\claude.exe)"
    call :safe_rmdir "%USERPROFILE%\.local\share\claude"     "CLI 原生数据目录 (.local\share\claude)"
    call :safe_rmdir "%USERPROFILE%\.claude\local"           "CLI 旧版本本地 npm 安装 (.claude\local)"
)
echo.

REM ============================================================
REM   [4/9] 清理 Claude Code (CLI) 配置/缓存 (保留 projects)
REM ============================================================
call :stamp
call :section "[4/9] 清理 Claude Code (CLI) 配置/缓存"

REM Windows 上的 CLI 大缓存(各项目 MCP 服务日志),三档都先清
call :safe_rmdir "%LOCALAPPDATA%\claude-cli-nodejs" "CLI 缓存目录 claude-cli-nodejs (Windows特有)"

if not exist "%USERPROFILE%\.claude\" (
    call :log "  [跳过] 未发现 %USERPROFILE%\.claude 目录"
    goto after_claude_dir
)

if "%MODE%"=="reset" (
    REM --- 彻底重置：删除 .claude 下除 projects 外的一切(含隐藏文件) ---
    call :log "  [信息] 彻底重置：清空 .claude,仅保留 projects"
    call :reset_purge_claude
) else (
    REM --- 安全清理 / 完全清理：仅清缓存型/可重建状态,保留用户数据 ---
    call :safe_rmdir "%USERPROFILE%\.claude\shell-snapshots" ".claude\shell-snapshots (shell快照缓存)"
    call :safe_rmdir "%USERPROFILE%\.claude\telemetry"       ".claude\telemetry (本地遥测缓存)"
    call :safe_rmdir "%USERPROFILE%\.claude\statsig"         ".claude\statsig (策略开关缓存)"
    call :safe_rmdir "%USERPROFILE%\.claude\sessions"        ".claude\sessions (会话缓存)"
    call :safe_rmdir "%USERPROFILE%\.claude\session-env"     ".claude\session-env (会话环境)"
    call :safe_rmdir "%USERPROFILE%\.claude\ide"             ".claude\ide (IDE桥文件)"
    call :safe_rmdir "%USERPROFILE%\.claude\file-history"    ".claude\file-history (编辑器历史缓存)"
    call :safe_rmdir "%USERPROFILE%\.claude\backups"         ".claude\backups (配置滚动备份)"
    call :safe_rmdir "%USERPROFILE%\.claude\todos"           ".claude\todos (任务清单缓存)"
    call :safe_rmdir "%USERPROFILE%\.claude\debug"           ".claude\debug (调试日志)"
    call :safe_del   "%USERPROFILE%\.claude\.last-cleanup"   ".claude\.last-cleanup (清理时间戳)"
    call :safe_del   "%USERPROFILE%\.claude\stats-cache.json" ".claude\stats-cache.json (统计缓存)"
    if "%MODE%"=="full" (
        REM 完全清理：仅删会话历史/统计,但保留 CLAUDE.md/settings/凭证/commands等用户数据
        call :safe_del "%USERPROFILE%\.claude\history.jsonl" ".claude\history.jsonl (输入历史)"
    )
)
:after_claude_dir

REM .claude.json 及其备份(家目录)
if "%MODE%"=="reset" (
    call :safe_del "%USERPROFILE%\.claude.json"        ".claude.json (CLI 全局状态/配置)"
    call :safe_del "%USERPROFILE%\.claude.json.backup" ".claude.json.backup (配置备份)"
    for /f "delims=" %%B in ('dir /a /b "%USERPROFILE%\.claude.json.bak-*" 2^>nul') do call :safe_del "%USERPROFILE%\%%B" "%%B (配置备份)"
) else (
    REM cache/full 保留 .claude.json 本身,仅清理冗余备份
    call :safe_del "%USERPROFILE%\.claude.json.backup" ".claude.json.backup (配置备份)"
    for /f "delims=" %%B in ('dir /a /b "%USERPROFILE%\.claude.json.bak-*" 2^>nul') do call :safe_del "%USERPROFILE%\%%B" "%%B (配置备份)"
)

REM XDG 风格目录(部分用户会设置 CLAUDE_CONFIG_DIR/XDG 才存在)
if "%MODE%"=="reset" (
    call :safe_rmdir "%USERPROFILE%\.config\claude" ".config\claude (XDG配置)"
)
call :safe_rmdir "%USERPROFILE%\.cache\claude" ".cache\claude (XDG缓存)"
echo.

REM ============================================================
REM   [5/9] 清理 Claude 桌面端用户数据(%APPDATA%\Claude 等)
REM ============================================================
call :stamp
call :section "[5/9] 清理 Claude 桌面端用户数据"

if "%MODE%"=="cache" (
    REM 仅删除缓存型子目录,保留登录态(Local Storage/Network/Cookies/IndexedDB)与 MCP 配置
    call :clean_desktop_cache "%APPDATA%\Claude"
) else if "%MODE%"=="full" (
    REM 完全清理：仅保留 claude_desktop_config.json,删除其余顶层项
    if exist "%APPDATA%\Claude\" (
        call :log "  [信息] 完全清理：保留 claude_desktop_config.json,删除其余所有顶层项"
        call :full_purge_appdata
    ) else (
        call :log "  [跳过] 未发现 %APPDATA%\Claude"
    )
) else (
    REM 彻底重置：连根删
    call :safe_rmdir "%APPDATA%\Claude"  "桌面端用户数据 %APPDATA%\Claude (含MCP配置/缓存/可能的Cowork子文件)"
)

REM 桌面端可能的其他数据/缓存位置(三档都先动,因为属于纯缓存)
call :safe_rmdir "%LOCALAPPDATA%\Claude"        "桌面端备用缓存 %LOCALAPPDATA%\Claude"
REM MSIX 沙箱数据区(仅完全/重置力度;商店版才存在)
if not "%MODE%"=="cache" (
    for /f "delims=" %%P in ('dir /a:d /b "%LOCALAPPDATA%\Packages" 2^>nul ^| findstr /i /b /c:"Claude_" /c:"AnthropicPBC.Claude_"') do call :safe_rmdir "%LOCALAPPDATA%\Packages\%%P" "MSIX沙箱数据 Packages\%%P"
)
echo.

REM ============================================================
REM   [6/9] 清理桌面端程序目录与临时文件(仅 完全/重置)
REM ============================================================
call :stamp
call :section "[6/9] 清理桌面端程序目录与临时文件"
if "%MODE%"=="cache" (
    call :log "  [跳过] 安全清理力度不删程序目录"
) else (
    call :safe_rmdir "%LOCALAPPDATA%\AnthropicClaude" "桌面端安装目录 AnthropicClaude (Squirrel)"
    REM Squirrel 临时目录是对应应用工厂,必须确认含 Claude 命名时才动:此处只删名含 Claude 临时项
    for /f "delims=" %%T in ('dir /a /b "%TEMP%\Claude*" 2^>nul') do (
        if exist "%TEMP%\%%T\" ( call :safe_rmdir "%TEMP%\%%T" "临时文件 %%T (目录)" ) else ( call :safe_del "%TEMP%\%%T" "临时文件 %%T (文件)" )
    )
    REM WindowsApps 执行别名(可能劫持 claude 命令)
    call :safe_del "%LOCALAPPDATA%\Microsoft\WindowsApps\claude.exe" "WindowsApps 执行别名 claude.exe"
)
echo.

REM ============================================================
REM   [7/9] 清理快捷方式与启动项
REM ============================================================
call :stamp
call :section "[7/9] 清理快捷方式与启动项"
if "%MODE%"=="cache" (
    call :log "  [跳过] 安全清理力度不删快捷方式/启动项"
) else (
    call :safe_del   "%USERPROFILE%\Desktop\Claude.lnk" "桌面快捷方式 Claude.lnk"
    call :safe_del   "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Claude.lnk" "开始菜单快捷方式 Claude.lnk"
    call :safe_rmdir "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Anthropic" "开始菜单 Anthropic 文件夹"
    call :safe_del   "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Claude.lnk" "启动文件夹快捷方式 Claude.lnk"
    if "%IS_ADMIN%"=="1" (
        call :safe_del   "%ALLUSERSPROFILE%\Microsoft\Windows\Start Menu\Programs\Claude.lnk" "全局开始菜单 Claude.lnk"
        call :safe_rmdir "%ALLUSERSPROFILE%\Microsoft\Windows\Start Menu\Programs\Anthropic" "全局开始菜单 Anthropic 文件夹"
    )
)
echo.

REM ============================================================
REM   [8/9] 清理注册表残留(仅 完全/重置;保留企业策略键)
REM ============================================================
call :stamp
call :section "[8/9] 清理注册表残留"
if "%MODE%"=="cache" (
    call :log "  [跳过] 安全清理力度不动注册表"
) else (
    call :reg_del "HKCU\Software\Anthropic"          "HKCU Anthropic 配置键"
    call :reg_del "HKCU\Software\Classes\claude"     "HKCU claude:// 协议处理器"
    call :reg_del "HKCU\Software\Classes\claude-cli" "HKCU claude-cli:// 协议处理器"
    REM 浏览器里登记的 Native Messaging 有两份:桌面端一份,Claude Code 一份;先查有没有,没有就不进 reg_del,免得把跳过数撑大
    for %%B in ("Google\Chrome" "Microsoft\Edge" "BraveSoftware\Brave-Browser" "Chromium" "Vivaldi" "Opera Software\Opera Stable" "ArcBrowser\Arc") do (
        reg query "HKCU\Software\%%~B\NativeMessagingHosts\com.anthropic.claude_browser_extension" >nul 2>&1 && call :reg_del "HKCU\Software\%%~B\NativeMessagingHosts\com.anthropic.claude_browser_extension" "浏览器登记 %%~B 桌面端"
        reg query "HKCU\Software\%%~B\NativeMessagingHosts\com.anthropic.claude_code_browser_extension" >nul 2>&1 && call :reg_del "HKCU\Software\%%~B\NativeMessagingHosts\com.anthropic.claude_code_browser_extension" "浏览器登记 %%~B Claude Code"
    )
    REM 智能删除 卸载项(按 DisplayName/Publisher 匹配),启动项 Run 内键值;严格保留企业策略键
    call :log "  [信息] 智能扫描卸载项与启动项 (保留 HKLM\SOFTWARE\Policies\Anthropic 企业策略)"
    if "%DRYRUN%"=="1" call :log "  [预演] 将智能扫描并删除卸载项/Run键值 (跳过)"
    if "%DRYRUN%"=="1" call :backup_log "[Dry] REG  -- SMART_SCAN -- 将智能扫描卸载项与Run启动值并删除"
    REM 删除前先备份(只在真实执行时备)
    if "%DO_BACKUP%"=="1" if "%DRYRUN%"=="0" call :backup_smart_reg
    if "%DRYRUN%"=="0" powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "$roots=@('HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall','HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall');" ^
      "foreach($r in $roots){ if(Test-Path $r){ Get-ChildItem $r -ErrorAction SilentlyContinue | ForEach-Object { $p=Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue; if($p -and ($p.DisplayName -like '*Claude*' -and $p.Publisher -like '*Anthropic*')){ try{ Remove-Item $_.PSPath -Recurse -Force -ErrorAction Stop; Write-Output ('uninstall-key-removed: '+$p.DisplayName) }catch{} } } } }" ^
      "foreach($rk in @('HKCU:\Software\Microsoft\Windows\CurrentVersion\Run','HKLM:\Software\Microsoft\Windows\CurrentVersion\Run')){ if(Test-Path $rk){ $k=Get-Item $rk; foreach($n in $k.GetValueNames()){ $v=[string]$k.GetValue($n); if($v -match 'AnthropicClaude' -or $v -match '\\WindowsApps\\Claude_' -or $v -match '\\Claude\\Claude\.exe'){ try{ Remove-ItemProperty -Path $rk -Name $n -Force -ErrorAction Stop; Write-Output ('run-value-removed: '+$n+' = '+$v) }catch{} } } } }" >> "%LOG_FILE%" 2>&1
    call :log "  [ OK ] 注册表清理已完成 (详情见日志文件)"
    REM 智能扫描备份的真实文件数:用 dir 重新计数赋回 BK_REG_SEQ(PowerShell 进程隔离无法回传计数)
    if "%DO_BACKUP%"=="1" if "%DRYRUN%"=="0" call :recount_reg_backups
)
echo.

REM ============================================================
REM   [9/9] 验证与汇总
REM ============================================================
call :stamp
call :section "[9/9] 验证与汇总"

REM 验证 projects 是否仍保留
if exist "%USERPROFILE%\.claude\projects\" (
    set /a PROJ_CNT=0
    for /d %%D in ("%USERPROFILE%\.claude\projects\*") do set /a PROJ_CNT+=1
    call :log "  [ OK ] 项目目录已保留：%USERPROFILE%\.claude\projects (共 !PROJ_CNT! 个项目)"
) else (
    call :log "  [信息] 未发现项目目录(可能原本就没有,或选择了彻底重置且原本为空)"
)

REM 验证 claude 命令是否还在 PATH(提示性,不自动改 PATH)
where claude >nul 2>&1
if not errorlevel 1 (
    call :log "  [警告] PATH 中仍能找到 'claude' 命令,可能还有其他安装或 WindowsApps 别名;请重开终端核对。"
) else (
    call :log "  [ OK ] PATH 中无 'claude' 命令"
)

REM 写备份说明文件尾巴(刷新时间戳后再写,确保"结束时间"是真实结束时间)
call :stamp
call :finish_backup

call :rawlog "------------------------------------------------------------"
call :rawlog "结束时间(北京时间): %BJ_NOW%"
call :rawlog "已删除: %REMOVED%  已跳过(不存在/受保护/备份失败拒删): %SKIPPED%  失败: %FAILED%"
call :rawlog "备份成功: %BK_OK%  备份失败: %BK_FAIL%  说明文件写失败: %BK_LOG_FAIL%  注册表导出: %BK_REG_SEQ%"
call :rawlog "============================================================"

echo.
echo ============================================================
echo   清理完成^^!
echo ============================================================
echo     已删除项：%REMOVED%
echo     已跳过项：%SKIPPED%   (不存在或被安全校验保护)
echo     失败项：%FAILED%   (可能文件被占用,可重启后再试)
if "%DO_BACKUP%"=="1" (
    echo.
    echo   [备份汇总]
    echo     备份成功：%BK_OK%
    echo     备份失败：%BK_FAIL%
    echo     注册表导出：%BK_REG_SEQ% 个 .reg 文件
    echo     说明文件写失败：%BK_LOG_FAIL%  ^(大于0表示磁盘可能满了^)
    echo     备份目录：%BACKUP_DIR%
    echo     备份说明：%BACKUP_NOTES%
)
echo.
echo     日志文件：%LOG_FILE%
echo.
echo   提示：
echo     1. 安装桌面端：https://claude.ai/download
echo     2. 安装 CLI ：npm install -g @anthropic-ai/claude-code
echo                  或原生安装  irm https://claude.ai/install.ps1 ^| iex
echo     3. 如有"失败项",多为程序仍在运行占用,重启电脑后再次运行本脚本即可
if "%DO_BACKUP%"=="1" (
    echo     4. 如需还原,请查看 "%BACKUP_NOTES%" 中的还原指引
)
echo.

goto the_end

REM ============================================================
REM   子程序
REM ============================================================

REM ---- 刷新北京时间变量 %BJ_NOW% ----
:stamp
set "BJ_NOW="
for /f "usebackq delims=" %%T in (`powershell -NoProfile -Command "[System.TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow,'China Standard Time').ToString('yyyy-MM-dd HH:mm:ss')" 2^>nul`) do set "BJ_NOW=%%T"
if not defined BJ_NOW set "BJ_NOW=%DATE% %TIME%"
goto :eof

REM ---- 分节标题(屏幕+日志) ----
:section
echo === %~1 ===
call :rawlog ""
call :rawlog "=== %~1 ==="
goto :eof

REM ---- 普通日志(屏幕+文件) ----
:log
echo(%~1
>>"%LOG_FILE%" echo [%BJ_NOW%] %~1
goto :eof

REM ---- 仅写文件的原始日志 ----
:rawlog
>>"%LOG_FILE%" echo [%BJ_NOW%] %~1
goto :eof

REM ============================================================
REM   安全删除目录  :safe_rmdir  目标  描述
REM   三重防误删校验：1)非空 2)在已知安全根下 3)路径含 claude/anthropic
REM   备份策略：DO_BACKUP=1 时先备份;备份失败拒绝删除以保护数据
REM ============================================================
:safe_rmdir
set "_T=%~1"
set "_D=%~2"
if not defined _T ( call :log "  [拒绝] 目标为空,拒绝删除: %_D%" & set /a SKIPPED+=1 & goto :eof )
call :validate_path "%_T%"
if errorlevel 1 ( call :log "  [拒绝] 路径未通过安全校验,拒绝删除: %_T%" & set /a SKIPPED+=1 & goto :eof )
if not exist "%_T%\" if not exist "%_T%" ( set /a SKIPPED+=1 & goto :eof )

REM 第1步:备份(DryRun 时 backup_dir 只写说明文件不真复制)
if "%DO_BACKUP%"=="1" call :backup_dir "%_T%" "%_D%"
REM 第2步:仅在真实执行模式下,若备份失败则拒绝删除
if "%DO_BACKUP%"=="1" if not "%DRYRUN%"=="1" if errorlevel 1 ( call :log "  [跳删] 备份失败,跳过删除以保护数据: %_D%" & call :rawlog "         路径: %_T%" & set /a SKIPPED+=1 & goto :eof )

REM 第3步:DryRun 分支
if "%DRYRUN%"=="1" ( call :log "  [预演] 将删除目录: %_D%" & call :rawlog "         路径: %_T%" & set /a REMOVED+=1 & goto :eof )

REM 第4步:真实删除
rd /s /q "%_T%" >nul 2>&1
if exist "%_T%" (
    call :log "  [失败] 删除失败(可能被占用/无权限): %_D%"
    call :rawlog "         路径: %_T%"
    set /a FAILED+=1
) else (
    call :log "  [ OK ] 已删除: %_D%"
    call :rawlog "         路径: %_T%"
    set /a REMOVED+=1
)
goto :eof

REM ============================================================
REM   安全删除文件  :safe_del  目标  描述
REM ============================================================
:safe_del
set "_T=%~1"
set "_D=%~2"
if not defined _T ( call :log "  [拒绝] 目标为空,拒绝删除: %_D%" & set /a SKIPPED+=1 & goto :eof )
call :validate_path "%_T%"
if errorlevel 1 ( call :log "  [拒绝] 路径未通过安全校验,拒绝删除: %_T%" & set /a SKIPPED+=1 & goto :eof )
if not exist "%_T%" ( set /a SKIPPED+=1 & goto :eof )

if "%DO_BACKUP%"=="1" call :backup_file "%_T%" "%_D%"
if "%DO_BACKUP%"=="1" if not "%DRYRUN%"=="1" if errorlevel 1 ( call :log "  [跳删] 备份失败,跳过删除以保护数据: %_D%" & call :rawlog "         路径: %_T%" & set /a SKIPPED+=1 & goto :eof )

if "%DRYRUN%"=="1" ( call :log "  [预演] 将删除文件: %_D%" & call :rawlog "         路径: %_T%" & set /a REMOVED+=1 & goto :eof )

del /f /q "%_T%" >nul 2>&1
if exist "%_T%" (
    call :log "  [失败] 删除失败(可能被占用/无权限): %_D%"
    call :rawlog "         路径: %_T%"
    set /a FAILED+=1
) else (
    call :log "  [ OK ] 已删除: %_D%"
    call :rawlog "         路径: %_T%"
    set /a REMOVED+=1
)
goto :eof

REM ============================================================
REM   路径安全校验  :validate_path  路径   (errorlevel 0=通过 1=拒绝)
REM   四重校验:安全根 + keyword + 长度 + 路径遍历/UNC
REM ============================================================
:validate_path
set "_V=%~1"
if not defined _V exit /b 1
REM 1) 必须在已知安全根开头(防空变量退化成 \xxx 误删)
echo(%_V%| findstr /b /i /c:"%USERPROFILE%" /c:"%LOCALAPPDATA%" /c:"%APPDATA%" /c:"%ALLUSERSPROFILE%" /c:"%TEMP%" /c:"%ProgramData%" >nul 2>&1
if errorlevel 1 exit /b 1
REM 2) 必须包含 claude 或 anthropic(防误删与 Claude 无关的目录)
echo(%_V%| findstr /i /c:"claude" /c:"anthropic" >nul 2>&1
if errorlevel 1 exit /b 1
REM 3) 总长度 > 12(防盘符根之类极短路径)
if "%_V:~12,1%"=="" exit /b 1
REM 4) 禁止路径遍历(..)与 UNC(\\) (防御深度)
echo(%_V%| findstr /c:".." >nul 2>&1
if not errorlevel 1 exit /b 1
if "%_V:~0,2%"=="\\" exit /b 1
exit /b 0

REM ============================================================
REM   清理桌面端纯缓存子目录(cache 力度用)  :clean_desktop_cache  根目录
REM ============================================================
:clean_desktop_cache
set "_R=%~1"
if not exist "%_R%\" ( call :log "  [跳过] 未发现 %_R%" & goto :eof )
for %%C in (Cache "Code Cache" GPUCache DawnCache DawnGraphiteCache DawnWebGPUCache ShaderCache "Service Worker" blob_storage Crashpad "Shared Dictionary" sentry) do (
    call :safe_rmdir "%_R%\%%~C" "桌面端缓存 %%~C"
)
goto :eof

REM ============================================================
REM   :reset_purge_claude  彻底重置:删 .claude 下除 projects 外一切
REM   循环用 DisableDelayedExpansion,确保含 ! 的文件/目录名不被延迟展开吃掉
REM   导致漏删;endlocal 把循环内累加的计数带回(否则 setlocal 作用域丢弃)
REM ============================================================
:reset_purge_claude
setlocal DisableDelayedExpansion
for /f "delims=" %%I in ('dir /a /b "%USERPROFILE%\.claude" 2^>nul') do (
    if /i not "%%I"=="projects" (
        if exist "%USERPROFILE%\.claude\%%I\" (
            call :safe_rmdir "%USERPROFILE%\.claude\%%I" ".claude\%%I (目录)"
        ) else (
            call :safe_del   "%USERPROFILE%\.claude\%%I" ".claude\%%I (文件)"
        )
    )
)
endlocal & set "REMOVED=%REMOVED%" & set "SKIPPED=%SKIPPED%" & set "FAILED=%FAILED%" & set "BK_OK=%BK_OK%" & set "BK_FAIL=%BK_FAIL%" & set "BK_LOG_FAIL=%BK_LOG_FAIL%"
goto :eof

REM ============================================================
REM   :full_purge_appdata  完全清理:删 %APPDATA%\Claude 下除配置外顶层项
REM   同样 DisableDelayedExpansion 防含 ! 名漏删,并带回计数
REM ============================================================
:full_purge_appdata
setlocal DisableDelayedExpansion
for /f "delims=" %%I in ('dir /a /b "%APPDATA%\Claude" 2^>nul') do (
    if /i not "%%I"=="claude_desktop_config.json" (
        if exist "%APPDATA%\Claude\%%I\" (
            call :safe_rmdir "%APPDATA%\Claude\%%I" "Claude\%%I (目录)"
        ) else (
            call :safe_del   "%APPDATA%\Claude\%%I" "Claude\%%I (文件)"
        )
    )
)
endlocal & set "REMOVED=%REMOVED%" & set "SKIPPED=%SKIPPED%" & set "FAILED=%FAILED%" & set "BK_OK=%BK_OK%" & set "BK_FAIL=%BK_FAIL%" & set "BK_LOG_FAIL=%BK_LOG_FAIL%"
goto :eof

REM ============================================================
REM   注册表键删除(含智能略过与日志)  :reg_del  键  描述
REM ============================================================
:reg_del
set "_K=%~1"
set "_KD=%~2"
reg query "%_K%" >nul 2>&1
if errorlevel 1 ( set /a SKIPPED+=1 & goto :eof )

REM 备份注册表键(DryRun 时只写说明文件)
if "%DO_BACKUP%"=="1" call :backup_reg "%_K%" "%_KD%"
if "%DO_BACKUP%"=="1" if not "%DRYRUN%"=="1" if errorlevel 1 ( call :log "  [跳删] 备份失败,跳过删除注册表键以保护数据: %_KD%" & set /a SKIPPED+=1 & goto :eof )

if "%DRYRUN%"=="1" ( call :log "  [预演] 将删除注册表键: %_KD% (%_K%)" & set /a REMOVED+=1 & goto :eof )
reg delete "%_K%" /f >nul 2>&1
if errorlevel 1 (
    call :log "  [失败] 注册表键删除失败(可能需管理员): %_KD%"
    set /a FAILED+=1
) else (
    call :log "  [ OK ] 已删除注册表键: %_KD% (%_K%)"
    set /a REMOVED+=1
)
goto :eof

REM ============================================================
REM   备份功能 子程序
REM ============================================================

REM ---- :init_backup  建立备份目录并写说明文件头 ----
REM   防御要点:
REM     (a) 二次 chcp 936 防中途代码页被改导致中文乱码
REM     (b) 同名目录冲突时自动加 RANDOM 后缀
REM     (c) 创建后立即做"可写性自测",失败立刻 DO_BACKUP=0 并告知用户
REM     (d) icacls 断继承,仅本人/SYSTEM/Admins,防 .reg 明文凭证被同机其他用户读
REM     (e) 调用 prune_old_backups 清理超过 BK_KEEP_COUNT 份的旧备份
REM     (f) 一切就绪后 BK_INIT_OK=1,backup_dir/file/reg 才肯工作
:init_backup
if "%DO_BACKUP%"=="0" goto :eof
chcp 936 >nul 2>&1
call :stamp
set "BACKUP_ROOT=%SCRIPT_DIR%backups"
set "BACKUP_DIR=%BACKUP_ROOT%\claude-backup-%BJ_FILE%"
REM 同名目录冲突保护(一秒内连跑两次)
if exist "%BACKUP_DIR%" set "BACKUP_DIR=%BACKUP_DIR%-r%RANDOM%"
set "BACKUP_FILES=%BACKUP_DIR%\files"
set "BACKUP_REG_DIR=%BACKUP_DIR%\registry"
set "BACKUP_NOTES=%BACKUP_DIR%\备份说明.txt"
if not exist "%BACKUP_ROOT%" mkdir "%BACKUP_ROOT%" >nul 2>&1
if not exist "%BACKUP_DIR%" mkdir "%BACKUP_DIR%" >nul 2>&1
if not exist "%BACKUP_FILES%" mkdir "%BACKUP_FILES%" >nul 2>&1
if not exist "%BACKUP_REG_DIR%" mkdir "%BACKUP_REG_DIR%" >nul 2>&1
if not exist "%BACKUP_DIR%" (
    call :log "  [警告] 备份目录创建失败,本次将关闭备份: %BACKUP_DIR%"
    set "DO_BACKUP=0"
    if /i "%MODE%"=="full"  goto backup_unavailable_fatal
    if /i "%MODE%"=="reset" goto backup_unavailable_fatal
    goto :eof
)
REM 可写性自测(防 mkdir 成功但实际无写权限)
echo wtest>"%BACKUP_DIR%\.wtest" 2>nul
if not exist "%BACKUP_DIR%\.wtest" (
    call :log "  [警告] 备份目录不可写,本次将关闭备份: %BACKUP_DIR%"
    set "DO_BACKUP=0"
    if /i "%MODE%"=="full"  goto backup_unavailable_fatal
    if /i "%MODE%"=="reset" goto backup_unavailable_fatal
    goto :eof
)
del /f /q "%BACKUP_DIR%\.wtest" >nul 2>&1
REM 权限加固:断继承,仅本人/SYSTEM/Admins可读写
REM   (.reg 文件可能含敏感凭证,默认权限可能被同机其他用户读)
icacls "%BACKUP_DIR%" /inheritance:r /grant:r "%USERNAME%:F" "SYSTEM:F" "Administrators:F" >>"%LOG_FILE%" 2>&1
REM 清理超过保留份数的旧备份(默认 5 份)
call :prune_old_backups
REM 说明文件文件头(GBK 编码,与脚本一致)
> "%BACKUP_NOTES%" echo ============================================================
>>"%BACKUP_NOTES%" echo  Claude 清理脚本 - 备份说明
>>"%BACKUP_NOTES%" echo ============================================================
>>"%BACKUP_NOTES%" echo  本次备份时间(北京时间): %BJ_NOW%
>>"%BACKUP_NOTES%" echo  清理模式               : %MODE% (%MODE_DESC%)
>>"%BACKUP_NOTES%" echo  预演模式(DryRun)       : %DRYRUN%  (1=只演示不执行)
>>"%BACKUP_NOTES%" echo  管理员                  : %IS_ADMIN%  (1=是 0=否)
>>"%BACKUP_NOTES%" echo  电脑/用户               : %COMPUTERNAME% / %USERNAME%
>>"%BACKUP_NOTES%" echo  备份目录(绝对路径)     : %BACKUP_DIR%
>>"%BACKUP_NOTES%" echo  主清理日志             : %LOG_FILE%
>>"%BACKUP_NOTES%" echo ============================================================
>>"%BACKUP_NOTES%" echo.
>>"%BACKUP_NOTES%" echo [目录结构]
>>"%BACKUP_NOTES%" echo   files\        文件/目录备份,按原绝对路径相对结构镜像存放
>>"%BACKUP_NOTES%" echo                 例如 C:\Users\xxx\.claude\sessions
>>"%BACKUP_NOTES%" echo                 备份后位置 files\C\Users\xxx\.claude\sessions
>>"%BACKUP_NOTES%" echo   registry\     注册表备份,每个删除的键导出为 .reg 文件
>>"%BACKUP_NOTES%" echo   备份说明.txt  本文件(详细备份记录与还原指引)
>>"%BACKUP_NOTES%" echo.
>>"%BACKUP_NOTES%" echo [如何还原]
>>"%BACKUP_NOTES%" echo  1. 还原目录(整个目录递归还原)：
>>"%BACKUP_NOTES%" echo     robocopy "[备份目录]" "[原目录]" /E /COPY:DAT
>>"%BACKUP_NOTES%" echo  2. 还原单个文件：
>>"%BACKUP_NOTES%" echo     copy /Y "[备份位置]" "[原位置]"
>>"%BACKUP_NOTES%" echo  3. 还原注册表键(双击 .reg 文件 或 执行)：
>>"%BACKUP_NOTES%" echo     reg import "%BACKUP_REG_DIR%\[序号]-[键名].reg"
>>"%BACKUP_NOTES%" echo.
>>"%BACKUP_NOTES%" echo [敏感数据警告]
>>"%BACKUP_NOTES%" echo  registry\ 内的 .reg 文件以明文导出 Anthropic 注册表键,
>>"%BACKUP_NOTES%" echo  可能含 API token / 登录凭证 / OAuth 缓存等敏感信息。
>>"%BACKUP_NOTES%" echo  本备份目录已通过 icacls 设置仅本人/SYSTEM/Administrators 可读,
>>"%BACKUP_NOTES%" echo  但仍建议:确认无需还原后及时删除整个 %BACKUP_DIR% 目录。
>>"%BACKUP_NOTES%" echo.
>>"%BACKUP_NOTES%" echo [不可还原项 - 卸载类操作]
>>"%BACKUP_NOTES%" echo  下列卸载操作只删除程序文件本身,本备份无法捕获;
>>"%BACKUP_NOTES%" echo  如需恢复请重新安装(本文件下方"详细备份记录"会列出实际触发的卸载操作)：
>>"%BACKUP_NOTES%" echo    桌面端 : https://claude.ai/download
>>"%BACKUP_NOTES%" echo    CLI    : npm install -g @anthropic-ai/claude-code
>>"%BACKUP_NOTES%" echo             或 irm https://claude.ai/install.ps1 ^| iex
>>"%BACKUP_NOTES%" echo.
>>"%BACKUP_NOTES%" echo ============================================================
>>"%BACKUP_NOTES%" echo  详细备份记录 (时间戳 -- 类型 -- 结果 -- 描述 -- 路径)
>>"%BACKUP_NOTES%" echo ============================================================
call :log "  [信息] 已建立备份目录: %BACKUP_DIR%"
call :log "  [信息] 备份说明文件 : %BACKUP_NOTES%"
REM 一切就绪,标记备份初始化成功(safe_*/backup_* 子程序据此放行)
set "BK_INIT_OK=1"
goto :eof

REM ---- :backup_unavailable_fatal  破坏性力度但备份不可用时的中止出口 ----
REM   防御:用户看到"备份已开启"却因目录不可建/不可写降级,full/reset 这类不可逆
REM   删除若无备份继续=删错就客诉;故强制中止,让用户明确选择(换可写目录或显式 /nobackup)再跑
:backup_unavailable_fatal
call :log "  [致命] 当前为 %MODE% 力度(破坏性删除),但备份目录不可用,为防不可逆误删已中止本次清理。"
call :log "         如确认无需备份直接清理,请加 /nobackup 参数重跑;或换一个可写目录再跑。"
goto fatal

REM ---- :backup_log  追加一行到备份说明.txt(用 -- 分隔,避免 cmd 转义陷阱) ----
REM   写失败时累加 BK_LOG_FAIL,便于最终统计盘满/权限丢失情况
:backup_log
if "%DO_BACKUP%"=="0" goto :eof
if not defined BACKUP_NOTES goto :eof
REM [011] 防"此时不应有 )"闪退根因2:本函数 %~1 的描述常含字面括号(如 (不可还原)),
REM   原写法 (>>... echo %~1) 2>nul 把 %~1 放进 (...) 块,展开后第一个 ) 会提前闭合块,
REM   剩下的 ) 2>nul 就触发"此时不应有 )"闪退([2/9]卸载MSIX记日志时必现)。
REM   不能改用延迟展开 !var!:backup_log 在 reset/full 的 reset_purge_claude/
REM   full_purge_appdata 里是"延迟展开已关闭"(setlocal DisableDelayedExpansion)状态下被调用,
REM   那种状态下 !var! 不会展开。故最终去掉 (...) 块,直接 >> 重定向 + 裸 echo %~1:
REM   无块则括号不再参与块配对解析,彻底免疫闪退;%~1 百分号展开在延迟展开开/关两态都正常;
REM   写法与本文件 :rawlog 完全一致。原 (...)2>nul 的 errorlevel 侦测对"重定向打开失败"
REM   本就从不置位(已实测验证),属半摆设,去掉无实际损失。
>>"%BACKUP_NOTES%" echo [%BJ_NOW%] %~1
if errorlevel 1 set /a BK_LOG_FAIL+=1
goto :eof

REM ---- :path_to_backup  把绝对路径 X:\a\b 转成 BACKUP_FILES\X\a\b ----
REM   输出到 _BACKUP_TARGET 变量;失败时 _BACKUP_TARGET 为空
REM   防御:UNC 路径直接拒;含 ".." 直接拒(防爬出备份根)
:path_to_backup
set "_BACKUP_TARGET="
set "_PATH_IN=%~1"
if not defined _PATH_IN exit /b 1
if not defined BACKUP_FILES exit /b 1
REM 拒 UNC(\\server\share)
if "%_PATH_IN:~0,2%"=="\\" exit /b 1
REM 拒路径遍历 ..
echo(%_PATH_IN%| findstr /c:".." >nul 2>&1
if not errorlevel 1 exit /b 1
REM 必须是 X:\ 形式(第2字符为 ':' 第3字符为 '\')
if not "%_PATH_IN:~1,1%"==":" exit /b 1
if not "%_PATH_IN:~2,1%"=="\" exit /b 1
REM 取盘符(首字符)
set "_DRV=%_PATH_IN:~0,1%"
REM 去掉 "X:\" 前缀(前 3 个字符)
set "_REST=%_PATH_IN:~3%"
if not defined _REST set "_REST=__root__"
set "_BACKUP_TARGET=%BACKUP_FILES%\%_DRV%\%_REST%"
exit /b 0

REM ---- :backup_dir  源目录  描述 (errorlevel 0=成功 1=失败) ----
REM   防御:BK_INIT_OK 必须为 1(否则视为失败,触发上层"拒删"保护)
REM        robocopy 加 /XJ 排除 junction/symlink,防被链接到系统目录引发 DoS
:backup_dir
set "_BS=%~1"
set "_BD=%~2"
if "%DO_BACKUP%"=="0" exit /b 0
if not "%BK_INIT_OK%"=="1" exit /b 1
if not defined BACKUP_FILES exit /b 1
if not exist "%_BS%\" exit /b 0

if "%DRYRUN%"=="1" (
    call :backup_log "[Dry] DIR  -- WILL -- %_BD% -- %_BS%"
    exit /b 0
)

call :path_to_backup "%_BS%"
if not defined _BACKUP_TARGET (
    call :backup_log "[ERR] DIR  -- FAIL_TARGET -- %_BD% -- %_BS%"
    set /a BK_FAIL+=1
    exit /b 1
)
if not exist "%_BACKUP_TARGET%" mkdir "%_BACKUP_TARGET%" >nul 2>&1
robocopy "%_BS%" "%_BACKUP_TARGET%" /E /XJ /COPY:DAT /R:1 /W:1 /NFL /NDL /NJH /NJS /NC /NS /NP >nul 2>&1
REM robocopy 退出码 < 8 视为成功
if errorlevel 8 (
    call :backup_log "[ERR] DIR  -- FAIL_COPY -- %_BD% -- src=%_BS% -- dst=%_BACKUP_TARGET%"
    set /a BK_FAIL+=1
    exit /b 1
)
call :backup_log "[ OK] DIR  -- DONE -- %_BD% -- src=%_BS% -- dst=%_BACKUP_TARGET%"
set /a BK_OK+=1
exit /b 0

REM ---- :backup_file  源文件  描述 (errorlevel 0=成功 1=失败) ----
:backup_file
set "_BS=%~1"
set "_BD=%~2"
if "%DO_BACKUP%"=="0" exit /b 0
if not "%BK_INIT_OK%"=="1" exit /b 1
if not defined BACKUP_FILES exit /b 1
if not exist "%_BS%" exit /b 0
REM 若实为目录,改走 backup_dir(防误用)
if exist "%_BS%\" exit /b 0

if "%DRYRUN%"=="1" (
    call :backup_log "[Dry] FILE -- WILL -- %_BD% -- %_BS%"
    exit /b 0
)

call :path_to_backup "%_BS%"
if not defined _BACKUP_TARGET (
    call :backup_log "[ERR] FILE -- FAIL_TARGET -- %_BD% -- %_BS%"
    set /a BK_FAIL+=1
    exit /b 1
)
REM 创建父目录,失败立即返回
for %%P in ("%_BACKUP_TARGET%") do set "_BACKUP_PARENT=%%~dpP"
if not exist "%_BACKUP_PARENT%" mkdir "%_BACKUP_PARENT%" >nul 2>&1
if not exist "%_BACKUP_PARENT%" (
    call :backup_log "[ERR] FILE -- FAIL_MKPARENT -- %_BD% -- parent=%_BACKUP_PARENT%"
    set /a BK_FAIL+=1
    exit /b 1
)
copy /Y "%_BS%" "%_BACKUP_TARGET%" >nul 2>&1
if errorlevel 1 (
    call :backup_log "[ERR] FILE -- FAIL_COPY -- %_BD% -- src=%_BS% -- dst=%_BACKUP_TARGET%"
    set /a BK_FAIL+=1
    exit /b 1
)
call :backup_log "[ OK] FILE -- DONE -- %_BD% -- src=%_BS% -- dst=%_BACKUP_TARGET%"
set /a BK_OK+=1
exit /b 0

REM ---- :backup_reg  注册表键  描述 (errorlevel 0=成功 1=失败) ----
:backup_reg
set "_BK=%~1"
set "_BD=%~2"
if "%DO_BACKUP%"=="0" exit /b 0
if not "%BK_INIT_OK%"=="1" exit /b 1
if not defined BACKUP_REG_DIR exit /b 1
reg query "%_BK%" >nul 2>&1
if errorlevel 1 exit /b 0

if "%DRYRUN%"=="1" (
    call :backup_log "[Dry] REG  -- WILL -- %_BD% -- %_BK%"
    exit /b 0
)
set /a BK_REG_SEQ+=1
REM 把键名里的 \ 替换为 -,去冒号,以构造合法文件名
set "_RN=%_BK:\=-%"
set "_RN=%_RN::=%"
set "_RN=%_RN:/=-%"
REM 限制长度防 path 过长
set "_RN=%_RN:~0,160%"
set "_RF=%BACKUP_REG_DIR%\%BK_REG_SEQ%-%_RN%.reg"
reg export "%_BK%" "%_RF%" /y >nul 2>&1
if errorlevel 1 (
    call :backup_log "[ERR] REG  -- FAIL_EXPORT -- %_BD% -- %_BK%"
    set /a BK_FAIL+=1
    exit /b 1
)
call :backup_log "[ OK] REG  -- DONE -- %_BD% -- key=%_BK% -- file=%_RF%"
set /a BK_OK+=1
exit /b 0

REM ---- :backup_smart_reg  备份 8/9 段智能扫描会删的两类键 ----
REM   实现：用同一套筛选逻辑扫出来,逐个导出到 backup\registry
REM   注意：PowerShell 命令字符串里绝不出现 双引号/< > |,以免 cmd 当成重定向
:backup_smart_reg
if "%DO_BACKUP%"=="0" goto :eof
if not defined BACKUP_REG_DIR goto :eof
call :backup_log "[INFO] REG  -- SMART_SCAN_BEGIN -- 智能扫描卸载项与启动项 (备份阶段)"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$out='%BACKUP_REG_DIR%'; $idx=%BK_REG_SEQ%; $roots=@('HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall','HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall'); foreach($r in $roots){ if(Test-Path $r){ Get-ChildItem $r -ErrorAction SilentlyContinue | ForEach-Object { $p=Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue; if($p -and ($p.DisplayName -like '*Claude*' -and $p.Publisher -like '*Anthropic*')){ $idx++; $kp=$_.PSPath -replace '^Microsoft\.PowerShell\.Core\\Registry::',''; $kp=$kp -replace '^HKEY_CURRENT_USER','HKCU' -replace '^HKEY_LOCAL_MACHINE','HKLM'; $safe=$kp.Replace('\','-').Replace(':','-'); if($safe.Length -gt 160){$safe=$safe.Substring(0,160)}; $fn=Join-Path $out ($idx.ToString()+'-'+$safe+'.reg'); $null = & reg export $kp $fn /y 2>$null } } } }" >> "%LOG_FILE%" 2>&1
call :backup_log "[INFO] REG  -- SMART_SCAN_END   -- 智能扫描备份完成"
REM 注:Run 启动项内的"值"无法用 reg export 单独导出(只能导出整个键),为防覆盖用户其他启动项,本备份不抓 Run 单值,仅记录到主日志
call :backup_log "[INFO] REG  -- RUN_VALUES_NOT_BACKED_UP -- Run键内单值无法独立导出,删除动作仅记主日志"
goto :eof

REM ---- :finish_backup  在备份说明文件尾部写汇总 (防重入:FB_DONE) ----
:finish_backup
if "%DO_BACKUP%"=="0" goto :eof
if not defined BACKUP_NOTES goto :eof
if "%FB_DONE%"=="1" goto :eof
set "FB_DONE=1"
>>"%BACKUP_NOTES%" echo.
>>"%BACKUP_NOTES%" echo ============================================================
>>"%BACKUP_NOTES%" echo  备份汇总
>>"%BACKUP_NOTES%" echo ============================================================
>>"%BACKUP_NOTES%" echo  备份成功项     : %BK_OK%
>>"%BACKUP_NOTES%" echo  备份失败项     : %BK_FAIL%
>>"%BACKUP_NOTES%" echo  注册表导出     : %BK_REG_SEQ% 个 .reg 文件
>>"%BACKUP_NOTES%" echo  说明文件写失败 : %BK_LOG_FAIL%  (大于0表示磁盘可能满了)
>>"%BACKUP_NOTES%" echo  结束时间(北京时间): %BJ_NOW%
>>"%BACKUP_NOTES%" echo ============================================================
goto :eof

REM ============================================================
REM   辅助子程序(审查反馈追加)
REM ============================================================

REM ---- :uninstall_log  描述(不带前缀)  统一打"卸载/不可还原"类日志 ----
REM   DryRun 用 [Dry] 前缀,真实执行用 [INFO] 前缀,确保预演也能看见"会卸载哪些"
:uninstall_log
if "%DRYRUN%"=="1" goto :uninstall_log_dry
call :backup_log "[INFO] UNINSTALL - %~1"
goto :eof
:uninstall_log_dry
call :backup_log "[Dry]  UNINSTALL - %~1"
goto :eof

REM ---- :resolve_path  命令名  目标变量名  把可执行文件全路径写入目标变量 ----
REM   用 where 解析一次并缓存到变量,后续调用一律用全路径,防 PATH 中间人攻击
:resolve_path
set "_RP_CMD=%~1"
set "_RP_VAR=%~2"
if not defined _RP_CMD exit /b 1
if not defined _RP_VAR exit /b 1
REM 已缓存则跳过(if defined 内可用 %变量名% 展开成真实变量名,正确)
if defined %_RP_VAR% exit /b 0
REM where 会把没有扩展名的同名文件(npm 自带的 sh 脚本)排在前面,那个在 cmd 里跑不了,取第一个带扩展名的
for /f "delims=" %%W in ('where "%_RP_CMD%" 2^>nul') do (
    if not "%%~xW"=="" (
        set "%_RP_VAR%=%%W"
        goto :resolve_path_done
    )
)
:resolve_path_done
goto :eof

REM ---- :recount_reg_backups  数 backup\registry\*.reg 实际文件数赋回 BK_REG_SEQ ----
REM   原因:backup_smart_reg 内 PowerShell 子进程改 $idx 无法回传 cmd
:recount_reg_backups
if not defined BACKUP_REG_DIR goto :eof
set /a BK_REG_SEQ=0
for /f %%N in ('dir /b /a:-d "%BACKUP_REG_DIR%\*.reg" 2^>nul ^| find /c /v ""') do set /a BK_REG_SEQ=%%N
call :backup_log "[INFO] REG  -- COUNT_REAL -- %BK_REG_SEQ% 个 .reg 文件 (来自 dir 重数)"
goto :eof

REM ---- :prune_old_backups  保留最近 BK_KEEP_COUNT 份,其余删除 ----
REM   防长期堆积撑爆磁盘
:prune_old_backups
if not defined BACKUP_ROOT goto :eof
if not exist "%BACKUP_ROOT%\" goto :eof
REM 统计 claude-backup-* 目录总数(每个目录占两行,/ad 用单行)
set /a _PB_TOTAL=0
for /f %%D in ('dir /b /ad "%BACKUP_ROOT%\claude-backup-*" 2^>nul ^| find /c /v ""') do set /a _PB_TOTAL=%%D
if %_PB_TOTAL% leq %BK_KEEP_COUNT% goto :eof
REM 按时间倒序列出所有 claude-backup-*,跳过前 BK_KEEP_COUNT 个,其余归档/删除
REM 注:dir /o-d 按修改时间倒序,旧的排在后面
set /a _PB_SKIP=%BK_KEEP_COUNT%
set /a _PB_REMOVED=0
for /f "skip=0 delims=" %%D in ('dir /b /ad /o-d "%BACKUP_ROOT%\claude-backup-*" 2^>nul') do (
    if !_PB_SKIP! gtr 0 (
        set /a _PB_SKIP-=1
    ) else (
        REM 安全删除:目标必须以 BACKUP_ROOT 开头(防外部传入)
        if exist "%BACKUP_ROOT%\%%D\" rd /s /q "%BACKUP_ROOT%\%%D" >nul 2>&1
        set /a _PB_REMOVED+=1
    )
)
if %_PB_REMOVED% gtr 0 call :log "  [信息] 备份保留策略:已删除 %_PB_REMOVED% 份旧备份(保留最近 %BK_KEEP_COUNT% 份)"
goto :eof

REM ============================================================
REM   导入备份(还原) 分支  :do_restore
REM   把 <脚本目录>\backups\claude-backup-* 里的 files\ 与 registry\
REM   自动还原回原位置;凭证白名单(当前已存在则保留)保住现有账号/sk。
REM   还原引擎为 PowerShell, 以 base64 内嵌(CL_PS_B64), iex 解码执行。
REM ============================================================
:do_restore
set "ACTION=restore"
call :stamp
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%" >nul 2>&1
set "RESTORE_LOG=%LOG_DIR%\claude-restore-%BJ_FILE%.log"
set "RESTORE_STATS=%TEMP%\cl_restore_stats_%RANDOM%.txt"
set "BACKUP_ROOT=%SCRIPT_DIR%backups"

echo.
echo ============================================================
echo            Claude 备份导入(还原)
echo ============================================================
echo   北京时间:%BJ_NOW%
echo   备份根目录:%BACKUP_ROOT%
echo   还原日志:%RESTORE_LOG%
echo.
if not exist "%BACKUP_ROOT%\" (
    echo   [信息] 未找到备份根目录,无可还原的备份。
    echo          路径:%BACKUP_ROOT%
    goto the_end
)

set /a BK_N=0
for /f "delims=" %%D in ('dir /b /ad /o-d "%BACKUP_ROOT%\claude-backup-*" 2^>nul') do (
    set /a BK_N+=1
    set "BK_!BK_N!=%%D"
)
if %BK_N%==0 (
    echo   [信息] backups 下没有 claude-backup-* 备份,无可还原内容。
    goto the_end
)

echo   可用备份(最新在最前):
for /l %%I in (1,1,%BK_N%) do echo     [%%I] !BK_%%I!
echo.
echo   [提示] 直接回车=选最新的 [1];输入 0 取消。
set "PICK="
set /p "PICK=请输入要还原的备份编号 (1-%BK_N%, 回车=1): "
if not defined PICK set "PICK=1"
if "%PICK%"=="0" ( echo 已取消。 & goto the_end )
set "SEL="
for /l %%I in (1,1,%BK_N%) do if "%PICK%"=="%%I" set "SEL=!BK_%%I!"
if not defined SEL (
    echo   [错误] 编号无效:%PICK%
    goto the_end
)
set "RESTORE_DIR=%BACKUP_ROOT%\%SEL%"

echo.
echo   已选备份:%SEL%
echo   完整路径:%RESTORE_DIR%
if "%DRYRUN%"=="1" echo   [预览模式] 只显示将还原什么,不实际写入任何文件^^!
echo.
echo   [还原规则]
echo     - files 下文件/目录还原回原位置(覆盖同名)
echo     - registry 下 .reg 注册表导入(HKLM 项需管理员)
echo     - 凭证保护:当前已存在的 账号/登录凭证/sk 一律保留,不被旧备份覆盖
echo       (.credentials.json / .claude.json / buddy-tokens.json / Local State /
echo        Local Storage / Session Storage / Network / IndexedDB / WebStorage)
echo.
if not "%ASSUME_YES%"=="1" (
    set "OKR="
    set /p "OKR=确认开始还原? (y/N): "
    if /i not "!OKR!"=="y" ( echo 已取消。 & goto the_end )
)

>>"%RESTORE_LOG%" echo ============================================================
>>"%RESTORE_LOG%" echo [%BJ_NOW%] RESTORE START dir=%RESTORE_DIR% dryrun=%DRYRUN% admin=%IS_ADMIN%
>>"%RESTORE_LOG%" echo ============================================================

REM [014] 还原前确保备份可读:init_backup 的 icacls 加固(去继承+只授特定主体)在
REM   "以管理员身份"等不同提权上下文下,可能让还原进程列目录被拒,导致 Get-ChildItem
REM   静默返回空 => 还原数恒为 0(备份里明明有文件却还原0)。修法:备份属主总有
REM   WRITE_DAC 可自助重授读权;管理员先 takeown 夺回所有权,再用 Administrators 的
REM   知名SID(*S-1-5-32-544,防系统语言本地化)补授,确保任何身份都能读到备份内容。
if "%IS_ADMIN%"=="1" takeown /f "%RESTORE_DIR%" /r /d y >nul 2>&1
icacls "%RESTORE_DIR%" /grant "%USERNAME%:(OI)(CI)F" /T /C /Q >nul 2>&1
if "%IS_ADMIN%"=="1" icacls "%RESTORE_DIR%" /grant "*S-1-5-32-544:(OI)(CI)F" /T /C /Q >nul 2>&1
set "CL_BK_DIR=%RESTORE_DIR%"
set "CL_DRYRUN=%DRYRUN%"
set "CL_LOG=%RESTORE_LOG%"
set "CL_STATS=%RESTORE_STATS%"
set "CL_IS_ADMIN=%IS_ADMIN%"
set "CL_RESTORE_REG=1"
set "CL_TARGET_ROOT="
set "CL_PS_B64=IyBDbGF1ZGUgYmFja3VwIHJlc3RvcmUgZW5naW5lIChlbWJlZGRlZCBpbnRvIHRoZSBjbGVhbmVyIC5iYXQsIGxhdW5jaGVkIHZpYSBiYXNlNjQraWV4KS4KIyBBbGwgaW5wdXRzIHZpYSBlbnYgdmFyczsgc3RhdHMgd3JpdHRlbiB0byBzdGF0cyBmaWxlOyBkZXRhaWxlZCBsb2cgdG8gQ0xfTE9HIChVVEYtOCkuCiMgQ3JlZGVudGlhbCBwcm90ZWN0aW9uOiBpZiBhIHBhdGggbWF0Y2hlcyB0aGUgd2hpdGVsaXN0IEFORCB0aGUgdGFyZ2V0IGFscmVhZHkgZXhpc3RzLAojIGtlZXAgY3VycmVudCAoZG8gTk9UIHJlc3RvcmUpLCBzbyB0aGUgbWFjaGluZSdzIGN1cnJlbnQgbG9naW4vc2sgaXMgcHJlc2VydmVkLgokRXJyb3JBY3Rpb25QcmVmZXJlbmNlID0gJ1N0b3AnCmZ1bmN0aW9uIEJKIHsgW1RpbWVab25lSW5mb106OkNvbnZlcnRUaW1lQnlTeXN0ZW1UaW1lWm9uZUlkKFtEYXRlVGltZV06OlV0Y05vdywnQ2hpbmEgU3RhbmRhcmQgVGltZScpLlRvU3RyaW5nKCd5eXl5LU1NLWRkIEhIOm1tOnNzJykgfQoKJHNyYyAgICAgPSAkZW52OkNMX0JLX0RJUgokZHJ5ICAgICA9ICgkZW52OkNMX0RSWVJVTiAtZXEgJzEnKQokbG9nICAgICA9ICRlbnY6Q0xfTE9HCiRzdGF0cyAgID0gJGVudjpDTF9TVEFUUwokaXNBZG1pbiA9ICgkZW52OkNMX0lTX0FETUlOIC1lcSAnMScpCiRkb1JlZyAgID0gKCRlbnY6Q0xfUkVTVE9SRV9SRUcgLWVxICcxJykKJHJlbWFwICAgPSAkZW52OkNMX1RBUkdFVF9ST09UICAgIyBhdXRvbWF0ZWQtdGVzdCB0YXJnZXQgcmVtYXAgb25seTsgYWx3YXlzIGVtcHR5IGluIHByb2R1Y3Rpb24KCiRyZXN0b3JlZD0wOyAkcHJlc2VydmVkPTA7ICRmYWlsZWQ9MDsgJHJlZ29rPTA7ICRyZWdmYWlsPTA7ICRyZWdza2lwPTAKCmZ1bmN0aW9uIFdyaXRlLUxvZygkcykgeyBBZGQtQ29udGVudCAtTGl0ZXJhbFBhdGggJGxvZyAtVmFsdWUgKCJbIiArIChCSikgKyAiXSAiICsgJHMpIC1FbmNvZGluZyBVVEY4IH0KCiMgQ3JlZGVudGlhbCB3aGl0ZWxpc3Q6IGdpdmVuIGEgdGFyZ2V0IHBhdGgsIHJldHVybiB0aGUgcHJvdGVjdC1yb290IGlmIG1hdGNoZWQsIGVsc2UgJG51bGwuCmZ1bmN0aW9uIEdldC1Qcm90ZWN0Um9vdCgkdCkgewogICRmaWxlUmUgPSBAKAogICAgJ1xcXC5jbGF1ZGVcXFwuY3JlZGVudGlhbHNcLmpzb24kJywKICAgICdcXFwuY2xhdWRlXC5qc29uJCcsCiAgICAnXFxcLmNsYXVkZVwuanNvblwuYmFja3VwJCcsCiAgICAnXFxcLmNsYXVkZVwuanNvblwuYmFrLVteXFxdKiQnLAogICAgJ1xcQXBwRGF0YVxcUm9hbWluZ1xcQ2xhdWRlXFxidWRkeS10b2tlbnNcLmpzb24kJywKICAgICdcXEFwcERhdGFcXFJvYW1pbmdcXENsYXVkZVxcYW50LWRpZCQnLAogICAgJ1xcQXBwRGF0YVxcUm9hbWluZ1xcQ2xhdWRlXFxMb2NhbCBTdGF0ZSQnCiAgKQogIGZvcmVhY2goJHJlIGluICRmaWxlUmUpeyBpZigkdCAtaW1hdGNoICRyZSl7IHJldHVybiAkdCB9IH0KICBmb3JlYWNoKCRkIGluIEAoJ0xvY2FsIFN0b3JhZ2UnLCdTZXNzaW9uIFN0b3JhZ2UnLCdOZXR3b3JrJywnSW5kZXhlZERCJywnV2ViU3RvcmFnZScpKXsKICAgICRyZSA9ICcoP2kpXiguKlxcQXBwRGF0YVxcUm9hbWluZ1xcQ2xhdWRlXFwnICsgW3JlZ2V4XTo6RXNjYXBlKCRkKSArICcpKFxcLiopPyQnCiAgICAkbSA9IFtyZWdleF06Ok1hdGNoKCR0LCAkcmUpCiAgICBpZigkbS5TdWNjZXNzKXsgcmV0dXJuICRtLkdyb3Vwc1sxXS5WYWx1ZSB9CiAgfQogIHJldHVybiAkbnVsbAp9CgpmdW5jdGlvbiBUYXJnZXQtRnJvbSgkcmVsKSB7CiAgJGkgPSAkcmVsLkluZGV4T2YoJ1wnKQogIGlmKCRpIC1sdCAwKXsgJGRyaXZlPSRyZWw7ICRyZXN0PScnIH0gZWxzZSB7ICRkcml2ZT0kcmVsLlN1YnN0cmluZygwLCRpKTsgJHJlc3Q9JHJlbC5TdWJzdHJpbmcoJGkrMSkgfQogIGlmKFtzdHJpbmddOjpJc051bGxPckVtcHR5KCRyZW1hcCkpeyByZXR1cm4gKCRkcml2ZSArICc6XCcgKyAkcmVzdCkgfQogIGVsc2UgeyByZXR1cm4gKEpvaW4tUGF0aCAkcmVtYXAgKEpvaW4tUGF0aCAkZHJpdmUgJHJlc3QpKSB9Cn0KCldyaXRlLUxvZyAiPT09PSBSRVNUT1JFIEJFR0lOIHNyYz0kc3JjIGRyeXJ1bj0kZHJ5IGFkbWluPSRpc0FkbWluIHJlZz0kZG9SZWcgcmVtYXA9JHJlbWFwID09PT0iCgokZmlsZXNSb290ID0gSm9pbi1QYXRoICRzcmMgJ2ZpbGVzJwppZihUZXN0LVBhdGggLUxpdGVyYWxQYXRoICRmaWxlc1Jvb3QpewogICRhbGwgPSBHZXQtQ2hpbGRJdGVtIC1MaXRlcmFsUGF0aCAkZmlsZXNSb290IC1SZWN1cnNlIC1GaWxlIC1Gb3JjZSAtRXJyb3JBY3Rpb24gU2lsZW50bHlDb250aW51ZQogIGZvcmVhY2goJGYgaW4gJGFsbCl7CiAgICAkdGFyZ2V0ID0gJG51bGwKICAgIHRyeSB7CiAgICAgICRyZWwgPSAkZi5GdWxsTmFtZS5TdWJzdHJpbmcoJGZpbGVzUm9vdC5MZW5ndGgpLlRyaW1TdGFydCgnXCcpCiAgICAgICR0YXJnZXQgPSBUYXJnZXQtRnJvbSAkcmVsCiAgICAgICRwcm9vdCA9IEdldC1Qcm90ZWN0Um9vdCAkdGFyZ2V0CiAgICAgIGlmKCRwcm9vdCAtbmUgJG51bGwgLWFuZCAoVGVzdC1QYXRoIC1MaXRlcmFsUGF0aCAkcHJvb3QpKXsKICAgICAgICAkcHJlc2VydmVkKys7IFdyaXRlLUxvZyAiUFJFU0VSVkUoY3JlZGVudGlhbCxrZWVwLWN1cnJlbnQpIC0tICR0YXJnZXQgLS0gcm9vdD0kcHJvb3QiOyBjb250aW51ZQogICAgICB9CiAgICAgIGlmKCRkcnkpeyAkcmVzdG9yZWQrKzsgV3JpdGUtTG9nICJXSUxMLVJFU1RPUkUgLS0gJHRhcmdldCI7IGNvbnRpbnVlIH0KICAgICAgJHBhcmVudCA9IFtTeXN0ZW0uSU8uUGF0aF06OkdldERpcmVjdG9yeU5hbWUoJHRhcmdldCkKICAgICAgaWYoLW5vdCAoVGVzdC1QYXRoIC1MaXRlcmFsUGF0aCAkcGFyZW50KSl7IE5ldy1JdGVtIC1JdGVtVHlwZSBEaXJlY3RvcnkgLUZvcmNlIC1QYXRoICRwYXJlbnQgfCBPdXQtTnVsbCB9CiAgICAgIENvcHktSXRlbSAtTGl0ZXJhbFBhdGggJGYuRnVsbE5hbWUgLURlc3RpbmF0aW9uICR0YXJnZXQgLUZvcmNlCiAgICAgICRyZXN0b3JlZCsrOyBXcml0ZS1Mb2cgIlJFU1RPUkUtT0sgLS0gJHRhcmdldCIKICAgIH0gY2F0Y2ggeyAkZmFpbGVkKys7IFdyaXRlLUxvZyAiUkVTVE9SRS1GQUlMIC0tICR0YXJnZXQgLS0gJCgkXy5FeGNlcHRpb24uTWVzc2FnZSkiIH0KICB9Cn0gZWxzZSB7IFdyaXRlLUxvZyAiTk8gZmlsZXMgZGlyIGluIGJhY2t1cDogJGZpbGVzUm9vdCIgfQoKaWYoJGRvUmVnKXsKICAkcmVnRGlyID0gSm9pbi1QYXRoICRzcmMgJ3JlZ2lzdHJ5JwogIGlmKFRlc3QtUGF0aCAtTGl0ZXJhbFBhdGggJHJlZ0Rpcil7CiAgICBmb3JlYWNoKCRyIGluIChHZXQtQ2hpbGRJdGVtIC1MaXRlcmFsUGF0aCAkcmVnRGlyIC1GaWx0ZXIgKi5yZWcgLUZpbGUgLUVycm9yQWN0aW9uIFNpbGVudGx5Q29udGludWUpKXsKICAgICAgdHJ5IHsKICAgICAgICAkbmVlZEFkbWluID0gU2VsZWN0LVN0cmluZyAtTGl0ZXJhbFBhdGggJHIuRnVsbE5hbWUgLVBhdHRlcm4gJ0hLRVlfTE9DQUxfTUFDSElORScgLVF1aWV0IC1FcnJvckFjdGlvbiBTaWxlbnRseUNvbnRpbnVlCiAgICAgICAgaWYoJG5lZWRBZG1pbiAtYW5kIC1ub3QgJGlzQWRtaW4peyAkcmVnc2tpcCsrOyBXcml0ZS1Mb2cgIlJFRy1TS0lQKG5lZWQtYWRtaW4pIC0tICQoJHIuTmFtZSkiOyBjb250aW51ZSB9CiAgICAgICAgaWYoJGRyeSl7ICRyZWdvaysrOyBXcml0ZS1Mb2cgIldJTEwtSU1QT1JULVJFRyAtLSAkKCRyLk5hbWUpIjsgY29udGludWUgfQogICAgICAgICRvbGRFQVA9JEVycm9yQWN0aW9uUHJlZmVyZW5jZTsgJEVycm9yQWN0aW9uUHJlZmVyZW5jZT0nQ29udGludWUnCiAgICAgICAgJiByZWcuZXhlIGltcG9ydCAkci5GdWxsTmFtZSAyPiYxIHwgT3V0LU51bGwKICAgICAgICAkY29kZT0kTEFTVEVYSVRDT0RFCiAgICAgICAgJEVycm9yQWN0aW9uUHJlZmVyZW5jZT0kb2xkRUFQCiAgICAgICAgaWYoJGNvZGUgLWVxIDApeyAkcmVnb2srKzsgV3JpdGUtTG9nICJSRUctSU1QT1JULU9LIC0tICQoJHIuTmFtZSkiIH0KICAgICAgICBlbHNlIHsgJHJlZ2ZhaWwrKzsgV3JpdGUtTG9nICJSRUctSU1QT1JULUZBSUwoZXhpdD0kY29kZSkgLS0gJCgkci5OYW1lKSIgfQogICAgICB9IGNhdGNoIHsgJHJlZ2ZhaWwrKzsgV3JpdGUtTG9nICJSRUctSU1QT1JULUZBSUwgLS0gJCgkci5OYW1lKSAtLSAkKCRfLkV4Y2VwdGlvbi5NZXNzYWdlKSIgfQogICAgfQogIH0gZWxzZSB7IFdyaXRlLUxvZyAiTk8gcmVnaXN0cnkgZGlyIGluIGJhY2t1cDogJHJlZ0RpciIgfQp9CgpXcml0ZS1Mb2cgIj09PT0gUkVTVE9SRSBFTkQgcmVzdG9yZWQ9JHJlc3RvcmVkIHByZXNlcnZlZD0kcHJlc2VydmVkIGZhaWxlZD0kZmFpbGVkIHJlZ29rPSRyZWdvayByZWdmYWlsPSRyZWdmYWlsIHJlZ3NraXA9JHJlZ3NraXAgPT09PSIKU2V0LUNvbnRlbnQgLUxpdGVyYWxQYXRoICRzdGF0cyAtVmFsdWUgKCJSRVNUT1JFRD0kcmVzdG9yZWRgcmBuUFJFU0VSVkVEPSRwcmVzZXJ2ZWRgcmBuRkFJTEVEPSRmYWlsZWRgcmBuUkVHT0s9JHJlZ29rYHJgblJFR0ZBSUw9JHJlZ2ZhaWxgcmBuUkVHU0tJUD0kcmVnc2tpcGByYG4iKSAtRW5jb2RpbmcgQVNDSUkgLU5vTmV3bGluZQo="
echo   正在还原,请稍候...
REM 旁边有 clean_claude_win_restore.ps1 就先用它:内容和上面那串解出来的一样,是看得懂的原文;有的安全软件会拦"编码后现场执行"的写法
REM 它没跑成(比如策略不许运行脚本文件)就不会写出统计文件,这时再用内嵌的那份
if exist "%SCRIPT_DIR%clean_claude_win_restore.ps1" powershell -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%clean_claude_win_restore.ps1" 2>nul
if not exist "%RESTORE_STATS%" powershell -NoProfile -ExecutionPolicy Bypass -Command "iex([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:CL_PS_B64)))" 2>nul
set "CL_PS_B64="

set "R_RESTORED=0"
set "R_PRESERVED=0"
set "R_FAILED=0"
set "R_REGOK=0"
set "R_REGFAIL=0"
set "R_REGSKIP=0"
if exist "%RESTORE_STATS%" (
    for /f "usebackq tokens=1,2 delims==" %%A in ("%RESTORE_STATS%") do (
        if "%%A"=="RESTORED"  set "R_RESTORED=%%B"
        if "%%A"=="PRESERVED" set "R_PRESERVED=%%B"
        if "%%A"=="FAILED"    set "R_FAILED=%%B"
        if "%%A"=="REGOK"     set "R_REGOK=%%B"
        if "%%A"=="REGFAIL"   set "R_REGFAIL=%%B"
        if "%%A"=="REGSKIP"   set "R_REGSKIP=%%B"
    )
    del /f /q "%RESTORE_STATS%" >nul 2>&1
)
call :stamp
>>"%RESTORE_LOG%" echo [%BJ_NOW%] RESTORE DONE restored=%R_RESTORED% preserved=%R_PRESERVED% failed=%R_FAILED% regok=%R_REGOK% regfail=%R_REGFAIL% regskip=%R_REGSKIP%
REM [014] 兜底诊断:若三项计数全 0 但备份 files 下确有文件,多半是权限读不到,
REM   明确告警而非静默显示"已还原0"(避免安全/健壮机制形同验证)。
set "_RHASF="
for /f %%Z in ('dir /s /b /a-d "%RESTORE_DIR%\files\*" 2^>nul ^| find /c /v ""') do set "_RHASF=%%Z"
set /a _RTOT=%R_RESTORED%+%R_PRESERVED%+%R_FAILED%
if %_RTOT%==0 if defined _RHASF if not "%_RHASF%"=="0" (
    call :log "  [警告] 备份里有 %_RHASF% 个文件却一个都没还原,极可能是备份目录权限读不到。已自动尝试重授权,请再导入一次试试。"
    call :log "         若仍为0,请改用 以管理员身份运行 本工具重试导入。"
)

echo.
echo ============================================================
echo   还原完成^^!
echo ============================================================
echo     已还原文件:%R_RESTORED%
echo     凭证保护(保留现状):%R_PRESERVED%
echo     还原失败:%R_FAILED%
echo     注册表导入成功:%R_REGOK%   失败:%R_REGFAIL%   跳过(需管理员):%R_REGSKIP%
echo.
echo     还原日志:%RESTORE_LOG%
if not "%R_REGSKIP%"=="0" echo   [提示] 有注册表项因非管理员被跳过,如需还原请以管理员身份重跑本工具。
echo.
goto the_end

REM ============================================================
REM   帮助
REM ============================================================
:show_help
echo.
echo Claude Windows 清理脚本 用法：
echo.
echo   清理Claude.bat                  交互式选择清理力度
echo   清理Claude.bat /cache           只清缓存/日志(保留全部数据/配置/登录/程序)
echo   清理Claude.bat /full            卸载程序+删残留(保留 projects 与配置/登录)
echo   清理Claude.bat /reset           彻底重置(仅保留 projects)
echo   清理Claude.bat /full /y         附加 /y 跳过确认(自动化场景)
echo   清理Claude.bat /cache /dryrun   预演模式:只显示将删什么,不真删(强烈建议首次先这样跑)
echo   清理Claude.bat /full /nobackup  关闭清理前备份(节省磁盘但无法回滚)
echo   清理Claude.bat /?               显示本帮助
echo.
echo 备份说明：
echo   - 默认开启清理前备份,备份位置：%SCRIPT_DIR%backups\claude-backup-^<时间戳^>\
echo   - 备份失败会拒绝删除该项(数据优先;统计计入"已跳过")
echo   - 卸载类操作(winget/MSIX/Squirrel/npm uninstall/sc delete)无法捕获,只能重装恢复
echo   - 还原指引请看备份目录下的 "备份说明.txt"
echo   - 备份目录已通过 icacls 加固(仅本人/SYSTEM/Admins可读),含敏感凭证
echo   - 自动保留最近 %BK_KEEP_COUNT% 份备份,更旧的自动删除以防磁盘占满
echo   - 用 /nobackup 可关闭备份(适合纯走 cache 力度且不需要回滚时)
echo.
echo 始终保留：%USERPROFILE%\.claude\projects
echo 日志目录：%LOG_DIR%
echo.
goto the_end

:fatal
echo.
echo 按任意键关闭本窗口...
pause
exit

:the_end
REM 异常中止兜底:若 finish_backup 还没被调用过,在退出前补写备份说明的尾巴
if "%DO_BACKUP%"=="1" if not "%FB_DONE%"=="1" ( call :stamp & call :finish_backup )
REM 双击启动时暂停,确保用户能看到清理结果与日志路径
echo.
echo 按任意键关闭本窗口...
pause
endlocal
exit
