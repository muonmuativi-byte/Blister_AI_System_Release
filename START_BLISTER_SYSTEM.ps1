[CmdletBinding()]
param(
    [ValidateSet('LOCAL_REAL','REMOTE_REAL','LOCAL_OFFLINE',
                 'LOCAL_REAL_READ_ONLY','REMOTE_REAL_READ_ONLY','LOCAL_REAL_ONE_JOB','LOCAL_OFFLINE_SIMULATION')]
    [string]$Mode = 'LOCAL_OFFLINE',
    [switch]$EnableProductionAuthority,
    [string]$MachineId = $env:BLISTER_MACHINE_ID,
    [switch]$AutoStartBaslerLive,
    [switch]$CameraReleasedConfirmed,
    [switch]$Stop,
    [string]$StopSessionId,
    [switch]$ValidateOnly,
    [switch]$NoBrowser,
    [string]$AtomicJsonSelfTestPath,
    [ValidateRange(1,1000)]
    [int]$AtomicJsonSelfTestIterations = 1
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$RuntimeRoot = Join-Path $ProjectRoot '.runtime\system_launcher'
$ActiveState = Join-Path $RuntimeRoot 'active.json'
$LauncherLock = Join-Path $RuntimeRoot 'launcher.lock'
$DashboardUrl = 'http://127.0.0.1:8000/dashboard/'
$BackendScript = Join-Path $ProjectRoot 'scripts\start_scada_backend.ps1'
$ProjectPython = Join-Path $ProjectRoot 'venv\Scripts\python.exe'
$VisionPython = Join-Path $ProjectRoot 'yolo_basler_env\Scripts\python.exe'
if (-not (Test-Path $VisionPython)) {
    $VisionPython = 'D:\KhoaHocDoAn\Tailieu_Khoahoc\YOLOV11\Folder_TakePic_ToTrain\yolo_basler_env\Scripts\python.exe'
}
$VisionPythonWindowed = Join-Path (Split-Path -Parent $VisionPython) 'pythonw.exe'
$VisionEntrypoint = Join-Path $ProjectRoot 'run_vision.py'
$VisionModel = Join-Path $ProjectRoot 'models\best.pt'
if (-not (Test-Path $VisionModel)) {
    $VisionModel = 'D:\KhoaHocDoAn\Main!!!\Pylon_Viewer\Dataset(Fake)\best.pt'
}
$VisionRoi = Join-Path $ProjectRoot 'vision\config\detection_roi_v1.json'
$CameraOwnerLock = Join-Path $ProjectRoot '.runtime\vision_standalone\owner.lock'
$PlcOwnerLock = Join-Path $ProjectRoot '.runtime\plc_readonly\owner.lock'
$CanonicalStatus = Join-Path $ProjectRoot '.runtime\canonical_runtime\active_status.json'
$VisionShowPath = Join-Path $RuntimeRoot 'vision.show'
$CloudflareCompose = Join-Path $ProjectRoot 'deploy\cloudflare\compose.quick-tunnel.yml'
$PostgresContainer = 'blister-postgres'
$CloudflareContainer = 'blister-cloudflared'
$PublisherErrorLog = Join-Path $RuntimeRoot 'publisher-errors.log'
. (Join-Path $ProjectRoot 'scripts\launcher_process_ownership.ps1')

if ($Mode -eq 'LOCAL_REAL_ONE_JOB' -or $Mode -eq 'LOCAL_REAL') {
    $EnableProductionAuthority = $true
    if ([string]::IsNullOrWhiteSpace($MachineId)) { $MachineId = 'BLISTER-01' }
} elseif ($EnableProductionAuthority) {
    throw '-EnableProductionAuthority is valid only for LOCAL_REAL_ONE_JOB / LOCAL_REAL.'
}

if (-not ('BlisterAtomicFile' -as [type])) {
    Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
public static class BlisterAtomicFile {
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool MoveFileEx(string existingFile, string newFile, int flags);
}
'@
}

function Write-AtomicJson([string]$Path, [object]$Value) {
    $destination = [IO.Path]::GetFullPath($Path)
    $parent = [IO.Path]::GetDirectoryName($destination)
    if ([string]::IsNullOrWhiteSpace($parent)) { throw "Atomic JSON destination has no parent: $destination" }
    [IO.Directory]::CreateDirectory($parent) | Out-Null
    $token = [guid]::NewGuid().ToString('N')
    $temporary = [IO.Path]::GetFullPath((Join-Path $parent ('.' + [IO.Path]::GetFileName($destination) + '.' + $token + '.tmp')))
    $stream = $null
    try {
        $json = $Value | ConvertTo-Json -Depth 20
        $bytes = [Text.UTF8Encoding]::new($false).GetBytes($json)
        $stream = [IO.FileStream]::new($temporary, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush($true)
        $stream.Dispose(); $stream = $null

        for ($attempt = 0; $attempt -le 8; $attempt++) {
            try {
                # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH. Unlike the
                # .NET Framework File.Replace overload, this does not require a
                # nullable backup path and works for both first publish/update.
                if ([BlisterAtomicFile]::MoveFileEx($temporary, $destination, 0x1 -bor 0x8)) {
                    return
                }
                $win32 = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
                throw [ComponentModel.Win32Exception]::new($win32, "Atomic MoveFileEx failed for active status")
            } catch {
                $exception = $_.Exception
                $native = if ($exception.InnerException) { $exception.InnerException } else { $exception }
                $code = if ($native -is [ComponentModel.Win32Exception]) { $native.NativeErrorCode } else { $native.HResult -band 0xFFFF }
                # MoveFileEx can report ERROR_ACCESS_DENIED (5) while a Windows
                # reader temporarily lacks delete sharing. Retry remains bounded;
                # persistent ACL/configuration failures surface after retries.
                $transient = $code -in 5,32,33
                if ($transient -and $attempt -lt 8) {
                    Start-Sleep -Milliseconds (25 * [math]::Pow(2, [math]::Min($attempt, 4)))
                    continue
                }
                # Fallback to copy overwrite if MoveFileEx sharing collision persists
                if ($transient) {
                    try {
                        [IO.File]::Copy($temporary, $destination, $true)
                        Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue
                        return
                    } catch {}
                }
                $diagnostic = [ordered]@{
                    timestamp_utc=[DateTime]::UtcNow.ToString('o'); exception_type=$native.GetType().FullName
                    hresult=('0x{0:X8}' -f ($native.HResult -band 0xffffffff)); native_error=$code; message=$native.Message
                    source=$temporary; destination=$destination
                    source_rooted=[IO.Path]::IsPathRooted($temporary); destination_rooted=[IO.Path]::IsPathRooted($destination)
                    runtime_directory=$RuntimeRoot; attempt=$attempt
                } | ConvertTo-Json -Compress
                try { [IO.Directory]::CreateDirectory($RuntimeRoot) | Out-Null; [IO.File]::AppendAllText($PublisherErrorLog, $diagnostic + [Environment]::NewLine) } catch {}
                throw
            }
        }
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force }
    }
}

function Read-State {
    if (-not (Test-Path -LiteralPath $ActiveState -PathType Leaf)) { return $null }
    for ($attempt=0; $attempt -lt 3; $attempt++) {
        $stream = $reader = $null
        try {
            $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
            $stream = [IO.File]::Open([IO.Path]::GetFullPath($ActiveState), [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
            $reader = [IO.StreamReader]::new($stream, [Text.UTF8Encoding]::new($false), $true)
            return $reader.ReadToEnd() | ConvertFrom-Json
        } catch {
            if ($attempt -eq 2) { return $null }
            Start-Sleep -Milliseconds 20
        } finally {
            if ($null -ne $reader) { $reader.Dispose() } elseif ($null -ne $stream) { $stream.Dispose() }
        }
    }
}

function Publish-State($State) {
    $revision = [int64]$State.state_revision + 1
    if ($State -is [Collections.IDictionary]) {
        $State['state_revision']=$revision; $State['updated_at_utc']=[DateTime]::UtcNow.ToString('o')
    } else {
        $State | Add-Member -NotePropertyName state_revision -NotePropertyValue $revision -Force
        $State | Add-Member -NotePropertyName updated_at_utc -NotePropertyValue ([DateTime]::UtcNow.ToString('o')) -Force
    }
    Write-AtomicJson $ActiveState $State
}

function Get-StopRequestPath([string]$SessionId) {
    if ($SessionId -notmatch '^[0-9a-fA-F-]{36}$') { throw 'Invalid launcher session identity.' }
    return Join-Path $RuntimeRoot ("stop-$SessionId.request.json")
}

function Write-StopRequest([string]$SessionId) {
    $request = [ordered]@{schema_version='blister-stop-request/v1';session_id=$SessionId;requested_at_utc=[DateTime]::UtcNow.ToString('o');requester_pid=$PID}
    Write-AtomicJson (Get-StopRequestPath $SessionId) $request
}

function Test-StopRequested([string]$SessionId) {
    $path = Get-StopRequestPath $SessionId
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
    try { $request = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json; return $request.session_id -eq $SessionId }
    catch { return $false }
}

function Stop-OwnedSession($State, [string]$FinalStatus, [string]$Reason) {
    if ($null -eq $State) { return }
    if ($State.vision -and $State.vision.owned -and (Test-SameProcess $State.vision)) {
        $visionStopPath = if ($State.vision_stop_path) { [string]$State.vision_stop_path } else { Join-Path $State.log_directory 'vision.stop' }
        Write-Host "[GRACEFUL] Requesting VisionSession stop for PID $($State.vision.pid)."
        [IO.File]::WriteAllText([IO.Path]::GetFullPath($visionStopPath), $State.session_id, [Text.UTF8Encoding]::new($false))
        $deadline = [DateTime]::UtcNow.AddSeconds(20)
        while ((Test-SameProcess $State.vision) -and [DateTime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 200 }
        if (Test-SameProcess $State.vision) { [void](Stop-OwnedProcessTree $State.vision 'Vision interpreter after graceful timeout') }
        else { Write-Host '[GRACEFUL] VisionSession released its process.' }
    }
    if ($State.vision_wrapper -and $State.vision_wrapper.owned -and
        (!$State.vision -or [int]$State.vision_wrapper.pid -ne [int]$State.vision.pid)) {
        if (Test-SameProcess $State.vision_wrapper) {
            [void](Stop-OwnedProcessTree $State.vision_wrapper 'Vision wrapper after interpreter shutdown')
        }
    }
    Stop-OwnedProcess $State.backend_listener 'Backend listener'
    Stop-OwnedProcess $State.backend_wrapper 'Backend wrapper'
    if ($State.cloudflare -and $State.cloudflare.started_by_launcher) {
        $prev = $ErrorActionPreference
        try { $ErrorActionPreference = 'Continue'; docker stop $CloudflareContainer 2>&1 | Out-Null } finally { $ErrorActionPreference = $prev }
        Write-Host 'Stopped launcher-started Cloudflare container.'
    }
    if ($State.database_container -and $State.database_container.started_by_launcher) {
        $prev = $ErrorActionPreference
        try { $ErrorActionPreference = 'Continue'; docker stop $PostgresContainer 2>&1 | Out-Null } finally { $ErrorActionPreference = $prev }
        Write-Host 'Stopped launcher-started PostgreSQL container.'
    }
    if ($State.services) {
        $State.services.camera='STOPPED'; $State.services.vision_preview='STOPPED'; $State.services.yolo='STOPPED'; $State.services.canonical_runtime='STOPPED'
        $State.services.plc_connection='DISCONNECTED'; $State.services.plc_readiness='UNVERIFIED'; $State.services.gateway='STOPPED'
        $State.services.backend=$(if($State.backend_listener -and -not $State.backend_listener.owned){'REUSED_NOT_OWNED'}else{'STOPPED'})
        $State.services.web_scada=$(if($State.backend_listener -and -not $State.backend_listener.owned){'REUSED_NOT_OWNED'}else{'STOPPED'})
    }
    if ($State.telemetry) {
        $State.telemetry.object_uid=$null; $State.telemetry.model=$null; $State.telemetry.fps=$null
    }
    if ($State -is [Collections.IDictionary]) {
        $State['status']=$FinalStatus; $State['reason']=$Reason; $State['stopped_at_utc']=[DateTime]::UtcNow.ToString('o'); $State['active_owned_pids']=@()
    } else {
        $State | Add-Member -NotePropertyName status -NotePropertyValue $FinalStatus -Force
        $State | Add-Member -NotePropertyName reason -NotePropertyValue $Reason -Force
        $State | Add-Member -NotePropertyName stopped_at_utc -NotePropertyValue ([DateTime]::UtcNow.ToString('o')) -Force
        $State | Add-Member -NotePropertyName active_owned_pids -NotePropertyValue @() -Force
    }
    Publish-State $State
    Write-Host "Launcher-owned processes stopped with status=$FinalStatus reason=$Reason. Ledger, runtime history and production data were preserved."
}

if ($Stop) {
    [IO.Directory]::CreateDirectory($RuntimeRoot) | Out-Null
    $target = Read-State
    if ($null -eq $target) { Write-Host 'No launcher state found; STOP is idempotent.'; exit 0 }
    $requestedSession = if ($StopSessionId) { $StopSessionId } else { [string]$target.session_id }
    if ($requestedSession -ne [string]$target.session_id) { throw "STOP_SESSION_MISMATCH: requested=$requestedSession current=$($target.session_id)" }
    if ($target.status -eq 'STOPPED' -and -not (Test-SameProcess $target.coordinator)) {
        Write-Host "Session $requestedSession is already STOPPED; normalizing the same session idempotently."
    }

    if (Test-SameProcess $target.coordinator) {
        Write-StopRequest $requestedSession
        Write-Host "STOP requested for active session $requestedSession; coordinator remains authoritative writer."
        $deadline = [DateTime]::UtcNow.AddSeconds(45)
        do {
            Start-Sleep -Milliseconds 250
            $current = Read-State
            if ($current -and $current.session_id -ne $requestedSession) { throw 'STOP_SESSION_REPLACED: a newer session is active; old STOP will not act on it.' }
            if ($current -and $current.status -in 'STOPPED','ERROR' -and -not (Test-SameProcess $current.coordinator)) {
                Write-Host "Session $requestedSession completed STOP with status=$($current.status)."
                exit 0
            }
        } while ((Test-SameProcess $target.coordinator) -and [DateTime]::UtcNow -lt $deadline)
        if (Test-SameProcess $target.coordinator) { throw 'STOP_TIMEOUT: coordinator is still active; no second active.json writer was created.' }
    }

    # Dead-coordinator recovery takes the launcher lock before becoming the sole
    # active.json writer. It can only act on the exact stale session identity.
    $recoveryLock = [IO.File]::Open($LauncherLock, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
    try {
        if ($recoveryLock.Length -eq 0) { $recoveryLock.WriteByte(48); $recoveryLock.Flush() }
        try { $recoveryLock.Lock(0,1) } catch { throw 'STOP_RECOVERY_LOCKED: another coordinator owns lifecycle.' }
        $current = Read-State
        if ($null -eq $current -or $current.session_id -ne $requestedSession) { throw 'STOP_RECOVERY_SESSION_CHANGED: no action taken.' }
        if (Test-SameProcess $current.coordinator) { throw 'STOP_RECOVERY_COORDINATOR_ALIVE: no second writer allowed.' }
        Stop-OwnedSession $current 'STOPPED' 'RECOVERED_AFTER_COORDINATOR_EXIT'
    } finally {
        try { $recoveryLock.Unlock(0,1) } catch {}
        $recoveryLock.Dispose()
    }
    exit 0
}

if ($AtomicJsonSelfTestPath) {
    for ($index=1; $index -le $AtomicJsonSelfTestIterations; $index++) {
        Write-AtomicJson $AtomicJsonSelfTestPath ([ordered]@{schema_version='blister-system-launcher/v3';revision=$index;writer_pid=$PID})
    }
    Write-Host "[PASS] Atomic JSON self-test iterations=$AtomicJsonSelfTestIterations path=$([IO.Path]::GetFullPath($AtomicJsonSelfTestPath))"
    exit 0
}

function Assert-File([string]$Path, [string]$Label) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw "$Label missing: $Path" }
}

function Invoke-Probe([string]$Executable, [string[]]$Arguments, [string]$Label) {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $output = & $Executable @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previousPreference }
    if ($exitCode -ne 0) { throw "$Label failed: $($output -join ' ')" }
    Write-Host "[PASS] $Label"
}

function Get-PortOwner([int]$Port) {
    try {
        $row = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction Stop | Select-Object -First 1
        if ($row) { return [int]$row.OwningProcess }
    } catch {}
    $line = netstat -ano -p tcp | Select-String -Pattern (":$Port\s+.*LISTENING\s+(\d+)\s*$") | Select-Object -First 1
    if ($line -and $line.Matches.Count) { return [int]$line.Matches[0].Groups[1].Value }
    return $null
}

function Test-BackendUp([string]$HostHeader = '127.0.0.1') {
    try {
        Invoke-WebRequest -Uri 'http://127.0.0.1:8000/auth/me' -Headers @{Host=$HostHeader} -UseBasicParsing -TimeoutSec 2 | Out-Null
        return $true
    } catch {
        if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -in 401,403) { return $true }
        return $false
    }
}

function Test-BackendProcessIdentity([int]$ProcessId) {
    try {
        $row = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction Stop
        $command = [string]$row.CommandLine
        return $command -match '(?i)uvicorn' -and $command -match '(?i)backend\.main:app'
    } catch { return $false }
}

function Start-OwnedBackend([string]$SessionRoot, [string]$HostExecutable, [string]$BackendMode, [string]$Origin) {
    $stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffffffZ')
    $wrapperProcess = Start-Process -FilePath $HostExecutable -ArgumentList @('-NoProfile','-File',$BackendScript,'-Mode',$BackendMode,'-Origin',$Origin) `
        -WorkingDirectory $ProjectRoot -RedirectStandardOutput (Join-Path $SessionRoot "backend-$stamp.stdout.log") `
        -RedirectStandardError (Join-Path $SessionRoot "backend-$stamp.stderr.log") -PassThru -WindowStyle Hidden
    $identity = Get-ProcessIdentity $wrapperProcess.Id
    $wrapper = [ordered]@{pid=$identity.pid; start_utc=$identity.start_utc; owned=$true}
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    do { Start-Sleep -Milliseconds 250; $owner = Get-PortOwner 8000 } until ($owner -or [DateTime]::UtcNow -gt $deadline -or $wrapperProcess.HasExited)
    $originHost = ([Uri]$Origin).Host
    if (-not $owner -or -not (Test-BackendUp $originHost)) {
        if ($owner) {
            $listenerIdentity = Get-ProcessIdentity $owner
            if ($listenerIdentity) { Stop-OwnedProcess ([ordered]@{pid=$listenerIdentity.pid;start_utc=$listenerIdentity.start_utc;owned=$true}) 'Unhealthy backend listener' }
        }
        Stop-OwnedProcess $wrapper 'Backend wrapper'
        throw 'Backend did not become healthy; inspect backend.stderr.log.'
    }
    $identity = Get-ProcessIdentity $owner
    return [ordered]@{wrapper=$wrapper; listener=[ordered]@{pid=$identity.pid; start_utc=$identity.start_utc; owned=$true}}
}

function Test-RegionAvailable([string]$Path) {
    [IO.Directory]::CreateDirectory((Split-Path -Parent $Path)) | Out-Null
    $stream = [IO.File]::Open($Path, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
    try {
        if ($stream.Length -eq 0) { $stream.WriteByte(48); $stream.Flush() }
        try { $stream.Lock(0,1); $stream.Unlock(0,1); return $true }
        catch { return $false }
    } finally { $stream.Dispose() }
}

function Read-CanonicalHealth {
    if (-not (Test-Path -LiteralPath $CanonicalStatus -PathType Leaf)) { return $null }
    try {
        $value = Get-Content -LiteralPath $CanonicalStatus -Raw | ConvertFrom-Json
        $now = [DateTime]::UtcNow
        $age = ($now - [DateTime]::Parse($value.generated_at_utc).ToUniversalTime()).TotalSeconds
        $frameAge = if ($value.camera.last_frame_at_utc) { ($now - [DateTime]::Parse($value.camera.last_frame_at_utc).ToUniversalTime()).TotalSeconds } else { [double]::PositiveInfinity }
        $plcAge = if ($value.plc.last_successful_read_at_utc) { ($now - [DateTime]::Parse($value.plc.last_successful_read_at_utc).ToUniversalTime()).TotalSeconds } else { [double]::PositiveInfinity }
        $canonicalFresh = $age -ge -1 -and $age -le 3
        $cameraFresh = $canonicalFresh -and $frameAge -ge -1 -and $frameAge -le 3 -and $value.camera.status -eq 'STREAMING'
        $plcFresh = $canonicalFresh -and $plcAge -ge -1 -and $plcAge -le 5 -and $value.plc.status -eq 'CONNECTED'
        return [ordered]@{
            runtime_session_id=$value.runtime_session_id
            vision_session_id=$value.vision_session_id
            generated_at_utc=$value.generated_at_utc
            state=if ($canonicalFresh) {$value.state} else {'STALE'}
            error_code=$(if($value.error_detail -and $value.error_detail.code){$value.error_detail.code}else{$value.error})
            error_message=$(if($value.error_detail -and $value.error_detail.message){$value.error_detail.message}else{$value.error})
            age_seconds=[math]::Round($age,2)
            camera=if ($cameraFresh) {'STREAMING'} elseif ($canonicalFresh) {$value.camera.status} else {'STALE'}
            camera_age_seconds=if ([double]::IsPositiveInfinity($frameAge)) {$null} else {[math]::Round($frameAge,2)}
            frame_id=if ($cameraFresh) {$value.camera.frame_id} else {$null}
            plc_connectivity=if ($plcFresh) {'CONNECTED'} elseif ($canonicalFresh) {$value.plc.status} else {'STALE'}
            plc_age_seconds=if ([double]::IsPositiveInfinity($plcAge)) {$null} else {[math]::Round($plcAge,2)}
            plc_response_count=if ($plcFresh) {$value.plc.response_count} else {$null}
            plc_readiness=if ($plcFresh) {$value.plc.readiness} else {'UNVERIFIED'}
            gateway=$value.gateway.status
            gateway_source_valid=$canonicalFresh -and $value.gateway.status -eq 'HOLDING_INVALID_CANDIDATES' -and $value.gateway.source2 -eq 'BLOCKED'
            candidates=$value.gateway.candidate_count
            queue=$value.gateway.queue_depth
            recipe=$value.quality_recipe.approval_status
            plc_write=$value.safety.plc_write_performed
            auto_motion=$value.safety.motion_command_created
            object_uid=if ($cameraFresh) {$value.camera.latest_object.object_uid} else {$null}
            model=if ($cameraFresh) {$value.camera.model.profile} else {$null}
            fps=if ($cameraFresh) {$value.camera.fps} else {$null}
            quality=if ($cameraFresh) {$value.camera.latest_object.quality_status} else {'UNKNOWN'}
        }
    } catch { return [ordered]@{state='ERROR'; error_code='STATUS_READ_FAILED'; error_message=$_.Exception.Message} }
}

function Test-DatabaseUp {
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $ProjectPython -B -c "from database.connection import get_connection; c=get_connection(); c.set_session(readonly=True); x=c.cursor(); x.execute('SELECT 1'); assert x.fetchone()==(1,); c.rollback(); c.close()" 2>$null
        return $LASTEXITCODE -eq 0
    } finally { $ErrorActionPreference = $previousPreference }
}

function Get-DockerContainerState([string]$Name) {
    $value = docker inspect --format '{{.State.Status}}' $Name 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return [string]$value
}

function Ensure-Postgres {
    if (Test-DatabaseUp) { return [ordered]@{status='UP'; started_by_launcher=$false; container=$null} }
    docker info --format '{{.ServerVersion}}' 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL is DOWN and Docker Desktop engine is unavailable. Start Docker Desktop, then press START SYSTEM again.' }
    $state = Get-DockerContainerState $PostgresContainer
    if ($null -eq $state) { throw "PostgreSQL is DOWN and existing container '$PostgresContainer' was not found. Launcher will not create or migrate a database." }
    $started = $false
    if ($state -ne 'running') {
        docker start $PostgresContainer 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Could not start existing PostgreSQL container '$PostgresContainer'." }
        $started = $true
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    do { Start-Sleep -Milliseconds 500 } until ((Test-DatabaseUp) -or [DateTime]::UtcNow -gt $deadline)
    if (-not (Test-DatabaseUp)) {
        if ($started) { docker stop $PostgresContainer 2>$null | Out-Null }
        throw 'PostgreSQL container started but configured database did not become readable; no migration was attempted.'
    }
    return [ordered]@{status='UP'; started_by_launcher=$started; container=$PostgresContainer}
}

function Get-QuickTunnelUrl {
    $prev = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $logs = docker logs --tail 100 $CloudflareContainer 2>&1 | Out-String
    } finally { $ErrorActionPreference = $prev }
    $matches = [regex]::Matches($logs, 'https://[a-z0-9-]+\.trycloudflare\.com')
    if ($matches.Count -eq 0) { return $null }
    return $matches[$matches.Count-1].Value
}

function Ensure-QuickTunnel {
    $prev = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        docker info --format '{{.ServerVersion}}' 2>&1 | Out-Null
        $engineOk = ($LASTEXITCODE -eq 0)
    } finally { $ErrorActionPreference = $prev }
    if (-not $engineOk) { throw 'REMOTE mode requires Docker Desktop; engine is unavailable.' }

    $state = Get-DockerContainerState $CloudflareContainer
    $started = $false
    if ($state -ne 'running') {
        $prev = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            docker rm -f $CloudflareContainer 2>&1 | Out-Null
            & docker compose -f $CloudflareCompose up -d cloudflared 2>&1 | Out-Null
            $startExit = $LASTEXITCODE
        } finally { $ErrorActionPreference = $prev }
        if ($startExit -ne 0) { throw 'Cloudflare Quick Tunnel container failed to start.' }
        $started = $true
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(30); $url = $null
    do { Start-Sleep -Milliseconds 500; $url = Get-QuickTunnelUrl } until ($url -or [DateTime]::UtcNow -gt $deadline)
    if (-not $url) {
        if ($started) {
            $prev = $ErrorActionPreference
            try { $ErrorActionPreference = 'Continue'; docker stop $CloudflareContainer 2>&1 | Out-Null } finally { $ErrorActionPreference = $prev }
        }
        throw 'Cloudflare started but no current trycloudflare.com URL was discovered.'
    }
    return [ordered]@{status='UP'; started_by_launcher=$started; container=$CloudflareContainer; url=$url}
}

