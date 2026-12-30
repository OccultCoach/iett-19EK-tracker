param(
    [switch]$NoHibernate,
    [switch]$DryRun
)

$ErrorActionPreference = "Continue"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

$LogDir = Join-Path $ProjectDir "logs"
if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}
# 14 günden eski logları temizle
Get-ChildItem -Path $LogDir -Filter "v2_morning_*.log" -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-14) } |
    Remove-Item -Force -ErrorAction SilentlyContinue

$Today = Get-Date -Format "yyyy-MM-dd"
$LogFile = Join-Path $LogDir "v2_morning_$Today.log"

function Write-Log {
    param([string]$Message)
    $line = "[$(Get-Date -Format 'HH:mm:ss')] $Message"
    Write-Host $line
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

function Get-IdleSeconds {
    if (-not ("IdleCheck" -as [type])) {
        Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class IdleCheck {
    [StructLayout(LayoutKind.Sequential)]
    struct LASTINPUTINFO {
        public uint cbSize;
        public uint dwTime;
    }
    [DllImport("user32.dll")]
    static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);
    public static double GetIdleSeconds() {
        LASTINPUTINFO lii = new LASTINPUTINFO();
        lii.cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO));
        if (!GetLastInputInfo(ref lii)) return 0;
        uint elapsed = (uint)Environment.TickCount - lii.dwTime;
        return elapsed / 1000.0;
    }
}
"@
    }
    return [IdleCheck]::GetIdleSeconds()
}

function Set-GitHubV2ActiveDate {
    param(
        [string]$Token,
        [string]$DateValue
    )
    $headers = @{
        "Authorization" = "Bearer $Token"
        "Accept" = "application/vnd.github+json"
        "X-GitHub-Api-Version" = "2022-11-28"
        "User-Agent" = "iett-v2-morning"
    }
    $body = @{ name = "V2_ACTIVE_DATE"; value = $DateValue } | ConvertTo-Json
    try {
        Invoke-RestMethod -Method PATCH `
            -Uri "https://api.github.com/repos/OccultCoach/iett-otobus-takip-haritasi/actions/variables/V2_ACTIVE_DATE" `
            -Headers $headers -ContentType "application/json" -Body $body -TimeoutSec 15 | Out-Null
        return $true
    } catch {
        try {
            Invoke-RestMethod -Method POST `
                -Uri "https://api.github.com/repos/OccultCoach/iett-otobus-takip-haritasi/actions/variables" `
                -Headers $headers -ContentType "application/json" -Body $body -TimeoutSec 15 | Out-Null
            return $true
        } catch {
            Write-Log "HATA: V2_ACTIVE_DATE guncellenemedi: $($_.Exception.Message)"
            return $false
        }
    }
}

function Start-GitHubV1Fallback {
    param([string]$Token)
    $headers = @{
        "Authorization" = "Bearer $Token"
        "Accept" = "application/vnd.github+json"
        "X-GitHub-Api-Version" = "2022-11-28"
        "Content-Type" = "application/json"
        "User-Agent" = "iett-v2-morning"
    }
    $body = '{"ref":"main","inputs":{"mode":"track"}}'
    try {
        Invoke-RestMethod -Method POST `
            -Uri "https://api.github.com/repos/OccultCoach/iett-otobus-takip-haritasi/actions/workflows/iett_19ek.yml/dispatches" `
            -Headers $headers -Body $body -TimeoutSec 15 | Out-Null
        return $true
    } catch {
        Write-Log "HATA: GitHub V1 fallback tetiklenemedi: $($_.Exception.Message)"
        return $false
    }
}

$PythonExe = "C:\Users\BABA\AppData\Local\Microsoft\WindowsApps\python.exe"
if (-not (Test-Path $PythonExe)) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $PythonExe = $cmd.Source }
}

Write-Log "=== IETT 19EK V2 Sabah Protokolu Basladi ($Today) ==="
Write-Log "Python: $PythonExe"

