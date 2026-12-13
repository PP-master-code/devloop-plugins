<#
.SYNOPSIS
  Takes agent review jobs of the dev_loop hub one after another with Claude Code headless (merge mode "agent").
.DESCRIPTION
  Runs `claude -p "/devloop-hub:hub-review <project>"` until the hub has no job left, then waits and asks again.
  Needs Claude Code with the devloop-hub plugin installed and the hub signed in once interactively. Every review
  runs on the account Claude Code is signed in with. Stop with Ctrl+C or -Once.
.EXAMPLE
  pwsh -File review-runner.ps1 -Project lastcharter -WaitMinutes 15
#>
param(
    [string]$Project = "",
    [int]$WaitMinutes = 15,
    [int]$MaxReviews = 20,
    [string]$Model = "",
    # Headless runs cannot answer permission prompts: allow the hub's tools and read-only tools only.
    [string]$AllowedTools = "mcp__devloop__*,mcp__plugin_devloop-hub_devloop__*,Agent,Task,Read,Grep,Glob",
    [string]$Log = "",
    [switch]$Once
)
$ErrorActionPreference = "Stop"
$done = 0
while ($true) {
    $cliArgs = @("-p", "/devloop-hub:hub-review $Project", "--output-format", "text")
    if ($Model) { $cliArgs += @("--model", $Model) }
    if ($AllowedTools) { $cliArgs += @("--allowedTools", $AllowedTools) }
    $out = & claude @args 2>&1 | Out-String
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm"
    $line = "[$stamp] $($out.Trim())"
    Write-Host $line
    if ($Log) { Add-Content -Path $Log -Value $line }
    $none = $out -match "(?i)no (review )?job|kein(en)? (Review-)?Auftrag"
    if (-not $none) { $done += 1 }
    if ($Once -or $done -ge $MaxReviews) { break }
    if ($none) { Start-Sleep -Seconds ($WaitMinutes * 60) }
}
Write-Host "Reviews done: $done"
