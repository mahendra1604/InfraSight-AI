<#
  Starts the InfraSight AI reader (worker.cmd) every time you sign in to Windows, in a minimised window.
    powershell -ExecutionPolicy Bypass -File .\install-worker-startup.ps1           # add
    powershell -ExecutionPolicy Bypass -File .\install-worker-startup.ps1 -Remove   # remove
  Uses a shortcut in your own Startup folder: no administrator rights needed.
#>
param([switch]$Remove)
$startup = [Environment]::GetFolderPath('Startup')
$link = Join-Path $startup 'InfraSight AI reader.lnk'
if ($Remove) {
    if (Test-Path $link) { Remove-Item $link -Confirm:$false; Write-Host 'Removed: the AI reader no longer starts with Windows.' }
    else { Write-Host 'It was not set up to start with Windows.' }
    return
}
$target = Join-Path $PSScriptRoot 'worker.cmd'
if (-not (Test-Path $target)) { throw "worker.cmd not found next to this script" }
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = $target
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.WindowStyle = 7   # minimised
$shortcut.Description = 'InfraSight AI reader'
$shortcut.Save()
Write-Host "Added: the AI reader starts when you sign in to Windows ($link)."
