#Requires -Version 7.4

[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$ReportPath,

    [string]$BaseRef = 'origin/main'
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

function Write-CoverageSummary([string]$Message) {
    Write-Output $Message
    if ($env:GITHUB_STEP_SUMMARY) {
        Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY -Value $Message
    }
}

function Get-ProjectPath([string]$Path) {
    return $Path -replace '^(dotnet/src/[^/]+)/.*$', '$1'
}

$root = git -C $PSScriptRoot rev-parse --show-toplevel
$base = git -C $root merge-base -- $BaseRef HEAD
$diffArgs = @('-C', $root, 'diff', '--find-renames', '--no-ext-diff', '--no-textconv', '--no-color')
$entries = ((git @diffArgs --name-status -z --diff-filter=AMR $base -- dotnet/src) -join "`n") -split "`0"
$changed = [System.Collections.Generic.Dictionary[string, object]]::new([StringComparer]::Ordinal)
for ($i = 0; $i -lt $entries.Count -and $entries[$i];) {
    $status = $entries[$i++]
    $paths = @($entries[$i++])
    if ($status.StartsWith('R', [StringComparison]::Ordinal)) {
        $paths += $entries[$i++]
    }

    $path = $paths[-1]
    if ($path -cnotlike 'dotnet/src/*.cs') {
        continue
    }

    $hunks = @(git @diffArgs --unified=0 --inter-hunk-context=0 $base -- @($paths | ForEach-Object { ":(literal)$_" }) |
        Select-String '^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@')
    $lines = [System.Collections.Generic.HashSet[int]]::new()
    foreach ($hunk in $hunks) {
        $groups = $hunk.Matches[0].Groups
        $start = [int]$groups[1].Value
        $count = if ($groups[2].Success) { [int]$groups[2].Value } else { 1 }
        for ($line = $start; $line -lt $start + $count; $line++) {
            [void]$lines.Add($line)
        }
    }

    if ($lines.Count -gt 0) {
        $changed.Add($path, $lines)
    }
}

if ($changed.Count -eq 0) {
    Write-CoverageSummary 'No added or modified .NET implementation lines to measure.'
    return
}

$tracked = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
foreach ($path in (((git -C $root ls-files -z -- ':(glob)dotnet/src/**/*.cs') -join "`n") -split "`0")) {
    [void]$tracked.Add($path)
}

[xml]$coverage = Get-Content -LiteralPath $ReportPath -Raw
$files = [System.Collections.Generic.Dictionary[string, object]]::new([StringComparer]::Ordinal)
foreach ($record in $coverage.SelectNodes('/coverage/packages/package/classes/class')) {
    if ($record.GetAttribute('filename').Replace('\', '/') -cnotmatch '(?:^|/)(dotnet/src/.+\.cs)$' -or
        -not $tracked.Contains($Matches[1])) {
        continue
    }

    $path = $Matches[1]
    if (-not $files.ContainsKey($path)) {
        $files.Add($path, [System.Collections.Generic.Dictionary[int, bool]]::new())
    }
    $lines = $files[$path]
    foreach ($line in $record.SelectNodes('lines/line')) {
        $number = [int]$line.GetAttribute('number')
        # A source line can occur in multiple classes or assemblies. Any hit covers it.
        $lines[$number] = $lines[$number] -or ([long]$line.GetAttribute('hits') -gt 0)
    }
}

# A file absent from an instrumented project has no executable lines, e.g. only auto-properties.
# Treat it as missing only when its whole project is absent from the report.
$reportedProjects = [System.Collections.Generic.HashSet[string]]::new(
    [string[]]@($files.Keys | ForEach-Object { Get-ProjectPath $_ }), [StringComparer]::Ordinal)

$globalLines = $globalCovered = $changedLines = $changedCovered = 0
$missing = @($changed.Keys | Where-Object {
    -not $files.ContainsKey($_) -and -not $reportedProjects.Contains((Get-ProjectPath $_))
} | Sort-Object)
foreach ($path in $files.Keys) {
    foreach ($line in $files[$path].GetEnumerator()) {
        $globalLines++
        $globalCovered += [int]$line.Value
        if ($changed.ContainsKey($path) -and $changed[$path].Contains($line.Key)) {
            $changedLines++
            $changedCovered += [int]$line.Value
            if (-not $line.Value) {
                Write-Output ('Uncovered: {0}:{1}' -f $path, $line.Key)
            }
        }
    }
}

if ($globalLines -eq 0 -or $missing.Count -gt 0) {
    $message = 'Changed .NET line coverage is inconclusive: no coverage data for one or more changed source files.'
    Write-CoverageSummary $message
    foreach ($path in $missing) {
        Write-Output "Missing from Cobertura: $path"
    }
    throw $message
}

if ($changedLines -eq 0) {
    Write-CoverageSummary 'No changed .NET lines were executable according to the coverage report.'
    return
}

$failed = ([long]$changedCovered * $globalLines) -lt ([long]$globalCovered * $changedLines)
$result = if ($failed) { 'Below baseline' } else { 'Meets baseline' }
Write-CoverageSummary ('**{0}**: changed .NET lines {1:P2} ({2}/{3}); global .NET lines {4:P2} ({5}/{6}).' -f
    $result, ($changedCovered / $changedLines), $changedCovered, $changedLines,
    ($globalCovered / $globalLines), $globalCovered, $globalLines)

if ($failed) {
    exit 1
}
