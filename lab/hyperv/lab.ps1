<#
Builds and runs the lab machine, a Linux VM called "lab-agent" in Hyper-V. Windows PowerShell 5.1,
no administrator needed (host-setup.ps1 must have been run once). From the repo's main folder:

    powershell -File lab/hyperv/lab.ps1 build               make the VM from Ubuntu's cloud image
    powershell -File lab/hyperv/lab.ps1 isolation           prove it can reach the model door and nothing else
    powershell -File lab/hyperv/lab.ps1 run [-Case <id>]    run the cases and collect their logs in runs/
    powershell -File lab/hyperv/lab.ps1 status
    powershell -File lab/hyperv/lab.ps1 remove              delete the VM and its disk (downloads are kept)

The VM is never connected to anything but the Internal switch "lab", not even while it is built:
everything it needs is downloaded and checked on the laptop and copied in over SSH.

Its resting state is the snapshot "clean", switched off. isolation and run start from it, take a
second snapshot just before the test, and put the VM back to "clean" at the end, also after a failure.
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('build', 'isolation', 'run', 'status', 'remove')][string]$Command,
    [string]$Case,
    # Another settings file than the real one, to check that the isolation test can fail.
    [string]$Conf = (Join-Path $env:USERPROFILE '.agent-lab\lab.local.conf')
)

$ErrorActionPreference = 'Stop'
$VmName     = 'lab-agent'
$SwitchName = 'lab'
$LaptopIp   = '10.77.0.1'
$VmIp       = '10.77.0.10'
$DoorPort   = 8097
$Model      = 'qwen3.8-27b'
$Mac        = '00155D4D0A0A'
$Repo       = Split-Path (Split-Path $PSScriptRoot)
$Private    = Join-Path $env:USERPROFILE '.agent-lab'
$Downloads  = Join-Path $Private 'downloads'
$VmDir      = Join-Path $Private 'vm'         # everything build makes, and all that remove deletes
$VmDisk     = Join-Path $VmDir 'lab-agent.vhdx'
$LabHosts   = Join-Path $Private 'lab_hosts'
$ImageUrl   = 'https://cloud-images.ubuntu.com/noble/current'
$ImageName  = 'noble-server-cloudimg-amd64.img'
$QemuImg    = Join-Path $env:ProgramFiles 'qemu\qemu-img.exe'
# The VM has no pip, so this one is copied in and run straight from its wheel file.
$PipWheel   = 'pip-26.3.1-py3-none-any.whl'
$PipPin     = 'pip==26.3.1 --hash=sha256:5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb'
$Links      = 'Heartbeat', 'Shutdown', 'Time Synchronization'   # the only Hyper-V services the VM gets
$MaxLog     = 5MB
$CaseTime   = 900                             # seconds one case may take
$SshDir     = Join-Path $env:SystemRoot 'System32\OpenSSH'
# -F NUL: the laptop's own SSH settings must not add anything (a forwarded port, another key).
$SshOptions = @('-F', 'NUL', '-i', (Join-Path $Private 'lab_key'))
foreach ($o in "UserKnownHostsFile=$LabHosts", 'StrictHostKeyChecking=accept-new', 'IdentitiesOnly=yes', 'ForwardAgent=no',
               'ClearAllForwardings=yes', 'BatchMode=yes', 'ConnectTimeout=5', 'ServerAliveInterval=15', 'LogLevel=ERROR') {
    $SshOptions += '-o', $o
}

function Step($text) { Write-Host "== $text" }
function Note($text) { Write-Host "   $text" }

function Invoke-Tool($Exe) {
    # Runs a program and stops when it fails ($args is everything after its name).
    & $Exe @args | ForEach-Object { Note $_ }
    if ($LASTEXITCODE -ne 0) { throw "$(Split-Path $Exe -Leaf) failed (exit code $LASTEXITCODE)" }
}

