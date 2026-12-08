# Installs the qwen-subagent skill and helper into ~\.claude\skills\qwen-subagent\. Idempotent.
#   powershell -File scripts\qwen-subagent\install.ps1 [-Dest <dir>]
# The helper is a bash script: run it with Git Bash (the skill says so).
param([string]$Dest = (Join-Path $env:USERPROFILE ".claude\skills\qwen-subagent"))
$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
foreach ($f in "SKILL.md", "pi-models.json.template", "pi-settings.json", "run-qwen-agent.sh") {
    $src = Join-Path $PSScriptRoot $f; $dst = Join-Path $Dest $f
    if ((Test-Path $dst) -and ((Get-FileHash $src).Hash -eq (Get-FileHash $dst).Hash)) { Write-Output "unchanged: $dst" }
    else { Copy-Item -Force $src $dst; Write-Output "installed: $dst" }
}
$old = Join-Path $Dest "opencode.json.template"  # the recipe ran opencode until 2026-12-08
if (Test-Path $old) { Remove-Item -Force $old; Write-Output "removed: $old" }
Write-Output "Needs Pi: npm i -g @earendil-works/pi-coding-agent@1.8.0 (not the deprecated @mariozechner package)."
Write-Output "Next: put your router key in a file (outside any repo) and set QWEN_ROUTER_KEY_FILE to its path."
