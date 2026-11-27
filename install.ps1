[CmdletBinding()]
param(
    [switch]$MonitorOnly,
    [switch]$WithMeow,
    [string]$CodexConfig,
    [string]$AgyConfig,
    [string]$CodexBin,
    [string]$AgyBin,
    [string]$ClaudeBin,
    [ValidateSet('api','configured')][string]$AgyProvider,
    [ValidateSet('0','1')][string]$DesktopDelivery,
    [ValidateSet('0','1')][string]$SubscriptionQuota,
    [string]$DshRoot,
    [switch]$ReplaceExisting,
    [switch]$CreateShortcut,
    [switch]$InstallCodexCli,
    [string]$DshManifest
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) { & py.exe -3 -m venv .venv }
    else { & python.exe -m venv .venv }
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
& $python -m pip --disable-pip-version-check install --only-binary=:all: -r requirements.txt
if ($LASTEXITCODE) { exit $LASTEXITCODE }
if (!$MonitorOnly) {
    $codexOnPath = Get-Command codex.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    # The packaged desktop executable can answer a prompt but fail to launch
    # the Windows sandbox helper from a standalone MCP process.
    $desktopExe = $codexOnPath -and $codexOnPath.Source -match '[\\/]WindowsApps[\\/]OpenAI\.Codex_'
    if (!$CodexBin -and ($InstallCodexCli -or !$codexOnPath -or $desktopExe)) {
        if ($env:PROCESSOR_ARCHITECTURE -ne 'AMD64') { throw 'Pass -CodexBin for this Windows architecture.' }
        $installOutput = @(& $python install_codex_cli.py)
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
        $CodexBin = $installOutput[-1]
    }
    $options = @()
    foreach ($pair in @(@('--codex-config',$CodexConfig),@('--agy-config',$AgyConfig),
                        @('--codex-bin',$CodexBin),@('--agy-bin',$AgyBin),@('--claude-bin',$ClaudeBin),@('--dsh-manifest',$DshManifest),
                        @('--dsh-root',$DshRoot),@('--agy-provider',$AgyProvider),
                        @('--desktop-delivery',$DesktopDelivery),@('--subscription-quota',$SubscriptionQuota))) {
        if ($pair[1]) { $options += $pair }
    }
    if ($ReplaceExisting) { $options += '--replace-existing' }
    & $python configure_bridge.py @options
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    # The Windows task runs in the signed-in user's default profile.
    if (!$CodexConfig -and !$AgyConfig -and (!$env:CODEX_HOME -or
        [IO.Path]::GetFullPath($env:CODEX_HOME) -eq (Join-Path $env:USERPROFILE '.codex'))) {
        $scheduleEnabled = & $python agy_quota_trigger.py schedule-enabled
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
        if ($scheduleEnabled -eq '1') {
            $previous = Get-ScheduledTask -TaskName 'Antigravity-Gemini-5h-Trigger' -ErrorAction SilentlyContinue
            if ($previous -and $previous.State -ne 'Disabled') {
                Write-Output 'The existing Gemini quota task is active. It still owns the schedule.'
            } else {
                & (Join-Path $PSScriptRoot 'install_agy_quota_task.ps1')
            }
        }
    }
}
if ($WithMeow) {
    & $python (Join-Path $PSScriptRoot 'install_meow.py')
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
if ($CreateShortcut) {
    $desktop = [Environment]::GetFolderPath('DesktopDirectory')
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $desktop 'Task Monitor.lnk'))
    $link.TargetPath = Join-Path $PSScriptRoot '.venv/Scripts/pythonw.exe'
    $link.Arguments = '"' + (Join-Path $PSScriptRoot 'monitor_window.pyw') + '"'
    $link.WorkingDirectory = $PSScriptRoot
    $link.IconLocation = (Join-Path $PSScriptRoot 'monitor.ico') + ',0'
    $link.Save()
}
Write-Output 'Start the monitor with .\.venv\Scripts\pythonw.exe .\monitor_window.pyw'