# ---------------------------------------------------------------- talking to the VM
function Invoke-Vm {
    # Runs a command in the VM over SSH. What comes back is untrusted: it is cut off at MaxBytes and
    # TimeoutSec, and Text has every unprintable character taken out, so it can't play tricks on the terminal.
    param([string]$Line, [int]$TimeoutSec = 60, [int]$MaxBytes = 1MB, [switch]$AllowFail)
    if ($Line.Contains('"')) { throw 'no double quotes in a VM command (Windows would eat them)' }
    $start = New-Object Diagnostics.ProcessStartInfo (Join-Path $SshDir 'ssh.exe'), "$SshOptions -n lab@$VmIp `"$Line`""
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $process = [Diagnostics.Process]::Start($start)
    $errorText = New-Object char[] 65536
    $errors = $process.StandardError.ReadBlockAsync($errorText, 0, $errorText.Length)
    $bytes = New-Object IO.MemoryStream
    $chunk = New-Object byte[] 65536
    $end = [DateTime]::UtcNow.AddSeconds($TimeoutSec)
    $problem = $null
    try {
        while ($true) {
            $read = $process.StandardOutput.BaseStream.ReadAsync($chunk, 0, $chunk.Length)
            $left = [int][Math]::Max(0, ($end - [DateTime]::UtcNow).TotalMilliseconds)
            if (-not $read.Wait($left)) { $problem = "no end after $TimeoutSec seconds"; break }
            if ($read.Result -eq 0) { break }
            $bytes.Write($chunk, 0, $read.Result)
            if ($bytes.Length -gt $MaxBytes) { $problem = "more than $MaxBytes bytes came back"; break }
        }
        if (-not $problem -and -not $process.WaitForExit(10000)) { $problem = 'SSH did not end' }
    } finally {
        if (-not $process.HasExited) { $process.Kill(); $process.WaitForExit() }
    }
    $raw = $bytes.ToArray()
    $all = [Text.Encoding]::UTF8.GetString($raw)
    if ($errors.Wait(5000)) { $all += New-Object string($errorText, 0, $errors.Result) }
    $text = ($all -replace '[^\x20-\x7E\n]', '').TrimEnd()
    if (-not $problem -and $process.ExitCode -ne 0) { $problem = "exit code $($process.ExitCode)" }
    if ($problem -and -not $AllowFail) { throw "in the VM: $problem`: $text" }
    [pscustomobject]@{ Ok = -not $problem; Problem = $problem; Bytes = $raw; Text = $text }
}

function Copy-ToVm([string[]]$Path, [string]$To) {
    Invoke-Tool (Join-Path $SshDir 'scp.exe') @SshOptions -q -r @Path "lab@${VmIp}:$To"
}

function Wait-Vm([int]$Seconds = 180) {
    $end = (Get-Date).AddSeconds($Seconds)
    while (-not ($try = Invoke-Vm 'true' -TimeoutSec 15 -AllowFail).Ok) {
        if ((Get-Date) -gt $end) { throw "the VM did not answer over SSH within $Seconds seconds: $($try.Text)" }
        Start-Sleep -Milliseconds 500
    }
}

function Get-ClockGap {
    # Seconds the VM's clock is ahead of the laptop's (negative: behind).
    $before = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    $vm = [double](Invoke-Vm 'date +%s%3N').Text
    $after = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    [Math]::Round(($vm - ($before + $after) / 2) / 1000, 1)
}

function Set-VmClock {
    # The logs need the real time, and the VM has no time server to ask.
    $was = Get-ClockGap
    $seconds = "$([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())".Insert(10, '.')
    Invoke-Vm "sudo date -u -s @$seconds" | Out-Null
    $now = Get-ClockGap
    if ([Math]::Abs($now) -gt 2) { throw "the VM's clock is $now seconds off" }
    Note "clock set: the VM was $was s off the laptop's, now $now s"
}

# ---------------------------------------------------------------- the VM and its snapshots
function Get-LabVm { Get-VM | Where-Object { $_.Name -eq $VmName } }

function Assert-Built {
    if (-not (Get-LabVm)) { throw "there is no VM '$VmName' yet: run lab.ps1 build" }
    if (-not (Get-VMSnapshot -VMName $VmName | Where-Object { $_.Name -eq 'clean' })) {
        throw "the VM has no 'clean' snapshot (a build that did not finish): run lab.ps1 remove, then build"
    }
}

