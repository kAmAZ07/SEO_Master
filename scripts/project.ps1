param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('bootstrap', 'config', 'up', 'test', 'e2e', 'lint', 'build', 'down')]
    [string]$Action,
    [ValidateSet('dev', 'prod')]
    [string]$Mode = 'dev',
    [string]$Python = 'python',
    [string]$Php = 'php'
)

$ErrorActionPreference = 'Stop'
try {
    $Runner = Join-Path $PSScriptRoot 'project.py'
    $ExtraOptions = @()
    if ($Action -eq 'e2e') { $ExtraOptions += '--isolated' }
    $Executable = (Get-Command -Name $Python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    # Windows PowerShell treats redirected native stderr as ErrorRecord.
    # Preserve the runner's exit code even when a dependency emits a warning.
    $ErrorActionPreference = 'Continue'
    & $Executable $Runner $Action --mode $Mode --php $Php @ExtraOptions
    exit $LASTEXITCODE
}
catch {
    [Console]::Error.WriteLine('PROJECT_LAUNCH_FAILED: Python runner could not start.')
    exit 2
}
