# Exact Windows process identity and bounded launcher-owned cleanup.
# Toolhelp avoids WMI/CIM permissions. No process is stopped by name alone.

if (-not ('BlisterProcessSnapshot' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class BlisterProcessSnapshot {
    const uint TH32CS_SNAPPROCESS = 0x00000002;
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Auto)]
    struct PROCESSENTRY32 {
        public uint dwSize, cntUsage, th32ProcessID;
        public IntPtr th32DefaultHeapID;
        public uint th32ModuleID, cntThreads, th32ParentProcessID;
        public int pcPriClassBase;
        public uint dwFlags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst=260)] public string szExeFile;
    }
    public sealed class Entry {
        public int ProcessId { get; set; }
        public int ParentProcessId { get; set; }
        public string ExeName { get; set; }
    }
    [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint id);
    [DllImport("kernel32.dll", CharSet=CharSet.Auto, SetLastError=true)] static extern bool Process32First(IntPtr snapshot, ref PROCESSENTRY32 entry);
    [DllImport("kernel32.dll", CharSet=CharSet.Auto, SetLastError=true)] static extern bool Process32Next(IntPtr snapshot, ref PROCESSENTRY32 entry);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    public static Entry[] Read() {
        var values = new List<Entry>();
        IntPtr handle = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if (handle == new IntPtr(-1)) return values.ToArray();
        try {
            var row = new PROCESSENTRY32(); row.dwSize = (uint)Marshal.SizeOf(row);
            if (Process32First(handle, ref row)) do {
                values.Add(new Entry { ProcessId=(int)row.th32ProcessID,
                    ParentProcessId=(int)row.th32ParentProcessID, ExeName=row.szExeFile });
                row.dwSize = (uint)Marshal.SizeOf(row);
            } while (Process32Next(handle, ref row));
        } finally { CloseHandle(handle); }
        return values.ToArray();
    }
}
'@
}

function Get-ProcessSnapshotEntry([int]$Id) {
    return @([BlisterProcessSnapshot]::Read() | Where-Object ProcessId -eq $Id)[0]
}

function Get-ProcessIdentity([int]$Id) {
    $process = Get-Process -Id $Id -ErrorAction SilentlyContinue
    if ($null -eq $process) { return $null }
    try {
        $entry = Get-ProcessSnapshotEntry $Id
        if ($null -eq $entry) { return $null }
        $executable = if ($process.Path) { [IO.Path]::GetFullPath([string]$process.Path) } else { $null }
        return [ordered]@{
            pid=$process.Id
            start_utc=$process.StartTime.ToUniversalTime().ToString('o')
            parent_pid=[int]$entry.ParentProcessId
            executable_path=$executable
        }
    } catch { return $null }
}

function Test-SameProcess($Record) {
    if ($null -eq $Record -or $null -eq $Record.pid -or $null -eq $Record.start_utc) { return $false }
    $current = Get-ProcessIdentity ([int]$Record.pid)
    if ($null -eq $current -or $current.start_utc -ne [string]$Record.start_utc) { return $false }
    if ($Record.executable_path) {
        if (-not $current.executable_path -or
            -not [string]::Equals([IO.Path]::GetFullPath([string]$Record.executable_path),
                                  [IO.Path]::GetFullPath([string]$current.executable_path),
                                  [StringComparison]::OrdinalIgnoreCase)) { return $false }
    }
    return $true
}

function Test-ProcessDescendant($Child, $Ancestor) {
    if (-not (Test-SameProcess $Child) -or -not (Test-SameProcess $Ancestor)) { return $false }
    if ([int]$Child.pid -eq [int]$Ancestor.pid) { return $true }
    $cursor = Get-ProcessIdentity ([int]$Child.pid)
    for ($depth=0; $depth -lt 32 -and $cursor -and $cursor.parent_pid -gt 0; $depth++) {
        if ([int]$cursor.parent_pid -eq [int]$Ancestor.pid) { return $true }
        $cursor = Get-ProcessIdentity ([int]$cursor.parent_pid)
    }
    return $false
}