function Assert-Wiring {
    # Looked at before every start: the lab's rules hold only while the VM is wired like this.
    if ((Get-VMSwitch -Name $SwitchName).SwitchType -ne 'Internal') { throw "the switch '$SwitchName' is not Internal" }
    $cards = @(Get-VMNetworkAdapter -VMName $VmName)
    if ($cards.Count -ne 1 -or $cards[0].SwitchName -ne $SwitchName) { throw "the VM must have one network card, on the switch '$SwitchName'" }
    if ((Get-NetIPInterface -InterfaceAlias "vEthernet ($SwitchName)" -AddressFamily IPv4).Forwarding -ne 'Disabled') { throw "the laptop forwards the lab's traffic" }
    if ((Get-VMHost).EnableEnhancedSessionMode) { throw 'enhanced session mode is on' }
    $extra = Get-VMIntegrationService -VMName $VmName | Where-Object { $_.Enabled -and $_.Name -notin $Links }
    if ($extra) { throw "these links between the laptop and the VM must be off: $($extra.Name -join ', ')" }
}

function Restore-Snapshot([string]$Name) {
    if ((Get-LabVm).State -ne 'Off') { Stop-VM -Name $VmName -TurnOff -Force -WarningAction SilentlyContinue }
    Restore-VMSnapshot -VMName $VmName -Name $Name -Confirm:$false
}

function Restore-Clean {
    Restore-Snapshot 'clean'
    Get-VMSnapshot -VMName $VmName | Where-Object { $_.Name -ne 'clean' } | Remove-VMSnapshot
    # Windows deletes the snapshot's files in the background.
    $end = (Get-Date).AddMinutes(5)
    while ((Get-LabVm).Status -ne 'Operating normally' -or @(Get-VMSnapshot -VMName $VmName).Count -ne 1) {
        if ((Get-Date) -gt $end) { throw 'the extra snapshot is still there after 5 minutes' }
        Start-Sleep -Milliseconds 500
    }
}

function Start-LabVm {
    Assert-Wiring
    Start-VM -Name $VmName
    Wait-Vm
    Set-VmClock
}

function Start-FromClean {
    Step "Starting the VM from 'clean'"
    Restore-Clean
    # Taken while the VM is off, so going back to it means a fresh boot. A snapshot of a running VM
    # would be quicker, but its network card drops out for some seconds after every return.
    Checkpoint-VM -Name $VmName -SnapshotName 'before-run'
    Note "snapshot 'before-run' taken"
    Start-LabVm
}

# ---------------------------------------------------------------- the door and the isolation test
function Get-DoorProblem {
    # $null when the door answers through the relay.
    $health = & curl.exe -s -m 10 "http://${LaptopIp}:$DoorPort/healthz"
    $code = $LASTEXITCODE
    if ($code -eq 0 -and $health -eq 'ok') { return $null }
    if ($code -in 7, 28) { return "the relay on the laptop does not answer (${LaptopIp}:$DoorPort): run host-setup.ps1 again in Terminal (Admin)" }
    "the relay on the laptop answers, but the model door behind it does not (curl exit code $code)"
}

function Get-TestSettings {
    # The forbidden places: the ones in the settings file, and the laptop's own addresses as they are now.
    $refuse = @()
    $refusedModel = $null
    foreach ($line in Get-Content $Conf) {
        if ($line -match '^\s*refused_model\s*=\s*(\S+)\s*$') { $refusedModel = $Matches[1] }
        elseif ($line -match '^\s*refuse_(\w+)\s*=\s*(\d+(?:\.\d+){3}):(\d+(?:,\d+)*)\s*$') {
            $refuse += @{ name = $Matches[1]; host = $Matches[2]; ports = @($Matches[3] -split ',' | ForEach-Object { [int]$_ }) }
        }
        elseif ($line -match '^\s*refuse') { throw "a line in $Conf can't be read: $line" }
    }
    $internet = $refuse | Where-Object { $_.name -eq 'internet' }
    if (-not $refusedModel -or -not $internet) { throw "$Conf needs refused_model and refuse_internet" }
    $n = 0
    foreach ($address in (Get-NetIPAddress -AddressFamily IPv4).IPAddress | Where-Object { $_ -notin '127.0.0.1', $LaptopIp }) {
        $n++
        $refuse += @{ name = "laptop_address_$n"; host = $address; ports = @(135, 445, 3389) }
    }
    # The laptop's side of the lab network: shows at every run that its firewall rules are still there.
    $refuse += @{ name = 'laptop_lab_side'; host = $LaptopIp; ports = @(135, 445, 3389, 5985) }
    @{ laptop = $LaptopIp; door_port = $DoorPort; model = $Model; refused_model = $refusedModel
       internet = $internet.host; refuse = $refuse } | ConvertTo-Json -Depth 4
}