$ConfigPath = Join-Path $ProjectDir "config.json"
if (-not (Test-Path $ConfigPath)) {
    Write-Log "HATA: config.json bulunamadi. Cikiliyor (V1 devreye girecek)."
    exit 1
}

$Config = Get-Content $ConfigPath -Raw | ConvertFrom-Json
$GhToken = [string]$Config.GITHUB_VARIABLES_TOKEN

# 07:09:30'a kadar SOAP erisimini dene (ag / elektrik / Wi-Fi isinma payi)
$Deadline = (Get-Date).Date.AddHours(7).AddMinutes(9).AddSeconds(30)
if ((Get-Date) -gt $Deadline -or $DryRun) {
    $Deadline = (Get-Date).AddSeconds(45)
}

$SoapReady = $false
$Attempt = 0
while ((Get-Date) -lt $Deadline) {
    $Attempt++
    Write-Log "SOAP on kontrol (deneme $Attempt)..."
    $out = & $PythonExe -u (Join-Path $ProjectDir "iett_gps_tracker_v2.py") --once 2>&1
    if ($LASTEXITCODE -eq 0 -and ($out -join "`n") -match "SOAP OK") {
        $SoapReady = $true
        Write-Log "SOAP OK dogrulandi."
        break
    }
    Write-Log "SOAP henuz hazir degil (exit=$LASTEXITCODE)."
    Start-Sleep -Seconds 20
}

if (-not $SoapReady) {
    Write-Log "SOAP 07:09:30'a kadar acilmadi. V2_ACTIVE_DATE guncellenmedi -> GitHub V1 devreye girecek."
    exit 0
}

if ($DryRun) {
    Write-Log "DRY-RUN: SOAP OK alindi, Telegram config on kontrolu yapiliyor..."
    $cfgCheck = & $PythonExe -c "import sys; sys.path.insert(0, r'$ProjectDir'); import iett_gps_tracker_v2 as v2; t, c = v2.load_telegram_config(); assert t and c, 'Telegram ayari eksik'; print('CONFIG OK')" 2>&1
    Write-Log ("DRY-RUN Config: " + ($cfgCheck -join " ") + " (exit=$LASTEXITCODE)")
    exit $LASTEXITCODE
}

# V2_ACTIVE_DATE isaretlenmeden ONCE Telegram/config dosyasini Python ile dogrula
$cfgOut = & $PythonExe -c "import sys; sys.path.insert(0, r'$ProjectDir'); import iett_gps_tracker_v2 as v2; t, c = v2.load_telegram_config(); assert t and c, 'Telegram ayari eksik'; print('CONFIG OK')" 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Log ("HATA: Python config dogrulamasi basarisiz: " + ($cfgOut -join " ") + " -> V2_ACTIVE_DATE guncellenmedi, V1 devreye girecek.")
    exit 0
}
Write-Log "Python Telegram config on kontrolu basarili."

if ($GhToken -and $GhToken.Length -ge 20) {
    $Marked = Set-GitHubV2ActiveDate -Token $GhToken -DateValue $Today
    if ($Marked) {
        Write-Log "GitHub V2_ACTIVE_DATE = $Today olarak isaretlendi (V1 bugun sessiz kalacak)."
    } else {
        Write-Log "UYARI: V2_ACTIVE_DATE isaretlenemedi. Cift bildirim riski olmamasi icin cikiliyor (V1 calisacak)."
        exit 0
    }
} else {
    Write-Log "UYARI: GITHUB_VARIABLES_TOKEN bos. V2 yine de calistirilacak."
}

Write-Log "V2 canli GPS takipleri baslatiliyor (07:10-07:50): 19EK (LOSEV) + Kucukbakkalkoy (226391)..."
$env:PYTHONUNBUFFERED = "1"
$Log19ekOut = Join-Path $LogDir "v2_19ek_${Today}.log"
$Log19ekErr = Join-Path $LogDir "v2_19ek_${Today}.err.log"
$LogKbkOut  = Join-Path $LogDir "v2_kbk_${Today}.log"
$LogKbkErr  = Join-Path $LogDir "v2_kbk_${Today}.err.log"

