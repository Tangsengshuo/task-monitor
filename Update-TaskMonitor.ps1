[CmdletBinding()]
param(
    [switch]$Offline,
    [switch]$Check,
    [string]$DshRoot,
    [string]$Rollback
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (!$Offline -and !$Check -and !$Rollback -and (Test-Path -LiteralPath '.git')) {
    $branch = git branch --show-current
    if ($LASTEXITCODE -ne 0 -or $branch -ne 'main') { throw 'Update the main installation only.' }
    $dirty = git status --porcelain --untracked-files=no
    if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'Preserve local edits before updating Task Monitor.' }
    $origin = git remote get-url origin
    if ($LASTEXITCODE -ne 0 -or $origin -notmatch '^(https://github\.com/|git@github\.com:)Tangsengshuo/task-monitor(\.git)?/?$') { throw 'Check the Task Monitor origin.' }
    git pull --ff-only origin main
    if ($LASTEXITCODE -ne 0) { throw 'Could not fast-forward Task Monitor. No DSH changes.' }
}
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python)) {
    $python = (Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
}
$options = @()
if ($DshRoot) { $options += @('--dsh-root',$DshRoot) }
if ($Check) { $options += '--check' }
if ($Rollback) { $options += @('--rollback',$Rollback) }
& $python -B (Join-Path $PSScriptRoot 'update_dispatch.py') @options
if ($LASTEXITCODE -ne 0) { throw 'Dispatch update failed. Inspect the original message.' }