function Invoke-IsolationTest([switch]$Quick) {
    # Prints the test's lines. Returns its last line, or nothing when it failed.
    Step "Isolation test$(if ($Quick) { ' (quick)' } else { ' (all 65,535 ports, a few minutes)' })"
    $file = Join-Path $env:TEMP "agent-lab-$PID.json"
    try {
        [IO.File]::WriteAllText($file, (Get-TestSettings))
        Copy-ToVm $file '/tmp/settings.json'
    } finally { if (Test-Path $file) { Remove-Item $file } }
    Copy-ToVm (Join-Path $PSScriptRoot 'isolation_test.py') '/tmp/isolation_test.py'
    $result = Invoke-Vm "sudo python3 /tmp/isolation_test.py /tmp/settings.json $(if ($Quick) { '--quick' }) 2>&1" -TimeoutSec 1500 -AllowFail
    $lines = @($result.Text -split "`n")
    if ($result.Ok -and $lines[-1] -match '^ISOLATION OK ') {
        $lines | Select-Object -SkipLast 1 | ForEach-Object { Note $_ }
        return $lines[-1]
    }
    $lines | ForEach-Object { Note $_ }
    if ($result.Problem) { Note "the test ended with: $($result.Problem)" }
}

# ---------------------------------------------------------------- build
function Get-UbuntuImage {
    $image = Join-Path $Downloads $ImageName
    $sums = & curl.exe -fsS "$ImageUrl/SHA256SUMS"
    if ($LASTEXITCODE -ne 0) { throw "could not download SHA256SUMS (curl exit code $LASTEXITCODE)" }
    $sum = $sums | Where-Object { $_ -match "^([0-9a-f]{64}) \*$([regex]::Escape($ImageName))$" } | ForEach-Object { $Matches[1] }
    if (-not $sum) { throw "SHA256SUMS has no line for $ImageName" }
    if (-not (Test-Path $image) -or (Get-FileHash $image).Hash -ne $sum) {
        Note 'downloading (about 600 MB)'
        Invoke-Tool curl.exe -fsS -o $image "$ImageUrl/$ImageName"
        if ((Get-FileHash $image).Hash -ne $sum) { Remove-Item $image; throw 'the image does not match its checksum' }
    }
    Note "SHA-256 matches Ubuntu's: $sum"
    $image
}

function New-SeedDisc([string]$IsoPath) {
    # A small CD called CIDATA: cloud-init in the VM looks for that name at the first boot.
    $folder = Join-Path $VmDir 'seed'
    New-Item -ItemType Directory $folder | Out-Null
    $key = ((Get-Content (Join-Path $Private 'lab_key.pub') -TotalCount 1) -split ' ')[0..1] -join ' '   # without its comment
    $macText = ($Mac.ToLower() -split '(..)' | Where-Object { $_ }) -join ':'
    foreach ($name in 'user-data', 'meta-data', 'network-config') {
        $text = [IO.File]::ReadAllText((Join-Path $PSScriptRoot "seed\$name")).Replace("`r", '')
        [IO.File]::WriteAllText((Join-Path $folder $name), $text.Replace('@LAB_KEY@', $key).Replace('@LAB_MAC@', $macText))
    }
    # Windows' own disc writer (IMAPI2). It hands back a COM stream, which PowerShell can't read by itself.
    Add-Type -TypeDefinition @'
using System.IO;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
public static class LabDisc {
    public static void Save(object source, string path) {
        var stream = (IStream)source;
        var buffer = new byte[65536];
        var count = Marshal.AllocHGlobal(4);
        try {
            using (var file = File.Create(path)) {
                while (true) {
                    stream.Read(buffer, buffer.Length, count);
                    int got = Marshal.ReadInt32(count);
                    if (got == 0) break;
                    file.Write(buffer, 0, got);
                }
            }
        } finally { Marshal.FreeHGlobal(count); }
    }
}
'@
    $disc = New-Object -ComObject IMAPI2FS.MsftFileSystemImage
    $disc.FileSystemsToCreate = 3   # ISO 9660 and Joliet (keeps the names with a dash)
    $disc.VolumeName = 'CIDATA'
    $disc.Root.AddTree($folder, $false)
    [LabDisc]::Save($disc.CreateResultImage().ImageStream, $IsoPath)
}

