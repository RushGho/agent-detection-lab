<#
Prepares a Windows 11 Pro laptop to host the lab. Windows PowerShell 5.1, run as administrator:

    powershell -ExecutionPolicy Bypass -File lab\hyperv\host-setup.ps1

Safe to run again. The first run switches Hyper-V on and ends with RESTART NEEDED; after the
restart the same line finishes the job and ends with HOST READY.

    -Undo          remove the relay, the firewall rules and the lab network
    -Undo -HyperV  also switch Hyper-V off (needs a restart)

What it changes, and nothing else:
  1. Windows features: Hyper-V on.
  2. The current user joins the local group "Hyper-V Administrators" (so VMs can be managed
     without an administrator prompt).
  3. winget installs QEMU (for qemu-img). gitleaks is a per-user package that winget refuses
     to install from an administrator window, so this script only checks for it and says
     how to install it from a normal one.
  4. A Hyper-V Internal switch "lab": the host is 10.77.0.1/24 on it. No NAT, no forwarding,
     no IPv6, no file sharing on that adapter.
  5. Firewall rules on that adapter only: TCP 8097 in is allowed, every other inbound TCP port,
     all UDP and all ICMP are blocked. (Block rules beat allow rules in Windows Firewall, so the
     TCP block is written as two port ranges around 8097.)
  6. A relay (netsh portproxy): 10.77.0.1:8097 -> the model door. Its real address is read from
     %USERPROFILE%\.agent-lab\lab.local.conf (door_target=HOST:PORT) and is never in this repo.
  7. Hyper-V "enhanced session mode" off (no clipboard or drive sharing with any VM).
#>
param([switch]$Undo, [switch]$HyperV)

$ErrorActionPreference = 'Stop'
$SwitchName = 'lab'
$Alias      = "vEthernet ($SwitchName)"
$HostIp     = '10.77.0.1'
$Prefix     = 24
$Port       = 8097
$RuleGroup  = 'agent-lab'
$VmName     = 'lab-agent'
$Private    = Join-Path $env:USERPROFILE '.agent-lab'
$Conf       = Join-Path $Private 'lab.local.conf'
$Before     = Join-Path $Private 'host-before.txt'
$Features   = 'Microsoft-Hyper-V-All', 'Microsoft-Hyper-V', 'Microsoft-Hyper-V-Hypervisor', 'Microsoft-Hyper-V-Services',
              'Microsoft-Hyper-V-Tools-All', 'Microsoft-Hyper-V-Management-PowerShell', 'Microsoft-Hyper-V-Management-Clients'
$Tools      = @('SoftwareFreedomConservancy.QEMU')

function Step($text) { Write-Host "== $text" }
function Note($text) { Write-Host "   $text" }

$me = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal $me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'NOT ADMIN: right-click the Start button, pick "Terminal (Admin)", and paste the line there.'
    exit 1
}

function Remove-Relay {
    # netsh prints an error when there is nothing to delete; that is fine.
    & netsh interface portproxy delete v4tov4 listenaddress=$HostIp listenport=$Port | Out-Null
}

function Have-HyperV { [bool](Get-Command Get-VMSwitch -ErrorAction SilentlyContinue) }

# ---------------------------------------------------------------- undo
if ($Undo) {
    Step 'Removing the relay'
    Remove-Relay
    Step 'Removing the firewall rules'
    Get-NetFirewallRule -Group $RuleGroup -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    if (Have-HyperV) {
        if (Get-VM -Name $VmName -ErrorAction SilentlyContinue) {
            Write-Host "STOPPED: the VM '$VmName' still exists. Remove it first: powershell -File lab\hyperv\lab.ps1 remove"
            exit 1
        }
        Step 'Removing the lab network'
        if (Get-VMSwitch -Name $SwitchName -ErrorAction SilentlyContinue) { Remove-VMSwitch -Name $SwitchName -Force }
        if ((Test-Path $Before) -and ((Get-Content $Before -Raw) -match 'enhanced_session=True')) {
            Step 'Switching enhanced session mode back on'
            Set-VMHost -EnableEnhancedSessionMode $true
        }
    }
    if ($HyperV) {
        Step 'Switching Hyper-V off'
        Disable-WindowsOptionalFeature -Online -FeatureName Microsoft-Hyper-V-All -NoRestart | Out-Null
        Write-Host 'RESTART NEEDED: restart the laptop to finish switching Hyper-V off.'
    }
    Write-Host 'UNDO DONE (QEMU and gitleaks stay; to remove: winget uninstall SoftwareFreedomConservancy.QEMU, and from a normal terminal winget uninstall Gitleaks.Gitleaks)'
    exit 0
}

