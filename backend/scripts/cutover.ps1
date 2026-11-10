<#
    切換到內網填報／退回雲端——把 docs/地端正式部署評估.md「切換日流程」做成腳本。

    預設只「預演」：列出每一步會做什麼，什麼都不改。加 -Apply 才真的執行。

    用法（在程式根目錄，以「系統管理員」開 PowerShell——要改權限受限的設定檔、啟用／停用排程；
    不要用服務帳號執行，它對設定檔只有唯讀）：

        powershell -ExecutionPolicy Bypass -File backend\scripts\cutover.ps1                 # 檢查現況
        powershell -ExecutionPolicy Bypass -File backend\scripts\cutover.ps1 -Mode Switch    # 預演切換
        powershell -ExecutionPolicy Bypass -File backend\scripts\cutover.ps1 -Mode Switch -Apply
        powershell -ExecutionPolicy Bypass -File backend\scripts\cutover.ps1 -Mode Rollback -Apply

    切換（Switch）
      1. 檢查：WALL_INGEST_TOKEN、雲端存取變數、資料庫連得上
      2. 先備份資料庫（backup_db.py）
      3. 搬遷：migrate_cloud.py 先 --dry-run，確認後正式搬（內網已開放填報時拒絕：會蓋掉內網的新簽名）
      4. .env.onprem：FORMS_ONPREM=true、SYNC_WORKLOG=false（原值存到 .env.onprem.cutover_state.json）
      5. 排程：停用雲端表單同步 SafetyOps-Sync、啟用出工推送改指內網 SafetyOps-PushWorklog
         （兩個排程都由 setup_onprem_host.ps1 以服務帳號註冊好，這裡只切換啟用狀態）
      6. 重啟內網服務並確認簽核入口已打開
      7. 列出要手動做的事（GitHub Actions、Netlify 排程函式、手機入口、雲端帳號）

    退回（Rollback）
      內網切換後新建或簽名的單，雲端沒有——退回後要人工補登。腳本會先列出這段期間內網新增的筆數。
      還原 .env.onprem 的兩個值、啟用 SafetyOps-Sync、停用 SafetyOps-PushWorklog、重啟服務。

    搬遷的目標資料庫與上傳資料夾一律由程式自己讀設定檔決定（app.db 的 MSSQL_SERVER、MSSQL_DATABASE、
    UPLOAD_DIR／DATA_DIR），不在這裡另外解析，免得兩邊對設定的理解不一致。

    -EnvFile 可指定其他設定檔（測試用）；腳本不會印出任何設定值，只說有沒有設定。
#>
[CmdletBinding()]
param(
    [ValidateSet('Check', 'Switch', 'Rollback')]
    [string]$Mode = 'Check',
    [switch]$Apply,
    [string]$EnvFile = '',
    [int]$Port = 0,
    # 測試用：不碰排程、不重啟服務、不跑備份與搬遷，只改設定檔與狀態檔
    [switch]$SkipSystem
)

$ErrorActionPreference = 'Stop'
$Root    = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$Scripts = Join-Path $Root 'backend\scripts'
$Tools   = Join-Path $Root 'backend\tools'
$Onprem  = Join-Path $Root 'backend\onprem'
if (-not $EnvFile) { $EnvFile = Join-Path $Root '.env.onprem' }
# 狀態檔跟著設定檔放（.env.onprem.cutover_state.json，已被 .gitignore 的 .env.* 排除）
$StateFile = "$EnvFile.cutover_state.json"
# 日誌在資料根目錄（DATA_DIR\logs，由 app.paths 決定）；這裡不在程式資料夾建 logs\
$LogHint = '日誌資料夾（DATA_DIR\logs）'
$env:PYTHONIOENCODING = 'utf-8'
# 正式主機用程式自己的虛擬環境（安裝腳本建立），沒有才用系統 python
$Py = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Py)) { $Py = 'python' }

function Say-Step([string]$m) { Write-Host "`n== $m" -ForegroundColor Cyan }
function Say-Ok  ([string]$m) { Write-Host "  OK   $m" -ForegroundColor Green }
function Say-Warn([string]$m) { Write-Host "  注意 $m" -ForegroundColor Yellow }
function Say-Todo([string]$m) { Write-Host "  手動 $m" -ForegroundColor Magenta }
function Say-Do  ([string]$m) {
    if ($Apply) { Write-Host "  執行 $m" -ForegroundColor White }
    else        { Write-Host "  預演 $m（加 -Apply 才會做）" -ForegroundColor DarkGray }
}
function Stop-Here([string]$m) { Write-Host "  停止 $m" -ForegroundColor Red; exit 1 }

