# Create or remove the Tollgate auto-start shortcut.
# Run from a normal PowerShell window (a trusted shell), e.g.:
#   powershell -ExecutionPolicy Bypass -File install_startup.ps1
#   powershell -ExecutionPolicy Bypass -File install_startup.ps1 -Mode claude
#   powershell -ExecutionPolicy Bypass -File install_startup.ps1 -Remove
#
# Prefers the built exe (dist\Tollgate\Tollgate.exe); falls back
# to pythonw + ai_usage_widget.pyw if the exe is not present.
#
# The shortcut is created by this shell, NOT by the widget process. A
# credential-reading, network-using process that also writes an autostart
# entry is the pattern antivirus engines quarantine, so persistence is kept
# out of the widget entirely.

param(
    [ValidateSet("both", "claude", "codex")]
    [string]$Mode = "both",
    [switch]$Remove
)

$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$suffix = if ($Mode -eq "both") { "" } else { "-$Mode" }
$flag   = if ($Mode -eq "both") { "" } else { " --$Mode" }
$link   = Join-Path ([Environment]::GetFolderPath('Startup')) "Tollgate$suffix.lnk"
$legacyLink = Join-Path ([Environment]::GetFolderPath('Startup')) "AI Usage Widget$suffix.lnk"

if ($Remove) {
    if (Test-Path $link) { Remove-Item $link -Force; "removed $link" } elseif (-not (Test-Path $legacyLink)) { "no shortcut to remove" }
    if (Test-Path $legacyLink) { Remove-Item $legacyLink -Force; "removed $legacyLink" }
    return
}

$exe = Join-Path $dir "dist\Tollgate\Tollgate.exe"
if (Test-Path $exe) {
    $target  = $exe
    $args    = $flag.Trim()
    $workdir = Split-Path -Parent $exe
} else {
    $pythonw = Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\pythonw.exe"
    if (-not (Test-Path $pythonw)) { $pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source }
    if (-not $pythonw) { throw "neither exe nor pythonw.exe found" }
    $target  = $pythonw
    $args    = "`"$(Join-Path $dir 'ai_usage_widget.pyw')`"$flag"
    $workdir = $dir
}

$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($link)
$sc.TargetPath = $target
$sc.Arguments = $args
$sc.WorkingDirectory = $workdir
$sc.WindowStyle = 7
$sc.Description = "AI usage tracker (Claude + Codex)"
$sc.Save()
if (Test-Path $legacyLink) { Remove-Item $legacyLink -Force; "removed $legacyLink" }
"created $link -> $target $args"