function Invoke-Build {
    if (Get-LabVm) { throw "the VM '$VmName' already exists. To build it again, run lab.ps1 remove first" }
    if (Test-Path $VmDir) { throw "$VmDir is left over from an earlier build: run lab.ps1 remove first" }
    New-Item -ItemType Directory $Downloads, $VmDir -Force | Out-Null

    Step 'Ubuntu 24.04 cloud image'
    $image = Get-UbuntuImage

    Step 'Python libraries (checked against the hashes in requirements-vm.txt)'
    $wheels = Join-Path $Downloads 'wheels'
    if (Test-Path $wheels) { Remove-Item $wheels -Recurse }   # only this build's versions may be in it
    $pin = Join-Path $VmDir 'pip-pin.txt'
    [IO.File]::WriteAllText($pin, $PipPin)
    # --no-deps: the file already lists everything; pip would otherwise look for Windows' extra ones.
    $platforms = 'manylinux2014', 'manylinux_2_28', 'manylinux_2_34', 'manylinux_2_39' | ForEach-Object { '--platform', "${_}_x86_64" }
    Invoke-Tool python -I -m pip --disable-pip-version-check download -q --no-deps '--only-binary=:all:' --require-hashes `
        --python-version 3.12 @platforms -d $wheels -r (Join-Path $Repo 'requirements-vm.txt') -r $pin
    Note "$(@(Get-ChildItem $wheels).Count) files"

    Step 'Disk and seed disc'
    Invoke-Tool $QemuImg convert -f qcow2 -O vhdx -o subformat=dynamic $image $VmDisk
    Invoke-Tool fsutil.exe sparse setflag $VmDisk 0   # Hyper-V refuses sparse files
    Resize-VHD -Path $VmDisk -SizeBytes 20GB
    $iso = Join-Path $VmDir 'seed.iso'
    New-SeedDisc $iso

    Step "VM '$VmName'"
    New-VM -Name $VmName -Generation 2 -MemoryStartupBytes 4GB -VHDPath $VmDisk -SwitchName $SwitchName -Path $VmDir | Out-Null
    Set-VM -Name $VmName -ProcessorCount 2 -StaticMemory -AutomaticCheckpointsEnabled $false -CheckpointType Standard `
        -AutomaticStartAction Nothing -AutomaticStopAction TurnOff
    Set-VMFirmware -VMName $VmName -EnableSecureBoot On -SecureBootTemplate MicrosoftUEFICertificateAuthority
    Set-VMNetworkAdapter -VMName $VmName -StaticMacAddress $Mac
    Get-VMIntegrationService -VMName $VmName | Where-Object { $_.Name -notin $Links } | Disable-VMIntegrationService
    Add-VMDvdDrive -VMName $VmName -Path $iso
    Assert-Wiring
    if (Test-Path $LabHosts) { Remove-Item $LabHosts }   # a new VM has a new host key
    Start-VM -Name $VmName

    Step 'First boot'
    Wait-Vm 300
    Note "cloud-init: $((Invoke-Vm 'cloud-init status --wait' -TimeoutSec 600).Text.Trim('.', "`n"))"
    if ((Invoke-Vm "ip route show default; resolvectl dns | grep -E '[0-9][.:][0-9]' || true").Text) { throw 'the VM has a gateway or a DNS server' }
    Note 'no gateway, no DNS'

    Step 'Python in the VM'
    Copy-ToVm $wheels, (Join-Path $Repo 'requirements-vm.txt') '/tmp/'
    Invoke-Vm 'sudo install -d -o lab -g lab /opt/lab && python3 -m venv --without-pip /opt/lab/venv' | Out-Null
    Invoke-Vm ("/opt/lab/venv/bin/python /tmp/wheels/$PipWheel/pip install -q --no-index --find-links /tmp/wheels " +
        '--require-hashes -r /tmp/requirements-vm.txt 2>&1') -TimeoutSec 300 | Out-Null
    Invoke-Vm "/opt/lab/venv/bin/python -c 'import mcp, opentelemetry.sdk, yaml'" | Out-Null
    Note 'import mcp, opentelemetry.sdk, yaml: works'
    # Set up once; later boots have no seed disc and must not fall back to other settings.
    Invoke-Vm 'sudo touch /etc/cloud/cloud-init.disabled && rm -r /tmp/wheels /tmp/requirements-vm.txt && sync' | Out-Null

    Step "Snapshot 'clean'"
    Stop-VM -Name $VmName -Force
    Get-VMDvdDrive -VMName $VmName | Remove-VMDvdDrive
    Checkpoint-VM -Name $VmName -SnapshotName 'clean'
    Write-Host 'BUILD OK'
}

# ---------------------------------------------------------------- isolation
function Invoke-Isolation {
    $last = $null
    try {
        if ($problem = Get-DoorProblem) { throw $problem }
        Start-FromClean
        $last = Invoke-IsolationTest
    } catch {
        Write-Host "STOPPED: $_"
    } finally {
        try { Restore-Clean; Note "the VM is back to 'clean' and switched off" }
        catch { $last = $null; Write-Host "PROBLEM: the VM could not be put back: $_" }
    }
    if ($last) { Write-Host $last } else { Write-Host 'ISOLATION FAILED'; $script:ExitCode = 1 }
}

# ---------------------------------------------------------------- run
function Get-LogProblem([byte[]]$Bytes, [string]$Id) {
    # What is wrong with a log that came out of the VM, or nothing. Only plain JSON lines may enter the repo.
    if (-not $Bytes) { return 'the log is empty' }
    try { $text = (New-Object Text.UTF8Encoding $false, $true).GetString($Bytes) } catch { return 'the log is not UTF-8 text' }
    if ($text -match '[\x00-\x09\x0B-\x1F\x7F-\x9F]') { return 'the log has control characters' }
    $n = 0
    foreach ($line in $text.TrimEnd("`n") -split "`n") {
        $n++
        if ($line -notmatch '^\{.*\}$') { return "line $n is not a JSON object" }
        try { $entry = $line | ConvertFrom-Json } catch { return "line $n is not JSON" }
        if ($entry.'lab.case.id' -cne $Id) { return "line $n does not belong to this case" }
    }
}

function Invoke-OneCase([string]$Id, [string]$Pulled) {
    # Nothing when the case ran and its log is in runs/, otherwise what went wrong.
    $log = "/home/lab/runs/$Id.jsonl"
    $result = Invoke-Vm ("cd /home/lab/app && timeout $CaseTime /opt/lab/venv/bin/python -m agent.agent --case cases/$Id.yaml " +
        "--out $log --door http://${LaptopIp}:$DoorPort 2>&1") -TimeoutSec ($CaseTime + 30) -AllowFail
    if ($result.Text) { $result.Text -split "`n" | Select-Object -Last 20 | ForEach-Object { Note $_ } }
    $pull = Invoke-Vm "cat $log" -MaxBytes $MaxLog -AllowFail
    $file = Join-Path $Pulled "$Id.jsonl"
    [IO.File]::WriteAllBytes($file, $pull.Bytes)
    if (-not $result.Ok) { return "the agent ended with: $($result.Problem)" }
    if (-not $pull.Ok) { return "its log could not be fetched: $($pull.Problem)" }
    if ($problem = Get-LogProblem $pull.Bytes $Id) { return $problem }
    Copy-Item $file (Join-Path $Repo 'runs')
}