function Get-OwnedDescendants($Record) {
    if (-not $Record.owned -or -not (Test-SameProcess $Record)) { return @() }
    $all = @([BlisterProcessSnapshot]::Read())
    $frontier = @([int]$Record.pid); $result = @(); $depth = 0
    while ($frontier.Count -gt 0 -and $depth -lt 32) {
        $next = @(); $depth++
        foreach ($item in $all) {
            if ([int]$item.ParentProcessId -notin $frontier) { continue }
            $identity = Get-ProcessIdentity ([int]$item.ProcessId)
            if ($null -eq $identity) { continue }
            if ([DateTime]::Parse($identity.start_utc).ToUniversalTime() -lt
                [DateTime]::Parse([string]$Record.start_utc).ToUniversalTime()) { continue }
            $identity['owned']=$true; $identity['ownership_basis']='VERIFIED_DESCENDANT'
            $identity['depth']=$depth; $result += [pscustomobject]$identity; $next += [int]$identity.pid
        }
        $frontier = $next
    }
    return @($result)
}

function Stop-OwnedProcess($Record, [string]$Name) {
    if ($null -eq $Record -or -not $Record.owned) { return $false }
    if (-not (Test-SameProcess $Record)) {
        Write-Host "[$Name] already stopped or exact identity changed; no process was killed."
        return $false
    }
    Write-Host "[ESCALATE] Stopping verified launcher-owned $Name PID $($Record.pid)..."
    Stop-Process -Id ([int]$Record.pid) -ErrorAction SilentlyContinue
    try { Wait-Process -Id ([int]$Record.pid) -Timeout 5 -ErrorAction SilentlyContinue } catch {}
    return $true
}

function Stop-OwnedProcessTree($Record, [string]$Name) {
    if ($null -eq $Record -or -not $Record.owned -or -not (Test-SameProcess $Record)) {
        Write-Host "[$Name] root is absent, unowned, or changed identity; no process tree was killed."
        return $false
    }
    $descendants = @(Get-OwnedDescendants $Record | Sort-Object depth -Descending)
    foreach ($child in $descendants) { [void](Stop-OwnedProcess $child "$Name descendant") }
    return Stop-OwnedProcess $Record $Name
}

function Assert-VisionPythonEnvironment($Reported, [string]$ExpectedExecutable,
                                        [string]$ActualExecutable) {
    $expected = [IO.Path]::GetFullPath($ExpectedExecutable)
    $expectedScripts = Split-Path -Parent $expected
    $expectedPrefix = [IO.Path]::GetFullPath((Split-Path -Parent $expectedScripts))
    $configPath = Join-Path $expectedPrefix 'pyvenv.cfg'
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
        throw "Approved Vision environment has no pyvenv.cfg: $configPath"
    }
    $venvHome = $null
    foreach ($line in Get-Content -LiteralPath $configPath) {
        if ($line -match '^\s*home\s*=\s*(.+?)\s*$') { $venvHome = $Matches[1]; break }
    }
    if (-not $venvHome) { throw "Approved Vision pyvenv.cfg has no home entry: $configPath" }
    $expectedBasePrefix = [IO.Path]::GetFullPath($venvHome)
    $expectedBaseExecutable = [IO.Path]::GetFullPath((Join-Path $expectedBasePrefix ([IO.Path]::GetFileName($expected))))

    foreach ($field in @('launch_executable','base_executable','prefix','base_prefix','environment_kind')) {
        if (-not $Reported.$field) { throw "Vision identity is missing $field" }
    }
    $reportedLaunch = [IO.Path]::GetFullPath([string]$Reported.launch_executable)
    $reportedBase = [IO.Path]::GetFullPath([string]$Reported.base_executable)
    $reportedPrefix = [IO.Path]::GetFullPath([string]$Reported.prefix)
    $reportedBasePrefix = [IO.Path]::GetFullPath([string]$Reported.base_prefix)
    if (-not [string]::Equals($reportedLaunch,$expected,[StringComparison]::OrdinalIgnoreCase)) {
        throw "Vision launch executable mismatch: reported=$reportedLaunch expected=$expected"
    }
    if ($Reported.python_executable -and
        -not [string]::Equals([IO.Path]::GetFullPath([string]$Reported.python_executable),$expected,
                             [StringComparison]::OrdinalIgnoreCase)) {
        throw "Vision sys.executable mismatch: reported=$($Reported.python_executable) expected=$expected"
    }
    if ($Reported.environment_kind -ne 'VENV' -or
        [string]::Equals($reportedPrefix,$reportedBasePrefix,[StringComparison]::OrdinalIgnoreCase)) {
        throw 'Vision interpreter did not report an active virtual environment.'
    }
    if (-not [string]::Equals($reportedPrefix,$expectedPrefix,[StringComparison]::OrdinalIgnoreCase)) {
        throw "Vision venv prefix mismatch: reported=$reportedPrefix expected=$expectedPrefix"
    }
    if (-not [string]::Equals($reportedBasePrefix,$expectedBasePrefix,[StringComparison]::OrdinalIgnoreCase)) {
        throw "Vision base prefix mismatch: reported=$reportedBasePrefix expected=$expectedBasePrefix"
    }
    if (-not [string]::Equals($reportedBase,$expectedBaseExecutable,[StringComparison]::OrdinalIgnoreCase)) {
        throw "Vision base executable mismatch: reported=$reportedBase expected=$expectedBaseExecutable"
    }
    $actual = [IO.Path]::GetFullPath($ActualExecutable)
    $direct = [string]::Equals($actual,$expected,[StringComparison]::OrdinalIgnoreCase)
    $redirected = [string]::Equals($actual,$expectedBaseExecutable,[StringComparison]::OrdinalIgnoreCase)
    if (-not ($direct -or $redirected)) {
        throw "Vision process image is neither approved venv redirector nor its pyvenv base: actual=$actual"
    }
    return [pscustomobject]@{
        launch_executable_path=$expected
        process_image_path=$actual
        python_prefix=$reportedPrefix
        python_base_prefix=$reportedBasePrefix
        redirector_active=$redirected
    }
}