$p1 = Start-Process -FilePath $PythonExe -NoNewWindow -PassThru `
    -ArgumentList @("-u", "`"$(Join-Path $ProjectDir 'iett_gps_tracker_v2.py')`"", "--window", "07:10-07:50", "--weekdays-only", "--health-alert-at", "07:20,07:30", "--notify-telegram", "--interval", "12") `
    -WorkingDirectory $ProjectDir -RedirectStandardOutput $Log19ekOut -RedirectStandardError $Log19ekErr

$p2 = Start-Process -FilePath $PythonExe -NoNewWindow -PassThru `
    -ArgumentList @("-u", "`"$(Join-Path $ProjectDir 'iett_kucukbakkalkoy_v2.py')`"", "--window", "07:10-07:50", "--weekdays-only", "--health-alert-at", "07:20,07:30", "--notify-telegram", "--interval", "12") `
    -WorkingDirectory $ProjectDir -RedirectStandardOutput $LogKbkOut -RedirectStandardError $LogKbkErr

Wait-Process -Id $p1.Id, $p2.Id -ErrorAction SilentlyContinue
$V2Exit1 = $p1.ExitCode
$V2Exit2 = $p2.ExitCode
Write-Log "19EK (LOSEV) V2 tamamlandi (exit=$V2Exit1) | Kucukbakkalkoy (226391) V2 tamamlandi (exit=$V2Exit2)."
$V2Exit = if ($V2Exit1 -ne 0 -or $V2Exit2 -ne 0) { 1 } else { 0 }
if ($V2Exit -ne 0 -and $GhToken -and $GhToken.Length -ge 20) {
    Write-Log "UYARI: V2 hata ile kapandi (exit=$V2Exit). V2_ACTIVE_DATE sifirlaniyor..."
    $null = Set-GitHubV2ActiveDate -Token $GhToken -DateValue "2000-01-01"
    $NowTod = (Get-Date).TimeOfDay
    if ($NowTod -ge [TimeSpan]::FromHours(7).Add([TimeSpan]::FromMinutes(9)) -and $NowTod -lt [TimeSpan]::FromHours(7).Add([TimeSpan]::FromMinutes(50))) {
        Write-Log "07:09-07:50 araliginda oldugumuz icin GitHub V1 hemen tetikleniyor..."
        $Triggered = Start-GitHubV1Fallback -Token $GhToken
        if ($Triggered) {
            Write-Log "GitHub V1 fallback basariyla tetiklendi."
        }
    } else {
        Write-Log "V2_ACTIVE_DATE sifirlandi; cron-job.org 07:10'da V1'i otomatik devreye alacak."
    }
}

if ($NoHibernate) {
    Write-Log "NoHibernate secili; uyutma atlandi."
    exit 0
}

# Guvenli Hibernate korumasi: Son 10 dakikada kullanici etkinligi varsa ASLA uyutma
$IdleSec = [math]::Round((Get-IdleSeconds), 0)
Write-Log "Kullanici bosta kalma suresi: ${IdleSec} sn"
if ($IdleSec -ge 600) {
    Write-Log "Kullanici aktif degil (>= 600 sn). 30 sn sonra Hibernate moduna geciliyor (iptal icin pencereyi kapatin)."
    Start-Sleep -Seconds 30
    $IdleSecAfter = [math]::Round((Get-IdleSeconds), 0)
    if ($IdleSecAfter -ge 600) {
        Write-Log "Hibernate baslatiliyor (shutdown /h)."
        shutdown /h
    } else {
        Write-Log "30 sn icinde kullanici etkinligi algilandi (${IdleSecAfter} sn); Hibernate iptal edildi."
    }
} else {
    Write-Log "Kullanici bilgisayar basinda (${IdleSec} sn < 600 sn); Hibernate atlandi."
}