Assert-File $BackendScript 'Backend startup script'
Assert-File $ProjectPython 'Project Python'
Assert-File $VisionPython 'Approved Vision Python'
Assert-File $VisionPythonWindowed 'Approved Vision windowed Python'
Assert-File $VisionEntrypoint 'Vision entrypoint'
Assert-File $VisionModel 'Approved YOLO model'
Assert-File $VisionRoi 'Approved detection ROI'
if ($Mode -eq 'REMOTE_REAL_READ_ONLY' -or $Mode -eq 'REMOTE_REAL') { Assert-File $CloudflareCompose 'Cloudflare Compose file' }
if ($Mode -ne 'LOCAL_OFFLINE_SIMULATION' -and $AutoStartBaslerLive -and -not $CameraReleasedConfirmed) {
    throw 'Auto-start BASLER LIVE requires -CameraReleasedConfirmed.'
}
Invoke-Probe $ProjectPython @('-B','-c',"import fastapi,uvicorn,psycopg2,pydantic; print('backend-env-ok')") 'Backend Python environment'
Invoke-Probe $VisionPython @('-B','-c',"import cv2,pypylon,ultralytics; print('vision-env-ok')") 'Vision Python environment'
& $BackendScript -Mode Local -ValidateOnly
if ($LASTEXITCODE -ne 0) { throw 'Backend startup validation failed.' }
Write-Host '[PASS] Backend startup contract'
if ($Mode -eq 'REMOTE_REAL_READ_ONLY' -or $Mode -eq 'REMOTE_REAL') {
    foreach ($offlineOrigin in @('https://offline-a.trycloudflare.com','https://offline-b.trycloudflare.com')) {
        & $BackendScript -Mode Tunnel -Origin $offlineOrigin -ValidateOnly
        if ($LASTEXITCODE -ne 0) { throw 'Remote backend origin validation failed.' }
    }
    Write-Host '[PASS] Remote changing-origin security contract (offline only)'
}

