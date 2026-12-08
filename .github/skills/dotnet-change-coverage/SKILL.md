---
name: dotnet-change-coverage
description: Measure .NET implementation coverage on changed lines against global .NET coverage. Use before submitting a pull request that modifies C# implementation files under dotnet/src.
---

# .NET change coverage

Changed executable C# lines under `dotnet/src` must meet or exceed the global line coverage of tracked
C# files in `dotnet/src`. Use the same full unit-test run for both numbers, not a targeted test run,
the CI per-assembly coverage gate, or a previous build on the base branch. Run this comparison
locally; CI applies its default threshold to reported assemblies unless a lower per-assembly threshold is configured.

## Generate the report

Use PowerShell 7.4+ from the repository root. Start with a fresh results directory so old reports
cannot affect either percentage. The commands use the CI coverage target (`net11.0`, Release),
Microsoft Testing Platform, the repository coverage settings, and the same ReportGenerator version
as CI. Stop if a command fails.

```powershell
Push-Location dotnet
try {
    $solution = Join-Path $PWD 'filtered-unit.slnx'
    $results = Join-Path ([IO.Path]::GetTempPath()) "agent-framework-coverage-$([guid]::NewGuid())"
    ./eng/scripts/New-FilteredSolution.ps1 -Solution agent-framework-dotnet.slnx -TargetFramework net11.0 `
        -Configuration Release -ExcludeSamples -TestProjectNameIncludeFilter '*UnitTests*' -OutputPath $solution
    dotnet test --solution $solution -f net11.0 -c Release -p:CopilotSkipCliDownload=true `
        --coverage --coverage-output-format cobertura --coverage-settings (Join-Path $PWD 'tests/coverage.runsettings') `
        --results-directory $results --ignore-exit-code 8
    if ($LASTEXITCODE -ne 0) { throw 'Unit tests failed; do not use partial coverage reports.' }

    $merged = Join-Path $results 'merged'
    dotnet tool exec dotnet-reportgenerator-globaltool@5.6.1 -- `
        "-reports:$results/**/*.cobertura.xml" "-targetdir:$merged" '-reporttypes:Cobertura'
    if ($LASTEXITCODE -ne 0) { throw 'Coverage report merge failed.' }
}
finally {
    Pop-Location
}
```

## Compare and act on the result

Fetch the current PR target (`git fetch origin main` for a PR targeting `main`). From the repository
root, run the comparison. Track new C# files before running it: Git includes changes
to tracked files in the working tree, but does not include untracked files.

```powershell
./dotnet/eng/scripts/Measure-DotnetChangeCoverage.ps1 -ReportPath (Join-Path $merged 'Cobertura.xml') -BaseRef origin/main
```

Use the actual PR target ref for a different base. The script compares the tested tree with Git's merge
base and intersects the destination-side lines in zero-context diff hunks with Cobertura
`class/lines/line` records. Deleted lines and unchanged lines in detected renames do not count.
It counts each file and line number once, even when multiple classes or assemblies report it, and
considers a line covered if any record has `hits > 0`. Comments and other lines not reported as
executable do not enter the denominator; tests, samples and generated files not tracked under
`dotnet/src` do not enter either percentage. The comparison uses the unrounded counts.

- If coverage is below baseline, use the logged `Uncovered:` locations to add or extend unit tests.
  Regenerate coverage in a fresh directory, rerun the comparison, and record the counts in the PR.
- If no changed lines are executable, record that the comparison is not applicable.
- A changed file missing from a project that appears in the report has no executable lines, for
  example a type with only auto-properties, and does not count. If the changed file's whole project is
  missing from the report, treat the result as inconclusive, not as a pass. Check that the full unit
  suite ran, the report matches the tested tree, and the assembly is instrumented for this target.
  Explain any remaining target or instrumentation limitation in the PR.

Remove the temporary coverage output and filtered solution when finished. Do not commit generated reports.
