param (
    [string]$JsonReportPath,
    [double]$CoverageThreshold
)

$jsonContent = Get-Content $JsonReportPath -Raw | ConvertFrom-Json
$coverageBelowThreshold = $false

$assemblyCoverageThresholds = @{
    'HostedHarnessResearch' = 0 # Sample referenced by unit tests.

    # Raise these floors as coverage improves, then remove them at the default threshold.
    'Microsoft.Agents.AI.A2A' = 89.9
    'Microsoft.Agents.AI.Copilot' = 87.4
    'Microsoft.Agents.AI.DevUI' = 90.8
    'Microsoft.Agents.AI.Foundry' = 84.4
    'Microsoft.Agents.AI.Hosting.A2A' = 85.7
    'Microsoft.Agents.AI.Hosting.AGUI.AspNetCore' = 65.6
    'Microsoft.Agents.AI.Hosting.OpenAI' = 85.9
    'Microsoft.Agents.AI.Hyperlight' = 87.2
    'Microsoft.Agents.AI.LocalCodeAct' = 80
    'Microsoft.Agents.AI.OpenAI' = 85.9
    'Microsoft.Agents.AI.Purview' = 89
    'Microsoft.Agents.AI.Tools.Shell' = 81.3
    'Microsoft.Agents.AI.Workflows' = 89
    'Microsoft.Agents.AI.Workflows.Declarative' = 91.6
    'Microsoft.Agents.AI.Workflows.Declarative.Foundry' = 80.7
    'Microsoft.Agents.AI.Workflows.Declarative.Mcp' = 88.7
    'Microsoft.Agents.AI.Workflows.Generators' = 81.4
}

function Get-FormattedValue {
    param (
        [double]$Coverage,
        [Nullable[double]]$Threshold
    )
    $formattedNumber = "{0:N1}" -f $Coverage
    $icon = if ($null -eq $Threshold) { "" } elseif ($Coverage -ge $Threshold) { '✅' } else { '❌' }
    
    return "$formattedNumber% $icon"
}

$totallines = $jsonContent.summary.totallines
$totalbranches = $jsonContent.summary.totalbranches
$lineCoverage = $jsonContent.summary.linecoverage
$branchCoverage = $jsonContent.summary.branchcoverage

$totalTableData = [PSCustomObject]@{
    'Metric'          = 'Total Coverage'
    'Total Lines'     = $totallines
    'Total Branches'  = $totalbranches
    'Line Coverage'   = Get-FormattedValue -Coverage $lineCoverage
    'Branch Coverage' = Get-FormattedValue -Coverage $branchCoverage
}

$totalTableData | Format-Table -AutoSize

$assemblyTableData = @()

foreach ($assembly in $jsonContent.coverage.assemblies) {
    $assemblyName = $assembly.name
    $assemblyTotallines = $assembly.totallines
    $assemblyTotalbranches = $assembly.totalbranches
    $assemblyLineCoverage = $assembly.coverage
    $assemblyBranchCoverage = $assembly.branchcoverage
    
    $assemblyThreshold = $CoverageThreshold
    if ($assemblyCoverageThresholds.ContainsKey($assemblyName)) {
        $assemblyThreshold = [Math]::Min($CoverageThreshold, [double]$assemblyCoverageThresholds[$assemblyName])
    }

    $lineCoverageFailed = $assemblyLineCoverage -lt $assemblyThreshold -and $assemblyTotallines -gt 0
    $branchCoverageFailed = $assemblyBranchCoverage -lt $assemblyThreshold -and $assemblyTotalbranches -gt 0

    if ($lineCoverageFailed -or $branchCoverageFailed) {
        $coverageBelowThreshold = $true
    }

    $assemblyTableData += [PSCustomObject]@{
        'Assembly Name' = $assemblyName
        'Total Lines'     = $assemblyTotallines
        'Total Branches'  = $assemblyTotalbranches
        'Threshold'      = $assemblyThreshold
        'Line Coverage'   = Get-FormattedValue -Coverage $assemblyLineCoverage -Threshold $(if ($assemblyTotallines -gt 0) { $assemblyThreshold })
        'Branch Coverage' = Get-FormattedValue -Coverage $assemblyBranchCoverage -Threshold $(if ($assemblyTotalbranches -gt 0) { $assemblyThreshold })
    }
}

$sortedTable = $assemblyTableData | Sort-Object Threshold -Descending

$sortedTable | Format-Table -AutoSize

if ($coverageBelowThreshold) {
    Write-Host "One or more assemblies are below their coverage threshold. Stopping the task."
    exit 1
}