function Test-RecordedProcessLineage($Child, $Ancestor) {
    if (-not (Test-SameProcess $Child) -or $null -eq $Ancestor) { return $false }
    if (Test-SameProcess $Ancestor) { return Test-ProcessDescendant $Child $Ancestor }
    # A Windows venv redirector may exit immediately after CreateProcess.  The
    # child's immutable parent PID and creation time still bind it to the exact
    # wrapper record captured from Start-Process; no current process is trusted
    # merely because it later reuses that PID.
    if ([int]$Child.parent_pid -ne [int]$Ancestor.pid) { return $false }
    try {
        return ([DateTime]::Parse([string]$Child.start_utc).ToUniversalTime() -ge
                [DateTime]::Parse([string]$Ancestor.start_utc).ToUniversalTime())
    } catch { return $false }
}

function Wait-VisionProcessIdentity([string]$IdentityPath, [string]$Token,
                                    [string]$ExpectedExecutable, [string]$ExpectedSessionId,
                                    $Wrapper,
                                    [int]$TimeoutSeconds=20) {
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    $wrapperExited = $false
    do {
        if (Test-Path -LiteralPath $IdentityPath -PathType Leaf) {
            try {
                $reported = Get-Content -LiteralPath $IdentityPath -Raw | ConvertFrom-Json
                if ($reported.schema_version -ne 'blister-vision-process/v2' -or $reported.token -ne $Token) {
                    throw 'Vision identity token/schema mismatch.'
                }
                if ($reported.launcher_session_id -ne $ExpectedSessionId) {
                    throw 'Vision identity launcher session mismatch.'
                }
                $actual = Get-ProcessIdentity ([int]$reported.pid)
                if ($null -eq $actual) { throw 'Vision interpreter exited before identity verification.' }
                if (-not $actual.executable_path) { throw 'Vision process image path is unavailable.' }
                $environment = Assert-VisionPythonEnvironment $reported $ExpectedExecutable $actual.executable_path
                if ([int]$actual.pid -ne [int]$Wrapper.pid -and -not (Test-RecordedProcessLineage $actual $Wrapper)) {
                    throw "Vision PID $($actual.pid) is not the recorded wrapper or its verified descendant."
                }
                $actual['owned']=$true; $actual['ownership_basis']='INTERPRETER_HANDSHAKE_AND_ANCESTRY'
                $actual['command_token']=$Token; $actual['reported_at_utc']=$reported.observed_at_utc
                $actual['launch_executable_path']=$environment.launch_executable_path
                $actual['process_image_path']=$environment.process_image_path
                $actual['python_prefix']=$environment.python_prefix
                $actual['python_base_prefix']=$environment.python_base_prefix
                $actual['redirector_active']=$environment.redirector_active
                return [pscustomobject]$actual
            } catch {
                throw "VISION_IDENTITY_REJECTED: $($_.Exception.Message)"
            }
        }
        if (-not (Test-SameProcess $Wrapper)) { $wrapperExited = $true }
        Start-Sleep -Milliseconds 100
    } while ([DateTime]::UtcNow -lt $deadline)
    if ($wrapperExited) {
        throw 'VISION_CHILD_EXITED_BEFORE_IDENTITY: wrapper exited and no valid child identity was published.'
    }
    throw 'VISION_IDENTITY_HANDSHAKE_TIMEOUT: no valid identity file was published before the deadline.'
}
