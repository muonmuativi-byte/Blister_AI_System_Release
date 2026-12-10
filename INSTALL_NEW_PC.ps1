[CmdletBinding()]
param(
    [string]$PythonExe = "",
    [switch]$CpuOnly,
    [switch]$SkipShortcut,
    [switch]$InitDatabase
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Root = $PSScriptRoot
Write-Host "=== CAI DAT BLISTER AI SYSTEM TREN MAY MOI ===" -ForegroundColor Cyan
Write-Host "Thu muc cai dat: $Root"

function Resolve-PythonCommand {
    param([string]$Requested)
    if ($Requested) {
        $cmd = Get-Command $Requested -ErrorAction SilentlyContinue
        if ($cmd) { return ,@($Requested) }
        throw "Khong tim thay Python '$Requested'."
    }
    foreach ($cand in @('python', 'python3')) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if ($cmd) {
            try {
                $ver = & $cand -c "import sys; print(sys.version_info.major, sys.version_info.minor)" 2>$null
                if ($ver -match '^3\s+(10|11|12|13)') { return ,@($cand) }
            } catch {}
        }
    }
    $pyLauncher = Get-Command 'py' -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        foreach ($tag in @('-3.11', '-3.10', '-3.12', '-3')) {
            try {
                $ver = & py $tag -c "import sys; print(sys.version_info.major, sys.version_info.minor)" 2>$null
                if ($ver -match '^3\s+(10|11|12|13)') { return ,@('py', $tag) }
            } catch {}
        }
    }
    throw "Khong tim thay Python 3.10+ tren may. Hay cai Python 3.11 (tick 'Add Python to PATH') tu https://www.python.org/downloads/ roi bam lai CHAY_HE_THONG.bat."
}

$pyInvocation = Resolve-PythonCommand -Requested $PythonExe
$pyHead = $pyInvocation[0]
$pyPrefixArgs = if ($pyInvocation.Count -gt 1) { @($pyInvocation[1..($pyInvocation.Count - 1)]) } else { @() }
& $pyHead @pyPrefixArgs --version

# 1. Seed .env from .env.example if missing
$envFile = Join-Path $Root '.env'
$envExample = Join-Path $Root '.env.example'
if (-not (Test-Path -LiteralPath $envFile) -and (Test-Path -LiteralPath $envExample)) {
    Copy-Item -LiteralPath $envExample -Destination $envFile
    Write-Host "[OK] Da tao file .env tu .env.example (da tat log phien nang o dia)." -ForegroundColor Yellow
}

# 2. Create venv (Backend + Web SCADA + Auto Daemon + Launcher)
$venvDir = Join-Path $Root 'venv'
$venvPy = Join-Path $venvDir 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPy)) {
    Write-Host "[1/3] Dang tao moi truong venv..." -ForegroundColor Cyan
    & $pyHead @pyPrefixArgs -m venv $venvDir
}
& $venvPy -m pip install --upgrade pip
& $venvPy -m pip install -r (Join-Path $Root 'requirements.txt')

# 3. Create yolo_basler_env (Vision AI + Basler Camera)
$visionDir = Join-Path $Root 'yolo_basler_env'
$visionPy = Join-Path $visionDir 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $visionPy)) {
    Write-Host "[2/3] Dang tao moi truong yolo_basler_env..." -ForegroundColor Cyan
    & $pyHead @pyPrefixArgs -m venv $visionDir
}
& $visionPy -m pip install --upgrade pip

$hasNvidia = $false
if (-not $CpuOnly) {
    $smi = Get-Command 'nvidia-smi' -ErrorAction SilentlyContinue
    if ($smi) { $hasNvidia = $true }
}
if ($hasNvidia) {
    Write-Host "[GPU] Phat hien NVIDIA GPU -> Cai PyTorch CUDA 11.8..." -ForegroundColor Green
    & $visionPy -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cu118
} else {
    Write-Host "[CPU] Cai PyTorch ban CPU (may khong co GPU NVIDIA hoac dung -CpuOnly)..." -ForegroundColor Yellow
    & $visionPy -m pip install torch torchvision
}
& $visionPy -m pip install -r (Join-Path $Root 'requirements_vision.txt')

# 4. Optional DB init
if ($InitDatabase) {
    Write-Host "[DB] Khoi tao schema PostgreSQL..." -ForegroundColor Cyan
    Push-Location $Root
    try {
        & $venvPy -m database.manage init
    } finally {
        Pop-Location
    }
}

# 5. Create Desktop shortcut pointing to current folder
if (-not $SkipShortcut) {
    Write-Host "[3/3] Tao shortcut ngoai Desktop..." -ForegroundColor Cyan
    $desktop = [Environment]::GetFolderPath('Desktop')
    $lnkPath = Join-Path $desktop 'Blister AI System.lnk'
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = Join-Path $Root 'CHAY_HE_THONG.bat'
    $sc.WorkingDirectory = $Root
    $iconPath = Join-Path $Root 'app_icon.ico'
    if (Test-Path -LiteralPath $iconPath) { $sc.IconLocation = $iconPath }
    $sc.Description = 'Blister AI System - Web SCADA & Fly-Pick Launcher'
    $sc.Save()
    Write-Host "[OK] Da tao shortcut: $lnkPath" -ForegroundColor Green
}

Write-Host ""
Write-Host "=== HOAN TAT CAI DAT! ===" -ForegroundColor Green