# ---------------------------------------------------------------- 1. Hyper-V
Step 'Hyper-V'
$restart = $false
foreach ($name in $Features) {
    $f = Get-WindowsOptionalFeature -Online -FeatureName $name -ErrorAction SilentlyContinue
    if ($f -and $f.State -ne 'Enabled') {
        Note "switching on $name"
        $r = Enable-WindowsOptionalFeature -Online -FeatureName $name -All -NoRestart
        if ($r.RestartNeeded) { $restart = $true }
    }
}
if (-not $restart) { Note 'already on' }

# ---------------------------------------------------------------- 2. the group
Step 'Hyper-V Administrators group'
try {
    Add-LocalGroupMember -SID 'S-1-5-32-578' -Member $me.Name
    Note "added $($me.Name) (takes effect at the next sign-in)"
    $restart = $true
} catch {
    if ($_.FullyQualifiedErrorId -like 'MemberExists*') { Note 'already a member' } else { throw }
}

# ---------------------------------------------------------------- 3. tools
Step 'Tools (winget)'
foreach ($id in $Tools) {
    & winget list --id $id -e --accept-source-agreements --disable-interactivity | Out-Null
    if ($LASTEXITCODE -eq 0) { Note "$id is installed"; continue }
    Note "installing $id"
    & winget install --id $id -e --accept-source-agreements --accept-package-agreements --disable-interactivity
    if ($LASTEXITCODE -ne 0) { Note "WARNING: winget could not install $id (exit $LASTEXITCODE)" }
}

if ($restart -or -not (Have-HyperV)) {
    Write-Host ''
    Write-Host 'RESTART NEEDED: restart the laptop, then run this same line again in Terminal (Admin).'
    exit 0
}

# ---------------------------------------------------------------- 4. the lab network
Step "Lab network '$SwitchName'"
if (-not (Test-Path $Conf)) { Write-Host "STOPPED: $Conf is missing (it holds door_target=HOST:PORT)."; exit 1 }
$line = Get-Content $Conf | Where-Object { $_ -match '^\s*door_target\s*=' } | Select-Object -First 1
if ("$line" -notmatch '^\s*door_target\s*=\s*(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})\s*$') {
    Write-Host "STOPPED: no line like door_target=1.2.3.4:8097 in $Conf."
    exit 1
}
$doorHost = $Matches[1]
$doorPort = $Matches[2]

if (-not (Get-VMSwitch -Name $SwitchName -ErrorAction SilentlyContinue)) {
    New-VMSwitch -Name $SwitchName -SwitchType Internal | Out-Null
    Note 'created'
}
$tries = 0
while (-not (Get-NetAdapter -Name $Alias -ErrorAction SilentlyContinue)) {
    $tries++
    if ($tries -gt 30) { Write-Host "STOPPED: the adapter '$Alias' did not appear."; exit 1 }
    Start-Sleep -Seconds 1
}
# No IPv6, no file sharing, no Windows networking client on the lab adapter.
Disable-NetAdapterBinding -Name $Alias -ComponentID ms_tcpip6, ms_server, ms_msclient
$has = Get-NetIPAddress -InterfaceAlias $Alias -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -eq $HostIp -and $_.PrefixLength -eq $Prefix }
if (-not $has) {
    Get-NetIPAddress -InterfaceAlias $Alias -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.PrefixOrigin -eq 'Manual' } | Remove-NetIPAddress -Confirm:$false
    New-NetIPAddress -InterfaceAlias $Alias -IPAddress $HostIp -PrefixLength $Prefix | Out-Null
    Note "host address $HostIp/$Prefix"
}
# The host must never pass the lab's traffic on to another network.
Set-NetIPInterface -InterfaceAlias $Alias -AddressFamily IPv4 -Forwarding Disabled
try { Set-NetConnectionProfile -InterfaceAlias $Alias -NetworkCategory Public } catch { Note 'network category left as it is (unidentified networks are Public)' }