if ($ValidateOnly) {
    Write-Host '[VALIDATION ONLY] No database, network, camera, PLC, backend, browser or Vision process was started.'
    exit 0
}

[IO.Directory]::CreateDirectory($RuntimeRoot) | Out-Null
$lockStream = [IO.File]::Open($LauncherLock, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
$state = $null
$databaseContainer = $null
$cloudflare = $null
$backendWrapper = $null
$backendListener = $null
$visionRecord = $null
$visionWrapperRecord = $null
$visionProcess = $null
$failure = $null
$stopReason = $null
try {
    if ($lockStream.Length -eq 0) { $lockStream.WriteByte(48); $lockStream.Flush() }
    try { $lockStream.Lock(0,1) }
    catch {
        $existing = Read-State
        Write-Host "Launcher is already active. Session: $($existing.session_id); no duplicate process started."
        exit 0
    }

    # The lock proves that an older coordinator cannot still publish. Recover
    # only launcher-owned children from its exact recorded identity.
    $previousState = Read-State
    if ($previousState -and $previousState.status -notin 'STOPPED','ERROR' -and -not (Test-SameProcess $previousState.coordinator)) {
        Write-Host "[RECOVERY] Stale session $($previousState.session_id) has no live coordinator."
        Stop-OwnedSession $previousState 'STOPPED' 'RECOVERED_BEFORE_NEW_START'
    }

    $sessionId = [guid]::NewGuid().ToString()
    $sessionRoot = Join-Path $RuntimeRoot ('run-' + (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssfffffffZ') + '-' + $sessionId)
    [IO.Directory]::CreateDirectory($sessionRoot) | Out-Null
    $visionStopPath = Join-Path $sessionRoot 'vision.stop'
    $visionIdentityPath = Join-Path $sessionRoot 'vision.process.json'
    $visionIdentityToken = [guid]::NewGuid().ToString('N')
    $hostExecutable = (Get-Process -Id $PID).Path
    $coordinatorIdentity = Get-ProcessIdentity $PID
    $state = [ordered]@{
        schema_version='blister-system-launcher/v3'; session_id=$sessionId; mode=$Mode
        requested_mode=$Mode; effective_mode=$Mode; status='STARTING'; reason='PREFLIGHT'
        local_only=($Mode -ne 'REMOTE_REAL_READ_ONLY' -and $Mode -ne 'REMOTE_REAL'); machine_id=$(if($Mode -eq 'LOCAL_REAL_ONE_JOB'){$MachineId}else{$null})
        state_revision=0; updated_at_utc=$null; started_at_utc=[DateTime]::UtcNow.ToString('o'); stopped_at_utc=$null
        log_directory=$sessionRoot; dashboard_url=$DashboardUrl; vision_stop_path=$visionStopPath
        coordinator=[ordered]@{pid=$coordinatorIdentity.pid; start_utc=$coordinatorIdentity.start_utc; owned=$true}
        active_owned_pids=@($PID)
        database='STARTING'; database_container=$null; cloudflare=$null; backend_wrapper=$null; backend_listener=$null
        vision=$null; vision_wrapper=$null; vision_identity_path=$visionIdentityPath
        canonical_runtime_session_id=$null; canonical_vision_session_id=$null
        services=[ordered]@{database='STARTING';backend='STARTING';camera='STARTING';vision_preview='STARTING';yolo='STARTING';canonical_runtime='STARTING';gateway='BLOCKED';plc_connection='CONNECTING';plc_readiness='UNVERIFIED';web_scada='STARTING';cloudflare='OPTIONAL_OFF'}
        telemetry=[ordered]@{object_uid=$null;model=$null;fps=$null;candidates=0;queue=0;quality='UNKNOWN';recipe='PROPOSED';plc_write_performed=$false;motion_command_created=$false}
        safety=[ordered]@{plc_write_enabled=$false;auto_motion_enabled=$false;mailbox_production_enabled=$false;production_authority_capable=($Mode -eq 'LOCAL_REAL_ONE_JOB')}
        startup=[ordered]@{last_stage='SESSION_COMMITTED';exception=$null;coordinator_exit_code=$null;gateway_connector_status='NOT_STARTED';plc_connector_status='NOT_STARTED'}
    }
    Publish-State $state

    # PostgreSQL is required for login/domain APIs. Reuse/start only the exact
    # existing container; never create or migrate a database.
    $state.startup.last_stage='DATABASE_PREFLIGHT'; Publish-State $state
    $databaseContainer = Ensure-Postgres
    $state.database='UP'; $state.database_container=$databaseContainer; $state.services.database='UP'; Publish-State $state
    Write-Host "[PASS] PostgreSQL read-only connection; container-started-by-launcher=$($databaseContainer.started_by_launcher)."

    $routeLabel = $null
    try {
        $route = Find-NetRoute -RemoteIPAddress '192.168.0.10' -ErrorAction Stop | Select-Object -First 1
        if ($route) { $routeLabel = $route.InterfaceAlias }
    } catch {}
    if (-not $routeLabel) {
        $routeLine = route.exe print -4 | Select-String -Pattern '^\s*192\.168\.0\.0\s+255\.255\.255\.0\s+On-link\s+192\.168\.0\.20\s+' | Select-Object -First 1
        if ($routeLine) { $routeLabel = 'route-table 192.168.0.20/24' }
    }
    if ($Mode -eq 'LOCAL_OFFLINE_SIMULATION') { Write-Host '[OFFLINE] Simulation mode: Physical camera and PLC network bypass enabled.' }
    elseif (-not $routeLabel) { Write-Host '[DEGRADED] No Windows route to PLC 192.168.0.10; Web/Camera may start but PLC stays DISCONNECTED.' }
    else { Write-Host "[PASS] PLC LAN route via $routeLabel; no PLC packet sent by preflight." }

    $state.startup.last_stage='NETWORK_PREFLIGHT'; $state.startup.plc_connector_status=$(if($routeLabel){'ROUTE_AVAILABLE'}else{'ROUTE_UNAVAILABLE'}); Publish-State $state
    $backendMode = 'Local'
    $backendOrigin = 'http://127.0.0.1:8000'
    if ($Mode -eq 'REMOTE_REAL_READ_ONLY' -or $Mode -eq 'REMOTE_REAL') {
        $cloudflare = Ensure-QuickTunnel
        $backendMode = 'Tunnel'; $backendOrigin = $cloudflare.url
        & $BackendScript -Mode Tunnel -Origin $backendOrigin -ValidateOnly
        if ($LASTEXITCODE -ne 0) { throw 'Tunnel backend security validation failed.' }
        Write-Host "[PASS] Current Quick Tunnel URL discovered: $backendOrigin"
    }
    $dashboardUrl = $backendOrigin + '/dashboard/'
    $state.dashboard_url=$dashboardUrl; $state.cloudflare=$cloudflare
    $backendHost = ([Uri]$backendOrigin).Host
    $backendPortOwner = Get-PortOwner 8000
    if ($backendPortOwner) {
        $knownRemote = $previousState -and $previousState.mode -eq $Mode -and $previousState.dashboard_url -eq $dashboardUrl -and `
                       $previousState.backend_listener -and [int]$previousState.backend_listener.pid -eq $backendPortOwner
        $modeAllowed = ($Mode -ne 'REMOTE_REAL_READ_ONLY') -or $knownRemote
        if ($Mode -eq 'REMOTE_REAL' -and -not $knownRemote) { $modeAllowed = $false }
        if (-not $modeAllowed -or -not (Test-BackendProcessIdentity $backendPortOwner) -or -not (Test-BackendUp $backendHost)) {
            throw "Port 8000 is occupied but backend identity/origin does not match requested mode."
        }
        $backendListener = [ordered]@{pid=$backendPortOwner; start_utc=(Get-ProcessIdentity $backendPortOwner).start_utc; owned=$false}
        Write-Host "[REUSE] Backend UP on port 8000, PID $backendPortOwner."
    } else {
        $startedBackend = Start-OwnedBackend $sessionRoot $hostExecutable $backendMode $backendOrigin
        $backendWrapper = $startedBackend.wrapper; $backendListener = $startedBackend.listener
        Write-Host "[STARTED] Backend UP, PID $($backendListener.pid)."
    }
    $state.backend_wrapper=$backendWrapper; $state.backend_listener=$backendListener; $state.services.backend='UP'; $state.services.web_scada='UP'; $state.startup.last_stage='BACKEND_READY'
    $remoteHealth = 'OPTIONAL_OFF'
    if ($Mode -eq 'REMOTE_REAL_READ_ONLY' -or $Mode -eq 'REMOTE_REAL') {
        try {
            $response = Invoke-WebRequest -Uri $dashboardUrl -UseBasicParsing -TimeoutSec 10
            $remoteHealth = if ($response.StatusCode -eq 200) {'UP'} else {'DEGRADED'}
        } catch { $remoteHealth = 'DEGRADED'; Write-Host '[DEGRADED] Quick Tunnel URL was assigned but external dashboard health check failed; security settings were not weakened.' }
    }
    $state.services.cloudflare=$remoteHealth; Publish-State $state

    $state.startup.last_stage='VISION_STARTING'; Publish-State $state
    $canonicalBaselineHealth = Read-CanonicalHealth
    $canonicalBaselineRuntimeSessionId = if ($canonicalBaselineHealth) { $canonicalBaselineHealth.runtime_session_id } else { $null }
    $expectedCanonicalRuntimeSessionId = $null
    $cameraAvailable = Test-RegionAvailable $CameraOwnerLock
    $plcPollerAvailable = Test-RegionAvailable $PlcOwnerLock
    if (-not $cameraAvailable -or -not $plcPollerAvailable) {
        $health = Read-CanonicalHealth
        if ($health -and $health.state -ne 'STALE' -and $health.camera -in 'STREAMING','IDLE') {
            Write-Host "[REUSE] Existing canonical Vision owner; camera=$($health.camera), PLC=$($health.plc_connectivity)."
            $state.services.vision_preview='EXTERNAL_OWNER'
            $expectedCanonicalRuntimeSessionId = $health.runtime_session_id
        } else {
            throw 'Camera or PLC poller lock is owned but no fresh canonical runtime is visible. Stop the owning application manually.'
        }
    } else {
        $oldModel = [Environment]::GetEnvironmentVariable('BLISTER_VISION_MODEL','Process')
        $oldRoi = [Environment]::GetEnvironmentVariable('BLISTER_DETECTION_ROI','Process')
        try {
            [Environment]::SetEnvironmentVariable('BLISTER_VISION_MODEL',$VisionModel,'Process')
            [Environment]::SetEnvironmentVariable('BLISTER_DETECTION_ROI',$VisionRoi,'Process')
            $visionExecutable = $VisionPython
            $visionArgs = @('-X','utf8','-B',$VisionEntrypoint,
                '--launcher-identity-file',$visionIdentityPath,
                '--launcher-identity-token',$visionIdentityToken,
                '--launcher-session-id',$sessionId)
            if (Test-Path -LiteralPath $VisionShowPath) { Remove-Item -LiteralPath $VisionShowPath -Force -ErrorAction SilentlyContinue }
            if ($Mode -in 'LOCAL_OFFLINE_SIMULATION', 'LOCAL_OFFLINE') {
                $visionArgs += @('--headless','--replay','--launcher-stop-file',$visionStopPath)
                $state.services.vision_preview='HEADLESS_REPLAY'
            } elseif ($AutoStartBaslerLive) {
                $visionExecutable = $VisionPythonWindowed
                $visionArgs += @('--gui-auto-live','--basler-live','--camera-released-confirmed','--launcher-stop-file',$visionStopPath,'--start-hidden','--launcher-show-file',$VisionShowPath)
                $state.services.vision_preview='STARTING'
            }
            $visionProcess = Start-Process -FilePath $visionExecutable -ArgumentList $visionArgs `
                -WorkingDirectory $ProjectRoot -RedirectStandardOutput (Join-Path $sessionRoot 'vision.stdout.log') `
                -RedirectStandardError (Join-Path $sessionRoot 'vision.stderr.log') -PassThru
        } finally {
            [Environment]::SetEnvironmentVariable('BLISTER_VISION_MODEL',$oldModel,'Process')
            [Environment]::SetEnvironmentVariable('BLISTER_DETECTION_ROI',$oldRoi,'Process')
        }
        $identity = Get-ProcessIdentity $visionProcess.Id
        $visionWrapperRecord = [ordered]@{pid=$identity.pid; start_utc=$identity.start_utc; parent_pid=$identity.parent_pid; executable_path=$identity.executable_path; owned=$true; ownership_basis='START_PROCESS_HANDLE'}
        $state.vision_wrapper=$visionWrapperRecord; Publish-State $state
        $visionRecord = Wait-VisionProcessIdentity $visionIdentityPath $visionIdentityToken $visionExecutable $sessionId $visionWrapperRecord
        if ($Mode -eq 'LOCAL_OFFLINE_SIMULATION') { Write-Host "[STARTED] Headless Vision REPLAY loop PID $($visionRecord.pid), wrapper PID $($visionWrapperRecord.pid)." }
        elseif ($AutoStartBaslerLive -and $Mode -eq 'LOCAL_REAL_READ_ONLY') { Write-Host "[STARTED] Existing Vision GUI auto-live interpreter PID $($visionRecord.pid), wrapper PID $($visionWrapperRecord.pid); stdout/stderr retained in session logs." }
        elseif ($AutoStartBaslerLive) { Write-Host "[STARTED] Existing VisionSession BASLER LIVE headless PID $($visionProcess.Id)." }
        else { Write-Host "[STARTED] Vision UI PID $($visionProcess.Id); system remains DEGRADED until operator presses Vision Start." }
    }
    $ownedPids=@($PID)
    foreach($record in @($backendWrapper,$backendListener,$visionWrapperRecord,$visionRecord)) { if($record -and $record.owned -and [int]$record.pid -notin $ownedPids){$ownedPids += [int]$record.pid} }
    $state.active_owned_pids=$ownedPids; $state.vision=$visionRecord; $state.vision_wrapper=$visionWrapperRecord; $state.reason='WAITING_FOR_REAL_LIVE'; $state.startup.last_stage='RUNTIME_HEALTH_WAIT'; $state.startup.gateway_connector_status='CANONICAL_BLOCKED_GATEWAY'; Publish-State $state
    Write-Host "Session: $sessionId"
    Write-Host "Logs: $sessionRoot"
    Write-Host "Dashboard: $dashboardUrl"
    if (-not $NoBrowser) {
        $appBrowser = @(
            (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'),
            (Join-Path $env:ProgramFiles 'Microsoft\Edge\Application\msedge.exe'),
            (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'),
            (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe')
        ) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
        if ($appBrowser) {
            Start-Process -FilePath $appBrowser -ArgumentList @("--app=$dashboardUrl") | Out-Null
        } else {
            Start-Process $dashboardUrl | Out-Null
        }
    }
    Write-Host 'PLC WRITE DISABLED | AUTO MOTION DISABLED | Ctrl+C stops launcher-owned services.'

    $backendRestartRemaining = 1
    $previousFrameId = $null; $lastFrameProgress = $null
    $previousPlcResponses = $null; $lastPlcProgress = $null
    $startupDeadline = [DateTime]::UtcNow.AddSeconds(120)
    while ($true) {
        Start-Sleep -Milliseconds 500
        if (Test-StopRequested $sessionId) { $stopReason='OPERATOR_STOP_REQUESTED'; break }
        if ($visionRecord -and -not (Test-SameProcess $visionRecord)) {
            $identityState = $null
            try { $identityState = Get-Content -LiteralPath $visionIdentityPath -Raw | ConvertFrom-Json } catch {}
            $exitCode = if ($identityState) {$identityState.exit_code} else {$null}
            $terminalState = if ($identityState) {$identityState.state} else {'IDENTITY_UNAVAILABLE'}
            $terminalError = if ($identityState -and $identityState.error_message) {$identityState.error_message} else {'NO_REPORTED_ERROR'}
            $phase = if ($lastFrameProgress) {'RUNTIME'} else {'STARTUP'}
            throw "VISION_EXITED_DURING_$phase state=$terminalState exit_code=$exitCode error=$terminalError; inspect vision stdout/stderr."
        }

        $health = Read-CanonicalHealth
        if ($health) {
            if ($expectedCanonicalRuntimeSessionId) {
                if ($health.runtime_session_id -ne $expectedCanonicalRuntimeSessionId) {
                    throw "CANONICAL_SESSION_CHANGED_UNEXPECTEDLY expected=$expectedCanonicalRuntimeSessionId actual=$($health.runtime_session_id)"
                }
            } elseif ($canonicalBaselineRuntimeSessionId -and $health.runtime_session_id -eq $canonicalBaselineRuntimeSessionId) {
                # Do not consume a fresh-looking ERROR/RUNNING document left by the prior runtime.
                $health = $null
            } else {
                $expectedCanonicalRuntimeSessionId = $health.runtime_session_id
                $state.canonical_runtime_session_id = $health.runtime_session_id
            }
        }
        if ($health -and $health.state -eq 'ERROR') {
            if ($health.error_code -eq 'SNAPSHOT_QUEUE_OVERFLOW_NEWEST_REJECTED') {
                Write-Warning "CANONICAL_RUNTIME_ERROR code=$($health.error_code) message=$($health.error_message) runtime_session_id=$($health.runtime_session_id) vision_session_id=$($health.vision_session_id)"
            } else {
                throw "CANONICAL_RUNTIME_ERROR code=$($health.error_code) message=$($health.error_message) runtime_session_id=$($health.runtime_session_id) vision_session_id=$($health.vision_session_id)"
            }
        }
        $backendUp = Test-BackendUp $backendHost
        if (-not $backendUp -and $backendListener -and $backendListener.owned -and $backendRestartRemaining -gt 0) {
            Write-Host '[RECOVERY] Launcher-owned backend is DOWN; starting one replacement.'
            $backendRestartRemaining--
            Stop-OwnedProcess $backendListener 'Backend listener'
            Stop-OwnedProcess $backendWrapper 'Backend wrapper'
            $startedBackend = Start-OwnedBackend $sessionRoot $hostExecutable $backendMode $backendOrigin
            $backendWrapper = $startedBackend.wrapper; $backendListener = $startedBackend.listener
            $state.backend_wrapper=$backendWrapper; $state.backend_listener=$backendListener
            $backendUp = $true
        }

        if ($health -and $health.frame_id -ne $null -and $health.frame_id -ne $previousFrameId) {
            $previousFrameId=$health.frame_id; $lastFrameProgress=[DateTime]::UtcNow
        }
        if ($health -and $health.plc_response_count -ne $null -and $health.plc_response_count -ne $previousPlcResponses) {
            $previousPlcResponses=$health.plc_response_count; $lastPlcProgress=[DateTime]::UtcNow
        }
        $frameProgressFresh = $lastFrameProgress -and ([DateTime]::UtcNow-$lastFrameProgress).TotalSeconds -le 3
        $plcProgressFresh = $lastPlcProgress -and ([DateTime]::UtcNow-$lastPlcProgress).TotalSeconds -le 5

        if ($health) {
            $state.canonical_runtime_session_id=$health.runtime_session_id
            $state.canonical_vision_session_id=$health.vision_session_id
            $state.services.backend=$(if($backendUp){'UP'}else{'DOWN'})
            if ($visionRecord -and $Mode -eq 'LOCAL_OFFLINE_SIMULATION') { $state.services.vision_preview='REPLAY' }
            elseif ($visionRecord -and $Mode -in @('LOCAL_REAL_READ_ONLY', 'LOCAL_REAL', 'REMOTE_REAL')) { $state.services.vision_preview='OPEN' }
            elseif ($visionRecord -and $Mode -eq 'REMOTE_REAL_READ_ONLY') { $state.services.vision_preview='HEADLESS' }
            $state.services.camera=$health.camera; $state.services.yolo=$(if($frameProgressFresh){'RUNNING'}else{'STALE'})
            $state.services.canonical_runtime=$health.state; $state.services.gateway=$health.gateway
            $state.services.plc_connection=$health.plc_connectivity; $state.services.plc_readiness=$health.plc_readiness
            $state.telemetry.object_uid=$health.object_uid; $state.telemetry.model=$health.model; $state.telemetry.fps=$health.fps
            $state.telemetry.candidates=$health.candidates; $state.telemetry.queue=$health.queue; $state.telemetry.quality=$health.quality; $state.telemetry.recipe=$health.recipe
            $state.telemetry.plc_write_performed=$health.plc_write; $state.telemetry.motion_command_created=$health.auto_motion
            if ($Mode -eq 'LOCAL_OFFLINE_SIMULATION') {
                $state.services.plc_connection = if ($health.plc_connectivity -eq 'CONNECTED') { 'CONNECTED' } else { 'SIMULATED' }
                $state.services.plc_readiness = 'SIMULATION_READY'
                $ready = $backendUp -and $health.state -eq 'RUNNING' -and ($health.camera -in 'STREAMING','REPLAY') -and $frameProgressFresh
                if ($ready) {
                    $state.status='RUNNING'; $state.reason='SIMULATION_READY'; $state.startup.last_stage='RUNNING'; $state.startup.plc_connector_status='OFFLINE_SIMULATION'
                } elseif (-not $lastFrameProgress -and [DateTime]::UtcNow -lt $startupDeadline) {
                    $state.status='STARTING'; $state.reason='WAITING_FOR_FIRST_INFERENCE'
                } elseif (-not $lastFrameProgress) {
                    throw 'VISION_START_TIMEOUT: no fresh REPLAY frame/inference within 120 seconds.'
                } else {
                    $state.status='DEGRADED'; $state.reason='SIMULATION_HEALTH_INCOMPLETE'
                }
            } else {
                $ready = $backendUp -and $health.state -eq 'RUNNING' -and $health.camera -eq 'STREAMING' -and $frameProgressFresh -and `
                         $health.plc_connectivity -eq 'CONNECTED' -and $plcProgressFresh -and $health.gateway_source_valid -and $remoteHealth -ne 'DEGRADED'
                if ($ready) { $state.status='RUNNING'; $state.reason='AUTHORITATIVE_HEALTH_READY'; $state.startup.last_stage='RUNNING'; $state.startup.plc_connector_status='READ_CONNECTED' }
                elseif (-not $lastFrameProgress -and [DateTime]::UtcNow -lt $startupDeadline) { $state.status='STARTING'; $state.reason='WAITING_FOR_FIRST_INFERENCE' }
                elseif (-not $lastFrameProgress) { throw 'VISION_START_TIMEOUT: no fresh REAL_LIVE frame/inference within 120 seconds.' }
                else { $state.status='DEGRADED'; $state.reason='AUTHORITATIVE_HEALTH_INCOMPLETE_OR_STALE' }
            }
        } else {
            $state.status=$(if([DateTime]::UtcNow -lt $startupDeadline){'STARTING'}else{'DEGRADED'})
            $state.reason='CANONICAL_STATUS_MISSING'
            $state.services.camera='STALE'; $state.services.yolo='STALE'; $state.services.canonical_runtime='NO_DATA'
            $state.services.plc_connection='STALE'; $state.services.plc_readiness='UNVERIFIED'
            $state.telemetry.object_uid=$null; $state.telemetry.model=$null; $state.telemetry.fps=$null
        }
        Publish-State $state
    }
} catch {
    $failure = $_
    if ($state -and $state.startup) { $state.startup.exception=$failure.Exception.Message; $state.startup.coordinator_exit_code=1 }
    Write-Host "[ERROR] $($failure.Exception.GetType().FullName): $($failure.Exception.Message)"
} finally {
    if ($state) {
        try {
            if ($failure) { Stop-OwnedSession $state 'ERROR' ('COORDINATOR_FAILED: ' + $failure.Exception.Message) }
            else { $state.startup.coordinator_exit_code=0; Stop-OwnedSession $state 'STOPPED' $(if($stopReason){$stopReason}else{'COORDINATOR_EXITED'}) }
        } catch { Write-Host "[ERROR] Cleanup/status publication failed: $($_.Exception.GetType().FullName): $($_.Exception.Message)" }
    }
    try { $lockStream.Unlock(0,1) } catch {}
    $lockStream.Dispose()
}
if ($failure) { throw $failure }