# --- 設定檔：只讀鍵是否存在與旗標值，不印密碼 -------------------------------
$Utf8 = New-Object System.Text.UTF8Encoding($false)
function Read-EnvText { if (Test-Path $EnvFile) { [IO.File]::ReadAllText($EnvFile, $Utf8).TrimStart([char]0xFEFF) } else { '' } }
function Get-EnvValue([string]$key) {
    # [ \t] 而不是 \s：\s 會跨行，空值的 KEY= 會讀到下一行的內容。值不去引號，與 app 的 parse_env 一致
    $m = [regex]::Match((Read-EnvText), "(?m)^[ \t]*$([regex]::Escape($key))[ \t]*=[ \t]*([^\r\n]*?)[ \t]*\r?$")
    if ($m.Success) { $m.Groups[1].Value } else { $null }
}
function Has-EnvValue([string]$key) { $v = Get-EnvValue $key; return [bool]$v }
function Set-EnvValue([string]$key, [string]$value) {
    $text = Read-EnvText
    $rx = "(?m)^[ \t]*$([regex]::Escape($key))[ \t]*=[^\r\n]*"
    if ([regex]::IsMatch($text, $rx)) { $text = [regex]::Replace($text, $rx, "$key=$value") }
    else { $text = $text.TrimEnd("`r", "`n") + "`r`n$key=$value`r`n" }
    [IO.File]::WriteAllText($EnvFile, $text, $Utf8)
}
function Backup-EnvFile {
    $dst = "$EnvFile.bak-$(Get-Date -Format yyyyMMdd_HHmmss)"
    Copy-Item $EnvFile $dst
    # 複製出來的檔案會繼承資料夾權限（通常 Users 可讀），裡面有 ERP 密碼等實值：套回原檔的 ACL
    try { Set-Acl -Path $dst -AclObject (Get-Acl $EnvFile) } catch { Say-Warn "設定檔備份 $dst 無法套用原檔權限，請手動限制或刪除" }
}
# 服務埠：沒用 -Port 指定就照設定檔的 PORT（與 app.serve 相同，預設 8000）。
# 寫死 8000 的話，資訊處改了 PORT 時重啟會找不到服務、白等 2 分鐘後誤報失敗
if (-not $Port) { $p = Get-EnvValue 'PORT'; $Port = if ($p -match '^\d+$') { [int]$p } else { 8000 } }
function Flag([string]$key) { $v = Get-EnvValue $key; if ($null -eq $v) { '(未設定)' } else { $v } }
function UserVarSet([string]$n) { [bool]([Environment]::GetEnvironmentVariable($n, 'Process') -or [Environment]::GetEnvironmentVariable($n, 'User')) }

function Show-Status {
    Say-Step '現況'
    if (-not (Test-Path $EnvFile)) { Stop-Here "找不到設定檔 $EnvFile" }
    Say-Ok "設定檔：$EnvFile"
    Write-Host "  FORMS_ONPREM = $(Flag 'FORMS_ONPREM')；SYNC_WORKLOG = $(Flag 'SYNC_WORKLOG')"
    Write-Host "  WALL_INGEST_TOKEN：$(if (Has-EnvValue 'WALL_INGEST_TOKEN') {'已設定'} else {'未設定'})"
    Write-Host "  BACKUP_DIR：$(if (Has-EnvValue 'BACKUP_DIR') {'已設定'} else {if (Has-EnvValue 'DATA_DIR') {'未設定（用 DATA_DIR 底下的 backup）'} else {'未設定（切換前的備份會失敗，請先設 BACKUP_DIR 或 DATA_DIR）'}})"
    foreach ($n in 'NETLIFY_DATABASE_URL', 'NETLIFY_SITE_ID', 'NETLIFY_BLOBS_TOKEN') {
        Write-Host "  $n：$(if (UserVarSet $n) {'已設定'} else {'未設定'})"
    }
    if (-not $SkipSystem) {
        foreach ($t in 'SafetyOps-Server', 'SafetyOps-Sync', 'SafetyOps-PushWorklog', 'SafetyOps-Backup') {
            $task = Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
            Write-Host "  排程 $t：$(if ($task) { $task.State } else { '未註冊' })"
        }
    }
    if (Test-Path $StateFile) { Write-Host "  上次切換紀錄：$StateFile" }
}

