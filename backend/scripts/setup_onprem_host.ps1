<#
    地端主機一鍵安裝——把戰情儀表板搬到一台整天開著的正式主機。

    這台主機是什麼
    --------------
    整套系統唯一需要「自己跑程式」的機器（網站、資料庫連線、各收集程式、監視器截圖）。
    要連得到的內網設備與外部網址見 docs/資訊處部署手冊.md「要開的連線」。
    同仁、戰情室大螢幕都用瀏覽器連這台；監視器危害判讀由系統負責人的電腦連進來做。

    用法
    ----
    以「系統管理員」身分開 PowerShell，切到 repo 目錄後執行：

        powershell -ExecutionPolicy Bypass -File backend\scripts\setup_onprem_host.ps1

    可重複執行：已存在的排程會被覆蓋，不會產生重複項目。
    加 -CheckOnly 只檢查環境、不做任何變更。
#>

[CmdletBinding()]
param(
    # 服務的埠（防火牆規則與收尾提示用）。不給＝照設定檔 PORT，沒寫才是 8000（與 app.serve 一致）
    [int]$Port = 0,
    [switch]$CheckOnly,
    # 切換到內網填報（或 .env.onprem 已是 FORMS_ONPREM=true）：註冊出工推送改指內網、
    # 移除雲端表單同步。平常不要加——切換日由 cutover.ps1 處理
    [switch]$Cutover,
    # 正式主機：服務帳號（例 公司網域\svc-safetyops）。給了就把所有排程改成「不論使用者是否登入都執行」、
    # 服務改成開機就啟動；執行時會跳出視窗輸入該帳號密碼（密碼不寫在任何檔案或命令列）。
    # 不給＝開發筆電做法：服務在目前使用者登入時啟動
    [string]$ServiceAccount = '',
    # 正式主機的資料根目錄（例 D:\SafetyOps\data）：建立 uploads、state、logs、backup、brand、certs 子資料夾，
    # 並檢查設定檔有沒有寫 DATA_DIR（資訊處只用設定檔、不用環境變數；腳本不改設定檔，只提醒）
    [string]$DataRoot = ''
)

$ErrorActionPreference = 'Stop'
# 本檔在 backend\scripts\ 底下，repo 根目錄在上兩層
$Root    = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$Scripts = Join-Path $Root 'backend\scripts'
$Onprem  = Join-Path $Root 'backend\onprem'
$Hidden  = Join-Path $Scripts 'run_hidden.vbs'
$Venv    = Join-Path $Root '.venv'
$VenvPy  = Join-Path $Venv 'Scripts\python.exe'
$EnvFile = Join-Path $Root '.env.onprem'
$EnvAll  = if (Test-Path $EnvFile) { Get-Content $EnvFile -Raw -Encoding UTF8 } else { '' }
function Get-EnvValue([string]$key) {
    # 與 cutover.ps1 同一套：[ \t] 不跨行（空值的 KEY= 不會讀到下一行）
    $m = [regex]::Match($EnvAll, "(?m)^[ \t]*$([regex]::Escape($key))[ \t]*=[ \t]*([^\r\n]*?)[ \t]*\r?$")
    if ($m.Success) { $m.Groups[1].Value } else { $null }
}
if (-not $Port) { $p = Get-EnvValue 'PORT'; $Port = if ($p -match '^\d+$') { [int]$p } else { 8000 } }

$script:Failed = @()

function Say-Step([string]$n)  { Write-Host "`n[$n]" -ForegroundColor Cyan }
function Say-Ok  ([string]$m)  { Write-Host "  OK   $m" -ForegroundColor Green }
function Say-Warn([string]$m)  { Write-Host "  注意 $m" -ForegroundColor Yellow }
function Say-Bad ([string]$m)  { Write-Host "  失敗 $m" -ForegroundColor Red
                                 $script:Failed += $m }

Write-Host "SafetyOps 地端主機安裝" -ForegroundColor White
Write-Host "repo：$Root"
Write-Host "主機：$env:COMPUTERNAME"

# --- 1. 系統管理員 ---------------------------------------------------------
Say-Step '1/7 權限'
$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
    ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    Say-Ok '以系統管理員執行'
} else {
    Say-Warn '不是系統管理員——防火牆那一步會被跳過，其餘照做'
}

