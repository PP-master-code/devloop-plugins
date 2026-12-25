<#
.SYNOPSIS
  Takes agent review jobs of the dev_loop hub one after another with Claude Code headless (merge mode "agent").
.DESCRIPTION
  Runs `claude -p "/devloop-hub:hub-review <project>"` until the hub has no job left, then waits and asks again.
  Needs Claude Code signed in and the hub connected once interactively (plugin server or claude.ai connector).
  Every review runs on the account Claude Code is signed in with. Stop with Ctrl+C or -Once.
  Only an answer with the line REVIEW_DONE counts as a review; then the runner asks for the next job at once. After
  every other answer it waits -WaitMinutes first. A failed run (non-zero exit, CLI error) is no review: the runner
  stops after -MaxFailures failures in a row. A usage limit is no failure: it waits until the limit is over.
  -MaxReviews 0 (default) means no limit.
.EXAMPLE
  pwsh -File review-runner.ps1 -Project lastcharter -WaitMinutes 15 -Log C:\ProgramData\devloop-runner\reviewer.log
#>
param(
    [string]$Project = "",
    [int]$WaitMinutes = 15,
    [int]$MaxReviews = 0,
    [int]$MaxFailures = 5,
    [string]$Model = "",
    # Headless runs cannot answer permission prompts: allow the hub's tools (plugin server, a manually added
    # "devloop" server or the claude.ai connector) and read-only tools only.
    [string]$AllowedTools = "mcp__devloop__*,mcp__plugin_devloop-hub_devloop__*,mcp__claude_ai_P2_Dev_Loop_MCP_Hub__*,Agent,Task,Read,Grep,Glob",
    [string]$Log = "",
    [switch]$Once
)
$ErrorActionPreference = "Stop"

function Write-RunnerLog([string]$text) {
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm')] $text"
    Write-Host $line
    if ($Log) { Add-Content -Path $Log -Value $line }
}

$done = 0
$failures = 0
while ($true) {
    $cliArgs = @("-p", "/devloop-hub:hub-review $Project", "--output-format", "text")
    if ($Model) { $cliArgs += @("--model", $Model) }
    if ($AllowedTools) { $cliArgs += @("--allowedTools", $AllowedTools) }
    $ErrorActionPreference = "Continue"  # claude writes progress to stderr; judge by exit code and output
    $out = & claude @cliArgs 2>&1 | Out-String
    $code = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    $text = $out.Trim()
    # The marker of /hub-review on a line of its own. Everything else (hub tools missing, a question back, a command
    # older than the marker) is logged and followed by a pause, so nothing can call Claude in a tight loop.
    $reviewed = $code -eq 0 -and $text -match '(?m)^[\s*`]*REVIEW_DONE[\s*`.]*$'
    $none = -not $reviewed -and $code -eq 0 -and $text -match "NO_REVIEW_JOB|(?i)no (review )?job|kein(en)? (Review-)?Auftrag"
    $limited = -not $reviewed -and -not $none -and
        $text -match '(?i)\b(usage|session|weekly|5-hour|opus|sonnet|fable) limit|hit your .{0,20}limit|limit reached'
    $failed = -not $limited -and ($code -ne 0 -or $text -eq "" -or $text -match "^(?i)error:")
    if ($failed) {
        $failures += 1
        Write-RunnerLog "FAILED (exit $code, $failures in a row): $text"
        if ($failures -ge $MaxFailures) { Write-RunnerLog "stopping after $failures failures in a row"; exit 1 }
    } elseif ($limited) {
        Write-RunnerLog "usage limit, waiting: $text"
    } elseif ($reviewed -or $none) {
        $failures = 0
        Write-RunnerLog $text
        if ($reviewed) { $done += 1 }
    } else {
        Write-RunnerLog "NOT CONFIRMED (no line REVIEW_DONE), not counted as a review: $text"
    }
    if ($Once -or ($MaxReviews -gt 0 -and $done -ge $MaxReviews)) { break }
    if (-not $reviewed) { Start-Sleep -Seconds ($WaitMinutes * 60) }
}
Write-RunnerLog "reviews done: $done"
if (-not $reviewed -and -not $none) { exit 1 }