function Restart-Server {
    Say-Do "重啟內網服務（埠 $Port）"
    if (-not $Apply -or $SkipSystem) { return }
    $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { Stop-Process -Id $c.OwningProcess -Force -Confirm:$false }
    else    { Start-ScheduledTask -TaskName 'SafetyOps-Server' }
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep 2
        if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) { Say-Ok '服務已重新啟動'; return }
    }
    Stop-Here "服務 2 分鐘內沒有起來，請看${LogHint}的 server.log"
}

function Probe-Forms([bool]$expectOpen) {
    if (-not $Apply -or $SkipSystem) { return }
    $scheme = 'http'; $hostName = '127.0.0.1'
    if (Get-EnvValue 'TLS_CERT_FILE') {
        # 內部憑證的名稱是主機名稱，用 127.0.0.1 一定驗不過，會被誤判成連不到
        $scheme = 'https'; $hostName = [System.Net.Dns]::GetHostEntry([System.Net.Dns]::GetHostName()).HostName
    }
    try {
        Invoke-WebRequest "${scheme}://${hostName}:$Port/api/sign/pending" -UseBasicParsing -TimeoutSec 20 | Out-Null
        $code = 200
    } catch { $code = if ($_.Exception.Response) { [int]$_.Exception.Response.StatusCode } else { 0 } }
    if ($code -eq 0) { Say-Warn "連不到內網服務，請看${LogHint}的 server.log"; return }
    # 開放時未登入回 401；關著時回 404
    $open = ($code -ne 404)
    if ($open -eq $expectOpen) { Say-Ok "簽核入口狀態正確（HTTP $code）" }
    else { Say-Warn "簽核入口狀態不如預期（HTTP $code），請檢查 .env.onprem 與服務日誌" }
}

function Run-Py([string]$what, [string[]]$pyArgs) {
    Say-Do $what
    if (-not $Apply -or $SkipSystem) { return }
    Push-Location $Onprem
    try { & $Py @pyArgs; if ($LASTEXITCODE -ne 0) { Stop-Here "$what 失敗（結束碼 $LASTEXITCODE）" } }
    finally { Pop-Location }
}

function Get-AppTargets {
    # 由 app.db 讀（它會載入設定檔、套用 DATA_DIR／UPLOAD_DIR），與執行中的服務看到的一模一樣
    $code = "import json,os; from app.db import UPLOAD_DIR, MSSQL_SERVER, MSSQL_DATABASE; " +
            "print(json.dumps({'upload': os.path.abspath(UPLOAD_DIR), 'server': MSSQL_SERVER, 'db': MSSQL_DATABASE, " +
            "'url': bool(os.environ.get('DATABASE_URL'))}))"
    Push-Location $Onprem
    try { $out = & $Py -c $code } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0 -or -not $out) { Stop-Here '讀不到程式的資料庫與上傳資料夾設定' }
    return ($out | Select-Object -Last 1 | ConvertFrom-Json)
}

function Confirm-Step([string]$q) {
    if (-not $Apply -or $SkipSystem) { return }
    $a = Read-Host "  $q 輸入 yes 繼續"
    if ($a -ne 'yes') { Stop-Here '使用者取消' }
}

Write-Host "SafetyOps 切換工具：$Mode$(if ($Apply) {'（執行）'} else {'（預演）'})" -ForegroundColor White
Show-Status
if ($Mode -eq 'Check') { exit 0 }
if ($Apply -and -not $SkipSystem) {
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
                ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $isAdmin) { Stop-Here '請以「系統管理員」身分開 PowerShell 再執行（要改設定檔、切換排程）' }
}
if ($Apply) {
    # 先確定設定檔寫得進去，免得資料都搬完了才在改設定那一步失敗、留下半切換狀態
    try { $fs = [IO.File]::Open($EnvFile, 'Open', 'ReadWrite'); $fs.Close() }
    catch { Stop-Here "設定檔 $EnvFile 無法寫入（權限或被開啟中）：請以系統管理員執行、關掉開著它的編輯器" }
}