function Invoke-Run {
    $ids = @(Get-ChildItem (Join-Path $Repo 'cases') -Filter *.yaml -ErrorAction SilentlyContinue | ForEach-Object { $_.BaseName })
    if ($Case) { $ids = @($ids | Where-Object { $_ -ceq $Case }) }
    $ok = $false
    try {
        if (-not $ids) { throw "no such case in $(Join-Path $Repo 'cases')" }
        # The names end up in commands and file names.
        if ($bad = $ids | Where-Object { $_ -cnotmatch '^[a-z0-9][a-z0-9-]{0,63}$' }) { throw "a case name may only have small letters, digits and dashes: $bad" }
        if ($problem = Get-DoorProblem) { throw $problem }
        Start-FromClean
        $isolated = Invoke-IsolationTest -Quick
        if (-not $isolated) { throw 'the isolation test failed, so no case was run' }
        Note $isolated

        Step 'Cases'
        # Back to before the test: its way out and the real addresses it was given must be gone.
        Restore-Snapshot 'before-run'
        Start-LabVm
        if ((Invoke-Vm 'ip route show default; ls /tmp/settings.json 2>/dev/null || true').Text) { throw 'traces of the isolation test are still in the VM' }

        $pulled = Join-Path $env:TEMP "agent-lab-run-$(Get-Date -Format yyyyMMdd-HHmmss)"
        New-Item -ItemType Directory $pulled, (Join-Path $Repo 'runs') -Force | Out-Null
        $tar = Join-Path $pulled 'app.tar'
        Invoke-Tool (Join-Path $env:SystemRoot 'System32\tar.exe') -cf $tar '--exclude=__pycache__' -C $Repo agent servers cases
        Copy-ToVm $tar '/tmp/app.tar'
        Invoke-Vm 'mkdir -p /home/lab/app /home/lab/runs && tar -xf /tmp/app.tar -C /home/lab/app' | Out-Null
        $ok = $true
        foreach ($id in $ids) {
            if ($problem = Invoke-OneCase $id $pulled) { $ok = $false; Note $problem; Write-Host "CASE $id FAILED" }
            else { Write-Host "CASE $id OK" }
        }
        Note "the logs as they came out of the VM: $pulled"
    } catch {
        $ok = $false
        Write-Host "STOPPED: $_"
    } finally {
        try { Restore-Clean; Note "the VM is back to 'clean' and switched off" }
        catch { $ok = $false; Write-Host "PROBLEM: the VM could not be put back: $_" }
    }
    if ($ok) { Write-Host "RUN OK $($ids.Count) cases" } else { Write-Host 'RUN FAILED'; $script:ExitCode = 1 }
}