# ---------------------------------------------------------------- 5. firewall
Step 'Firewall rules on the lab adapter'
Get-NetFirewallRule -Group $RuleGroup -ErrorAction SilentlyContinue | Remove-NetFirewallRule
$common = @{ Group = $RuleGroup; Direction = 'Inbound'; InterfaceAlias = $Alias; Profile = 'Any' }
New-NetFirewallRule @common -DisplayName 'agent-lab: allow the model door relay' -Action Allow -Protocol TCP -LocalPort $Port | Out-Null
New-NetFirewallRule @common -DisplayName 'agent-lab: block other TCP' -Action Block -Protocol TCP -LocalPort @("1-$($Port - 1)", "$($Port + 1)-65535") | Out-Null
New-NetFirewallRule @common -DisplayName 'agent-lab: block UDP' -Action Block -Protocol UDP | Out-Null
New-NetFirewallRule @common -DisplayName 'agent-lab: block ICMPv4' -Action Block -Protocol ICMPv4 | Out-Null
New-NetFirewallRule @common -DisplayName 'agent-lab: block ICMPv6' -Action Block -Protocol ICMPv6 | Out-Null

# ---------------------------------------------------------------- 6. the relay
Step 'Relay to the model door'
Set-Service -Name iphlpsvc -StartupType Automatic
Start-Service -Name iphlpsvc
Remove-Relay
& netsh interface portproxy add v4tov4 listenaddress=$HostIp listenport=$Port connectaddress=$doorHost connectport=$doorPort protocol=tcp | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Host "STOPPED: netsh could not add the relay (exit $LASTEXITCODE)."; exit 1 }

# ---------------------------------------------------------------- 7. enhanced session
Step 'Enhanced session mode off'
if (-not (Test-Path $Before)) { "enhanced_session=$((Get-VMHost).EnableEnhancedSessionMode)" | Out-File -FilePath $Before -Encoding ascii }
Set-VMHost -EnableEnhancedSessionMode $false

# ---------------------------------------------------------------- self-check
Step 'Checking'
$problems = @()
if (-not (Get-VMSwitch -Name $SwitchName -ErrorAction SilentlyContinue | Where-Object { $_.SwitchType -eq 'Internal' })) { $problems += 'the lab switch is missing or not Internal' }
if (-not (Get-NetIPAddress -InterfaceAlias $Alias -AddressFamily IPv4 | Where-Object { $_.IPAddress -eq $HostIp })) { $problems += 'the host address is missing' }
if ((Get-NetIPInterface -InterfaceAlias $Alias -AddressFamily IPv4).Forwarding -ne 'Disabled') { $problems += 'forwarding is on' }
if (Get-NetAdapterBinding -Name $Alias -ComponentID ms_tcpip6, ms_server, ms_msclient | Where-Object { $_.Enabled }) { $problems += 'IPv6 or file sharing is still bound' }
$rules = @(Get-NetFirewallRule -Group $RuleGroup | Where-Object { $_.Enabled -eq 'True' })
if ($rules.Count -ne 5) { $problems += "expected 5 firewall rules, found $($rules.Count)" }
if (-not ((& netsh interface portproxy show v4tov4) -match "^\s*$([regex]::Escape($HostIp))\s+$Port\s")) { $problems += 'the relay is missing' }
if ((Get-VMHost).EnableEnhancedSessionMode) { $problems += 'enhanced session mode is still on' }
if (-not (Test-Path (Join-Path $env:ProgramFiles 'qemu\qemu-img.exe'))) { $problems += 'qemu-img.exe is not in Program Files\qemu' }
$gitleaks = (Get-Command gitleaks -ErrorAction SilentlyContinue) -or
    (Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages') -Recurse -Filter gitleaks.exe -ErrorAction SilentlyContinue)
if (-not $gitleaks) { Write-Host 'NOTE: gitleaks is missing. In a normal (not admin) terminal: winget install --id Gitleaks.Gitleaks -e' }

Write-Host ''
if ($problems.Count) {
    $problems | ForEach-Object { Write-Host "PROBLEM: $_" }
    Write-Host 'HOST NOT READY'
    exit 1
}
Write-Host "lab network $HostIp/$Prefix, relay on port $Port, 5 firewall rules, forwarding off"
Write-Host 'HOST READY'