if ($Mode -eq 'Switch') {
    Say-Step '1 前置檢查'
    if ((Get-EnvValue 'FORMS_ONPREM') -eq 'true') { Stop-Here '已經是內網填報（FORMS_ONPREM=true），不能再切換或重新搬遷' }
    if (-not (Has-EnvValue 'WALL_INGEST_TOKEN')) {
        Say-Do '產生 WALL_INGEST_TOKEN 寫進設定檔（出工推送改指內網要用）'
        if ($Apply) {
            $b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
            Set-EnvValue 'WALL_INGEST_TOKEN' (([BitConverter]::ToString($b)) -replace '-', '').ToLower()
        }
    } else { Say-Ok 'WALL_INGEST_TOKEN 已設定' }
    $missing = @('NETLIFY_DATABASE_URL', 'NETLIFY_SITE_ID', 'NETLIFY_BLOBS_TOKEN' | Where-Object { -not (UserVarSet $_) })
    if ($missing -and -not $SkipSystem) {
        if ($Apply) { Stop-Here "雲端存取變數未設定：$($missing -join '、')（Windows 使用者環境變數）" }
        Say-Warn "雲端存取變數未設定：$($missing -join '、')——正式切換前要設好"
    }
    Say-Todo '已公告停止填報、雲端設為唯讀（預計 1 小時）'
    Confirm-Step '確認已公告並停止雲端填報？'

    Say-Step '2 備份'
    Run-Py '資料庫備份並驗證' @("$Tools\backup_db.py")

    Say-Step '3 搬遷雲端資料'
    # 目標資料庫與上傳資料夾照程式讀到的設定（migrate_cloud 刻意不讀設定檔，一定要明確傳進去）
    if ($SkipSystem) { $t = [pscustomobject]@{ upload = '(略)'; server = '(略)'; db = '(略)'; url = $false } }
    else { $t = Get-AppTargets }
    if ($t.url) { Stop-Here '設定檔用的是 DATABASE_URL：搬遷工具只支援 MSSQL_SERVER＋MSSQL_DATABASE，請改用這兩個鍵' }
    Say-Ok "搬遷目標：資料庫 $($t.server) / $($t.db)；上傳資料夾 $($t.upload)"
    $mig = @("$Tools\migrate_cloud.py", '--target-db', $t.db, '--mssql-server', $t.server, '--i-mean-production', '--upload-dir', $t.upload)
    Run-Py '搬遷預演（--dry-run，不寫入）' ($mig + '--dry-run')
    Confirm-Step '預演的筆數、檔案量與上面的搬遷目標都看過了？'
    Run-Py "正式搬遷到 $($t.db)" $mig

    Say-Step '4 設定檔'
    $state = @{ switched_at = (Get-Date).ToString('s'); FORMS_ONPREM = (Get-EnvValue 'FORMS_ONPREM'); SYNC_WORKLOG = (Get-EnvValue 'SYNC_WORKLOG') }
    Say-Do "FORMS_ONPREM=true、SYNC_WORKLOG=false（原值 $($state.FORMS_ONPREM)／$($state.SYNC_WORKLOG) 存到狀態檔）"
    if ($Apply) {
        Backup-EnvFile
        Set-EnvValue 'FORMS_ONPREM' 'true'
        Set-EnvValue 'SYNC_WORKLOG' 'false'
        # 設定都改好了才寫狀態檔：中途失敗時不會留下「已切換」的紀錄
        $state | ConvertTo-Json | Set-Content -Path $StateFile -Encoding UTF8
    }

    Say-Step '5 排程'
    Say-Do '停用 SafetyOps-Sync；啟用 SafetyOps-PushWorklog（每天 00:07，推內網）'
    if ($Apply -and -not $SkipSystem) {
        # 兩個排程都由安裝腳本以服務帳號註冊（不論使用者是否登入都執行）；這裡只切換啟用狀態。
        # 在這裡重新註冊會變成「目前登入的管理員、只在登入時執行」，正式主機半夜不會跑
        if (Get-ScheduledTask -TaskName 'SafetyOps-Sync' -ErrorAction SilentlyContinue) { Disable-ScheduledTask -TaskName 'SafetyOps-Sync' | Out-Null }
        if (Get-ScheduledTask -TaskName 'SafetyOps-PushWorklog' -ErrorAction SilentlyContinue) {
            Enable-ScheduledTask -TaskName 'SafetyOps-PushWorklog' | Out-Null
            Say-Ok '排程已更新'
        } else {
            Say-Warn 'SafetyOps-PushWorklog 不存在：請重跑 setup_onprem_host.ps1 -ServiceAccount <服務帳號>（會依設定檔自動進入切換後模式）'
        }
    }

    Say-Step '6 重啟與確認'
    Restart-Server
    Probe-Forms $true

    Say-Step '7 手動事項'
    Say-Todo '用驗證帳號抽查：首頁數字、待簽清單、三張單的 PDF、三張照片'
    Say-Todo '手機入口網址與 QR code 改指內網 → 公告開放填報'
    Say-Todo 'GitHub：停用 wallboard-external 工作流程；Netlify：停用 wallboard-tick 排程函式'
    Say-Todo '雲端保留唯讀一個月後關閉；撤銷 NETLIFY_BLOBS_TOKEN；停用只在雲端用的本機帳號'
    Say-Todo "出工推送：明天確認${LogHint}的 push_worklog.log 有寫入"
    exit 0
}