# --- 2. Python -------------------------------------------------------------
Say-Step '2/7 Python'
$py = Get-Command python -ErrorAction SilentlyContinue
if ($py) {
    Say-Ok "$((& python --version 2>&1)) → $($py.Source)"
} else {
    Say-Bad ' 找不到 python。請先安裝 Python 3.11，安裝時務必勾選 Add to PATH'
}
# 正式主機用程式自己的虛擬環境（<程式>\.venv）：服務帳號的 PATH 跟安裝的人不同，
# 用系統 python 常常「手動跑得動、排程跑不動」。各 run_*.cmd 有 .venv 就優先用它
$Py = 'python'
if ($ServiceAccount -or $DataRoot -or (Test-Path $VenvPy)) {
    if (-not (Test-Path $VenvPy) -and -not $CheckOnly -and $py) {
        & python -m venv $Venv
        if ($?) { Say-Ok "建立虛擬環境 $Venv" } else { Say-Bad ' 建立虛擬環境失敗' }
    }
    if (Test-Path $VenvPy) { $Py = $VenvPy }
}

# --- 3. 資料庫 -------------------------------------------------------------
# LocalDB 是「跟著登入使用者跑」的，主機沒人登入時排程會空轉。
# 正式主機請裝 SQL Server Express（開機就啟動的正式服務）。
Say-Step '3/7 資料庫'
$drivers = @()
if ($py) {
    # 不能直接 `... 2>$null`：$ErrorActionPreference='Stop' 之下，原生程式
    # 的 stderr 一經重導就變成終止性錯誤（實測 RemoteException），pyodbc
    # 還沒裝時整支腳本會死在這裡——而「還沒裝」正是新主機的常態。
    try { $drivers = & $Py -c "import pyodbc;[print(d) for d in pyodbc.drivers()]" 2>$null }
    catch { $drivers = @() }
}
if ($drivers -match 'for SQL Server') {
    Say-Ok "ODBC 驅動：$(($drivers | Where-Object { $_ -match 'for SQL Server' }) -join ', ')"
} else {
    Say-Warn ' 尚未偵測到 SQL Server ODBC 驅動（或 pyodbc 還沒裝，下一步會裝）'
}

$express = Get-Service -Name 'MSSQL$SQLEXPRESS' -ErrorAction SilentlyContinue
if ($express) {
    Say-Ok "SQL Server Express 已安裝，狀態 $($express.Status)"
    if ($express.StartType -ne 'Automatic') {
        Say-Warn ' 啟動類型不是「自動」，主機重開後資料庫不會自己起來'
    }
    if (-not (Get-EnvValue 'MSSQL_SERVER')) {
        Say-Warn ' 設定檔沒有 MSSQL_SERVER（會退回 LocalDB）：請加一行 MSSQL_SERVER=.\SQLEXPRESS'
    }
} elseif (Get-EnvValue 'MSSQL_SERVER') {
    Say-Ok '設定檔已指定 MSSQL_SERVER（公司既有 SQL Server 或其他執行個體）'
} else {
    Say-Warn @'
 沒有 SQL Server Express，將沿用 LocalDB。
       LocalDB 只在使用者登入後才啟動——整天開著的主機如果會登出，
       收集程式會靜靜地全部失敗，牆上不會有任何錯誤訊息。
       正式主機請改裝 SQL Server Express（免費），再於
       .env.onprem 設定 MSSQL_SERVER=.\SQLEXPRESS
'@
}

# --- 4. 套件 ---------------------------------------------------------------
Say-Step '4/7 Python 套件'
if ($CheckOnly) {
    Say-Warn ' CheckOnly，略過安裝'
} elseif ($py) {
    Push-Location $Onprem
    try {
        & $Py -m pip install --quiet -r requirements.txt
        if ($?) { Say-Ok 'requirements.txt' } else { Say-Bad ' requirements.txt 安裝失敗' }
        & $Py -m pip install --quiet -r requirements-mssql.txt
        if ($?) { Say-Ok 'requirements-mssql.txt' } else { Say-Bad ' requirements-mssql.txt 安裝失敗' }
    } finally { Pop-Location }
}