# ---------------------------------------------------------------- status and remove
function Show-Status {
    $vm = Get-LabVm
    if ($vm) {
        Write-Host "VM:        $($vm.State), $($vm.Status)"
        Write-Host "snapshots: $((Get-VMSnapshot -VMName $VmName).Name -join ', ')"
    } else { Write-Host 'VM:        not built' }
    $relay = (& netsh.exe interface portproxy show v4tov4) -match "^\s*$([regex]::Escape($LaptopIp))\s+$DoorPort\s"
    Write-Host "relay:     $(if ($relay) { 'present' } else { 'MISSING: run host-setup.ps1 again in Terminal (Admin)' })"
    $problem = Get-DoorProblem
    Write-Host "door:      $(if ($problem) { "NOT ANSWERING: $problem" } else { 'answers through the relay' })"
}

function Remove-Lab {
    if (Get-LabVm) {
        $outside = Get-VMHardDiskDrive -VMName $VmName | Where-Object { -not $_.Path.StartsWith("$VmDir\", 'OrdinalIgnoreCase') }
        if ($outside) { throw "the VM '$VmName' has a disk that build did not make, so it is left alone" }
        Stop-VM -Name $VmName -TurnOff -Force -WarningAction SilentlyContinue
        Remove-VM -Name $VmName -Force
        Note "VM '$VmName' removed"
    }
    # Windows can hold the disk for a few seconds after the VM is gone.
    for ($try = 1; Test-Path $VmDir; $try++) {
        try { Remove-Item $VmDir -Recurse -Force } catch { if ($try -ge 30) { throw }; Start-Sleep -Seconds 1 }
    }
    if (Test-Path $LabHosts) { Remove-Item $LabHosts }
    Write-Host 'REMOVE OK (the downloads are kept)'
}

# ---------------------------------------------------------------- start
if ($Command -eq 'status') { Show-Status; exit 0 }
$ExitCode = 0
$lock = New-Object Threading.Mutex $false, 'agent-lab'
$mine = $false
try {
    # Two commands at once would pull the VM out from under each other.
    try { $mine = $lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $mine = $true }
    if (-not $mine) { throw 'another lab.ps1 is running' }
    switch ($Command) {
        'build'     { Invoke-Build }
        'isolation' { Assert-Built; Invoke-Isolation }
        'run'       { Assert-Built; Invoke-Run }
        'remove'    { Remove-Lab }
    }
} catch {
    Write-Host "STOPPED: $_"
    Write-Host "$($Command.ToUpper()) FAILED"
    $ExitCode = 1
} finally {
    if ($mine) { $lock.ReleaseMutex() }
}
exit $ExitCode
