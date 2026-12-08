# Installs the qwen-subagent skill and helper into ~\.claude\skills\qwen-subagent\. Idempotent.
#   powershell -File scripts\qwen-subagent\install.ps1 [-Dest <dir>]
# The helper is a bash script: run it with Git Bash (the skill says so).
param([string]$Dest = (Join-Path $env:USERPROFILE ".claude\skills\qwen-subagent"))
$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
foreach ($f in "SKILL.md", "opencode.json.template", "run-qwen-agent.sh") {
    $src = Join-Path $PSScriptRoot $f; $dst = Join-Path $Dest $f
    if ((Test-Path $dst) -and ((Get-FileHash $src).Hash -eq (Get-FileHash $dst).Hash)) { Write-Output "unchanged: $dst" }
    else { Copy-Item -Force $src $dst; Write-Output "installed: $dst" }
}
Write-Output "Next: put your router key in a file (outside any repo) and set QWEN_ROUTER_KEY_FILE to its path."