# --- 5. 設定檔與資料庫初始化 ------------------------------------------------
Say-Step '5/7 設定與資料庫'
$envFile = Join-Path $Root '.env.onprem'
if (Test-Path $envFile) {
    Say-Ok '.env.onprem 存在'
    $envText = Get-Content $envFile -Raw
    # 少了這兩個，表單同步抓不到雲端填報的單——內網看不到新缺失，
    # 而排程本身照樣「執行成功」，只有日誌看得到原因，很難察覺
    foreach ($k in 'CLOUD_API_URL', 'CLOUD_SYNC_TOKEN') {
        if ($envText -notmatch "(?m)^[ \t]*$k[ \t]*=[ \t]*[^\s]") {
            Say-Warn " $k 未設定，表單同步不會進來"
        }
    }
} else {
    Say-Bad @'
 找不到 .env.onprem。這份檔案含密碼與裝置位址，刻意不進版控，
       必須從原本那台機器手動複製過來（隨身碟或加密郵件）。
       範本見 .env.onprem.example
'@
}

# 資料根目錄：程式與資料分開，換版只動程式資料夾（見 backend/onprem/app/paths.py）
$envText0 = if (Test-Path $envFile) { Get-Content $envFile -Raw -Encoding UTF8 } else { '' }
if ($DataRoot) {
    $DataRoot = [IO.Path]::GetFullPath($DataRoot)
    if (($DataRoot.TrimEnd('\') + '\').StartsWith($Root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        Say-Bad " 資料根目錄不能在程式資料夾裡（$DataRoot）"
    } elseif (-not $CheckOnly) {
        foreach ($d in 'uploads', 'state', 'logs', 'backup', 'brand', 'certs') {
            New-Item -ItemType Directory -Force -Path (Join-Path $DataRoot $d) | Out-Null
        }
        Say-Ok "資料根目錄 $DataRoot（uploads、state、logs、backup、brand、certs）"
        if ($ServiceAccount) {
            # 資料根目錄有工人照片、簽名與整個資料庫的備份檔（含帳號密碼雜湊）：不繼承上層的「Users 可讀」，
            # 只給 SYSTEM、系統管理員完全控制、服務帳號修改
            & icacls $DataRoot /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' "${ServiceAccount}:(OI)(CI)M" /T /Q | Out-Null
            if ($?) { Say-Ok "資料根目錄權限：只有 SYSTEM、系統管理員與 $ServiceAccount" } else { Say-Bad " 設定資料根目錄權限失敗" }
            # SQL Server 以它自己的服務帳號寫備份檔：給它 backup 子資料夾的修改權限
            $sqlSvc = Get-Service -Name 'MSSQL$SQLEXPRESS' -ErrorAction SilentlyContinue
            if ($sqlSvc) {
                & icacls (Join-Path $DataRoot 'backup') /grant 'NT Service\MSSQL$SQLEXPRESS:(OI)(CI)M' /Q | Out-Null
                if ($?) { Say-Ok 'SQL Server Express 可寫入 backup\' } else { Say-Warn ' 給 SQL Server 服務帳號 backup\ 權限失敗，備份會失敗' }
            } else {
                Say-Warn ' 用公司既有 SQL Server 時，請資訊處給它的服務帳號 backup\ 的寫入權限（或設 BACKUP_DIR 指到它寫得進去的地方）'
            }
        }
    }
    if ($envText0 -notmatch "(?m)^[ \t]*DATA_DIR[ \t]*=[ \t]*[^\s]") {
        Say-Warn " 設定檔還沒有 DATA_DIR，請在 .env.onprem 加一行：DATA_DIR=$DataRoot"
    }
}
# 設定檔含 ERP 唯讀密碼等實值：正式主機只讓 SYSTEM、系統管理員與服務帳號讀得到（服務帳號只給讀）
if ($ServiceAccount -and (Test-Path $envFile) -and -not $CheckOnly) {
    & icacls $envFile /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' "${ServiceAccount}:R" /Q | Out-Null
    if ($?) { Say-Ok '.env.onprem 權限：只有 SYSTEM、系統管理員可改，服務帳號唯讀' } else { Say-Bad ' 設定 .env.onprem 檔案權限失敗' }
}
if ($envText0 -match '(?m)^[ \t]*DATA_DIR[ \t]*=[ \t]*[^\s]') {
    Say-Ok '設定檔已指定 DATA_DIR（照片、日誌、備份放資料根目錄）'
} else {
    New-Item -ItemType Directory -Force -Path (Join-Path $Root 'logs') | Out-Null
}
if (-not $CheckOnly -and $py -and (Test-Path $envFile)) {
    Push-Location $Onprem
    try {
        & $Py -c "from app.db import init_db; init_db(); print('db ready')"
        if ($?) { Say-Ok '資料庫結構已建立' } else { Say-Bad ' 資料庫初始化失敗，看上方錯誤訊息' }
    } finally { Pop-Location }
}

# --- 6. 排程 ---------------------------------------------------------------
Say-Step '6/7 工作排程'

$script:Cred = $null
if ($ServiceAccount -and -not $CheckOnly) {
    $script:Cred = Get-Credential -UserName $ServiceAccount -Message 'SafetyOps 排程與服務要用的服務帳號密碼（只交給 Windows 工作排程器，不會存檔）'
    if (-not $script:Cred) { Say-Bad ' 沒有輸入服務帳號密碼，排程改用目前使用者' }
}

function Register-SafetyOpsTask {
    param([string]$Name, [string]$Cmd, [Microsoft.Management.Infrastructure.CimInstance[]]$Trigger)

    $target = Join-Path $Scripts $Cmd
    if (-not (Test-Path $target)) { Say-Bad " 找不到 $Cmd"; return }

    $action = New-ScheduledTaskAction -Execute 'wscript.exe' `
        -Argument ('"{0}" "{1}"' -f $Hidden, $target)
    # ExecutionTimeLimit 0＝不限時：伺服器是常駐的，有時限會被排程器砍掉
    $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
    if ($script:Cred) {
        # 不論使用者是否登入都執行（LogonType=Password），正式主機沒人登入也照跑
        Register-ScheduledTask -TaskName $Name -Action $action -Trigger $Trigger -Settings $set `
            -User $script:Cred.UserName -Password $script:Cred.GetNetworkCredential().Password -Force | Out-Null
    } else {
        Register-ScheduledTask -TaskName $Name -Action $action -Trigger $Trigger `
            -Settings $set -Force | Out-Null
    }
    Say-Ok $Name
}

if ($CheckOnly) {
    Say-Warn ' CheckOnly，略過註冊'
} else {
    $every = { param($m) New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(1) `
                 -RepetitionInterval (New-TimeSpan -Minutes $m) }

    # -AtLogOn 必須指定使用者：不指定等於「任何人登入都觸發」，那需要
    # 系統管理員權限，非管理員執行會 Access denied（實測）
    # 服務：正式主機（有服務帳號）開機就啟動；開發筆電在目前使用者登入時啟動
    $serverTrigger = if ($script:Cred) { New-ScheduledTaskTrigger -AtStartup } `
                     else { New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME" }
    Register-SafetyOpsTask 'SafetyOps-Server'    'run_server.cmd' $serverTrigger
    Register-SafetyOpsTask 'SafetyOps-Weather'   'run_weather.cmd'        (& $every 15)
    Register-SafetyOpsTask 'SafetyOps-Face'      'run_face.cmd'           (& $every 5)
    $envText2 = if (Test-Path $envFile) { Get-Content $envFile -Raw } else { '' }
    Register-SafetyOpsTask 'SafetyOps-Access'    'run_access.cmd'         (& $every 30)
    # 工地看板的資料來源：出工回報（LINE 群組經試算表）與職安署新知
    Register-SafetyOpsTask 'SafetyOps-Worklog'   'run_worklog.cmd'        (& $every 15)
    Register-SafetyOpsTask 'SafetyOps-OshaNews'  'run_osha_news.cmd'      (& $every 360)
    # 已切換到內網填報：內網是正本，不再從雲端同步；出工改由內網自己推送（不重複）
    $isCutover = $Cutover -or ($envText2 -match '(?m)^[ \t]*FORMS_ONPREM[ \t]*=[ \t]*true[ \t]*\r?$')
    # 表單與出工資料庫一天同步一次（2026-11-30 起，原本 10:00、18:00 兩次）：每次同步都會叫醒
    # 雲端資料庫（按醒著的時數計費），為了把 Netlify 額度壓進免費方案只留一次。選 18:00：
    # 缺失填寫集中在 16～17 點，18:00 當天填的都接得到；那時已關機的話開機後補跑。
    # 現場填表從 LINE 出工回報帶入、簽名都在雲端即時進行，不經過這支同步，不受影響。
    # 出工資料庫雲端每晚 00:07 已寫好，任何時間抓內容都一樣，跟表單同一輪免多喚醒雲端資料庫
    Register-SafetyOpsTask 'SafetyOps-Sync'      'run_sync_forms.cmd' `
        (New-ScheduledTaskTrigger -Daily -At '18:00')
    # 切換後的出工推送改指內網。兩個排程都先以同一個身分註冊好，切換日只改啟用狀態：
    # cutover.ps1 若自己註冊，會變成「目前登入的管理員、只在登入時執行」，正式主機半夜不會跑
    Register-SafetyOpsTask 'SafetyOps-PushWorklog' 'run_push_worklog.cmd' `
        (New-ScheduledTaskTrigger -Daily -At '00:07')
    if (Get-ScheduledTask -TaskName 'SafetyOps-PushWorklog' -ErrorAction SilentlyContinue) {
        if ($isCutover) {
            Disable-ScheduledTask -TaskName 'SafetyOps-Sync' | Out-Null
            Say-Warn ' 已切換到內網填報：停用雲端表單同步 SafetyOps-Sync、啟用出工推送 SafetyOps-PushWorklog'
        } else {
            Disable-ScheduledTask -TaskName 'SafetyOps-PushWorklog' | Out-Null
            Say-Ok 'SafetyOps-PushWorklog 已註冊、先停用（切換日由 cutover.ps1 啟用）'
        }
    }
    # 資料庫每日備份＋驗證（backend/tools/backup_db.py）。只在 .env.onprem 設了 BACKUP_DIR 才註冊：
    # 開發筆電容量不夠不備份；正式主機設成資訊單位有備份的位置。錯過時開機後補跑（StartWhenAvailable）
    if ($envText2 -match '(?m)^[ \t]*(BACKUP_DIR|DATA_DIR)[ \t]*=[ \t]*[^\s]') {
        Register-SafetyOpsTask 'SafetyOps-Backup'    'run_backup.cmd' `
            (New-ScheduledTaskTrigger -Daily -At '12:30')
    } else {
        if (Get-ScheduledTask -TaskName 'SafetyOps-Backup' -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName 'SafetyOps-Backup' -Confirm:$false
        }
        Say-Warn ' BACKUP_DIR、DATA_DIR 都未設定，不註冊資料庫備份（正式主機一定要設）'
    }
    # 氣象歷史歸檔（分析用）：與同步同一時間，只抓已過完的日子，關機漏掉的日子下次自動補
    Register-SafetyOpsTask 'SafetyOps-WeatherArchive' 'run_weather_archive.cmd' `
        (New-ScheduledTaskTrigger -Daily -At '10:00')
    # 監視器隨機截圖（AI 危害辨識用）：每 10 分鐘醒來，只在當天的隨機時點才拍，
    # 其餘時間不連 NVR。沒設 CCTV_SNAP_SOURCES 時一張都不拍（日誌會寫原因）
    if ($envText2 -match '(?m)^[ \t]*CCTV_SNAP_SOURCES[ \t]*=[ \t]*[^\s]') {
        Register-SafetyOpsTask 'SafetyOps-CctvSnapshot' 'run_cctv_snapshot.cmd' (& $every 10)
    } else {
        Say-Warn ' CCTV_SNAP_SOURCES 未設定，略過監視器隨機截圖排程'
    }
    foreach ($old in 'SafetyOps-Sync-AM', 'SafetyOps-Sync-PM') {
        if (Get-ScheduledTask -TaskName $old -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $old -Confirm:$false
            Say-Warn " 已移除舊排程 $old（改為每日 10:00 一次）"
        }
    }
    # 2026-11-05 退役的排程：快照推送備援（雲端看板改由 GitHub Actions 供資料）
    # 與 FinOps 進度（舊戰情室獨有的內容，已不顯示）。目標 cmd 已刪除，
    # 舊主機上留著的話每次觸發都靜默失敗，順手清掉
    foreach ($old in 'SafetyOps-Wallboard', 'SafetyOps-Finops') {
        if (Get-ScheduledTask -TaskName $old -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $old -Confirm:$false
            Say-Warn " 已移除退役排程 $old"
        }
    }
}

# --- 7. 防火牆 -------------------------------------------------------------
# 只對「私人／網域」放行，不對公用網路：同仁電腦、戰情室大螢幕、公司 Wi-Fi 的手機與判讀電腦都在內網。
Say-Step '7/7 防火牆'
# 封鎖規則優先於允許規則：python.exe 曾在「允許存取」視窗被按取消，就會留下封鎖規則，
# 開了埠其他電腦還是連不上，而且沒有任何錯誤訊息
$blocks = Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue | Where-Object { $_.Program -match 'python' } |
    Get-NetFirewallRule -ErrorAction SilentlyContinue | Where-Object { $_.Direction -eq 'Inbound' -and $_.Action -eq 'Block' -and $_.Enabled -eq 'True' }
if ($blocks) { Say-Warn " 有 $(@($blocks).Count) 條封鎖 python.exe 連入的規則（$((@($blocks) | ForEach-Object Profile) -join '、')），其他電腦會連不上；請資訊處停用" }
$ruleName = "SafetyOps-Dashboard-$Port"
if ($CheckOnly) {
    Say-Warn ' CheckOnly，略過'
} elseif (-not $isAdmin) {
    Say-Warn " 非管理員，未新增規則。之後請以管理員執行：
       New-NetFirewallRule -DisplayName '$ruleName' -Direction Inbound ``
         -Action Allow -Protocol TCP -LocalPort $Port -Profile Private,Domain"
} else {
    if (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue) {
        Say-Ok "$ruleName 已存在"
    } else {
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow `
            -Protocol TCP -LocalPort $Port -Profile Private,Domain `
            -Description '職安戰情室儀表板，僅公司內網可連' | Out-Null
        Say-Ok "$ruleName 已新增（僅私人／網域）"
    }
}

# --- 收尾 ------------------------------------------------------------------
Write-Host "`n────────────────────────────────" -ForegroundColor DarkGray
if ($script:Failed.Count) {
    Write-Host "有 $($script:Failed.Count) 項未完成：" -ForegroundColor Red
    $script:Failed | ForEach-Object { Write-Host "  ・$_" -ForegroundColor Red }
} else {
    Write-Host '全部完成。' -ForegroundColor Green
}

$ip = (Get-NetIPAddress -AddressFamily IPv4 |
       Where-Object { $_.IPAddress -notmatch '^(127\.|169\.254\.)' } |
       Select-Object -First 1).IPAddress
Write-Host @"

首頁與工地看板（戰情室大螢幕）：
    http://$env:COMPUTERNAME`:$Port/static/home.html
    http://$env:COMPUTERNAME`:$Port/static/dashboard.html
    http://$ip`:$Port/static/dashboard.html
  監視器即時六格 /static/cctv-grid.html、判讀結果 /static/cctv-hazards.html

還要做的事：
 1. 服務啟動：有給 -ServiceAccount 的話重開機或執行 schtasks /run /tn SafetyOps-Server；
    沒給的話登出再登入一次（開發筆電做法，掛在登入觸發）。之後開 http://<主機>:$Port/health 應回 ok
 2. 電源設定改成「永不睡眠」，否則半夜收集程式會斷、看板資料會停住
 3. 照 docs\資訊處部署手冊.md「八、驗收清單」逐項確認（含監視器六格與當天判讀）
"@
if (Get-EnvValue 'CLOUD_API_URL') {
    Write-Host @"
 4. 首次啟用先手動跑一次表單同步確認（切換到內網填報前才需要）：
      cd backend\onprem
      ..\..\.venv\Scripts\python -m collectors.sync_forms
"@
}