if ($Mode -eq 'Rollback') {
    Say-Step '1 確認'
    if ((Get-EnvValue 'FORMS_ONPREM') -ne 'true') { Say-Warn '目前不是內網填報（FORMS_ONPREM 不是 true），只會把排程恢復成切換前' }
    $since = $null
    if (Test-Path $StateFile) { $since = (Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json).switched_at }
    if ($since -and -not $SkipSystem) {
        $q = "from datetime import datetime as D; from app.db import SessionLocal, Inspection, Coordination, Finding; s=SessionLocal(); t=D.fromisoformat('$since'); " +
             "print('切換後內網新增：自主檢查表', s.query(Inspection).filter(Inspection.created_at >= t).count(), '張、協議表', s.query(Coordination).filter(Coordination.created_at >= t).count(), '張、缺失', s.query(Finding).filter(Finding.created_at >= t).count(), '筆')"
        Push-Location $Onprem; try { & $Py -c $q } catch { Say-Warn '查不到切換後的筆數' } finally { Pop-Location }
    }
    Say-Warn '切換後在內網新建或簽名的單，雲端沒有，退回後要人工補登；退回前先備份'
    Confirm-Step '確定要退回雲端？'
    Run-Py '資料庫備份並驗證' @("$Tools\backup_db.py")

    Say-Step '2 設定檔'
    $prev = @{ FORMS_ONPREM = 'false'; SYNC_WORKLOG = 'true' }
    if (Test-Path $StateFile) {
        $st = Get-Content $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($null -ne $st.FORMS_ONPREM) { $prev.FORMS_ONPREM = $st.FORMS_ONPREM }
        if ($null -ne $st.SYNC_WORKLOG) { $prev.SYNC_WORKLOG = $st.SYNC_WORKLOG }
    }
    if (-not $prev.FORMS_ONPREM) { $prev.FORMS_ONPREM = 'false' }
    if (-not $prev.SYNC_WORKLOG) { $prev.SYNC_WORKLOG = 'true' }
    Say-Do "FORMS_ONPREM=$($prev.FORMS_ONPREM)、SYNC_WORKLOG=$($prev.SYNC_WORKLOG)"
    if ($Apply) {
        Backup-EnvFile
        Set-EnvValue 'FORMS_ONPREM' $prev.FORMS_ONPREM
        Set-EnvValue 'SYNC_WORKLOG' $prev.SYNC_WORKLOG
    }

    Say-Step '3 排程'
    Say-Do '啟用 SafetyOps-Sync；停用 SafetyOps-PushWorklog'
    if ($Apply -and -not $SkipSystem) {
        if (Get-ScheduledTask -TaskName 'SafetyOps-Sync' -ErrorAction SilentlyContinue) { Enable-ScheduledTask -TaskName 'SafetyOps-Sync' | Out-Null }
        else { Say-Warn 'SafetyOps-Sync 不存在：請重跑 setup_onprem_host.ps1（不加 -Cutover）' }
        if (Get-ScheduledTask -TaskName 'SafetyOps-PushWorklog' -ErrorAction SilentlyContinue) { Disable-ScheduledTask -TaskName 'SafetyOps-PushWorklog' | Out-Null }
    }

    Say-Step '4 重啟與確認'
    Restart-Server
    Probe-Forms ($prev.FORMS_ONPREM -eq 'true')

    Say-Step '5 手動事項'
    Say-Todo '雲端取消唯讀；手機入口與 QR code 改回雲端'
    Say-Todo 'GitHub：重新啟用 wallboard-external；Netlify：重新啟用 wallboard-tick'
    Say-Todo '把上面列出的內網新增單據在雲端補登'
    exit 0
}
