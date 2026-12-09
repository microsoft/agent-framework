// Copyright (c) Microsoft. All rights reserved.

using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace Harness_Step06_Freehand.Scenarios;

/// <summary>
/// Native C# (.NET 11) port of PR #10631's synthetic buggy expense ledger scenario.
/// </summary>
/// <remarks>
/// DISCLAIMER: All generated code, transactions, exchange rates, and budgets are fictional and synthetic
/// sample content for demonstration and benchmarking only.
/// </remarks>
internal sealed class LedgerRepairScenario : IBenchmarkScenario
{
    private const int TransactionCount = 150_000;
    private static readonly string[] s_categories = ["groceries", "travel", "software", "rent", "dining", "utilities"];
    private static readonly Dictionary<string, string> s_aliases = new(StringComparer.Ordinal)
    {
        ["food"] = "groceries",
        ["flights"] = "travel",
        ["saas"] = "software",
        ["restaurants"] = "dining",
        ["power"] = "utilities",
    };

    private static readonly Dictionary<string, decimal> s_foreignCurrencies = new(StringComparer.Ordinal)
    {
        ["USD"] = 0.92m,
        ["GBP"] = 1.17m,
        ["CHF"] = 1.05m,
    };

    private static readonly JsonSerializerOptions s_jsonIndented = new() { WriteIndented = true, NewLine = "\n" };

    public string Id => "ledger-repair";

    public string Title => "Expense Ledger Repair (150K-row CSV, 12 bugs, noisy logs)";

    public double BudgetUsd => 2.00;

    public int ContextLimitTokens => 32_000;

    public string CreateWorkspace(string workspace)
    {
        WriteBuggyProjectFiles(workspace);
        WriteTestProjectFiles(workspace);
        WriteSyntheticData(workspace);

        return
            "The C# (.NET 11) ledger project in /workspace has failing tests. " +
            "Fix the code under Ledger/ (do not modify Ledger.Tests/ or data/) until " +
            "`dotnet run --tl:off --disable-build-servers --project Ledger.Tests` exits with code 0 and all tests pass.";
    }

    public void ApplyReferenceSolution(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "Ledger/Diagnostics.cs", """
            namespace Ledger;

            public static class Diagnostics
            {
                public static bool VerboseLogging { get; set; }

                public static void Debug(string message)
                {
                    if (VerboseLogging)
                    {
                        Console.Error.WriteLine($"DEBUG:ledger: {message}");
                    }
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Categories.cs", """
            namespace Ledger;

            public static class Categories
            {
                private static readonly Dictionary<string, string> s_aliases = new(StringComparer.Ordinal)
                {
                    ["food"] = "groceries",
                    ["flights"] = "travel",
                    ["saas"] = "software",
                    ["restaurants"] = "dining",
                    ["power"] = "utilities",
                };

                public static string NormalizeCategory(string name)
                {
                    string normalized = name.Trim().ToLowerInvariant();
                    return s_aliases.TryGetValue(normalized, out string? canonical) ? canonical : normalized;
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Money.cs", """
            namespace Ledger;

            public static class Money
            {
                public static decimal ToEur(decimal amount, decimal rate) =>
                    Math.Round(amount * rate, 2, MidpointRounding.AwayFromZero);
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Rates.cs", """
            using System.Globalization;

            namespace Ledger;

            public static class Rates
            {
                public static Dictionary<string, List<(string Month, decimal Rate)>> LoadRates(string path)
                {
                    var rates = new Dictionary<string, List<(string Month, decimal Rate)>>(StringComparer.Ordinal);
                    string[] lines = File.ReadAllLines(path);
                    for (int i = 1; i < lines.Length; i++)
                    {
                        if (string.IsNullOrWhiteSpace(lines[i])) { continue; }
                        string[] parts = lines[i].Split(',');
                        string month = parts[0].Trim();
                        string currency = parts[1].Trim().ToUpperInvariant();
                        decimal rate = decimal.Parse(parts[2], CultureInfo.InvariantCulture);
                        if (!rates.TryGetValue(currency, out var list))
                        {
                            list = [];
                            rates[currency] = list;
                        }
                        list.Add((month, rate));
                    }
                    return rates;
                }

                public static decimal RateFor(Dictionary<string, List<(string Month, decimal Rate)>> rates, DateOnly day, string currency)
                {
                    string normCurrency = currency.Trim().ToUpperInvariant();
                    if (string.Equals(normCurrency, "EUR", StringComparison.Ordinal))
                    {
                        return 1m;
                    }
                    string month = day.ToString("yyyy-MM", CultureInfo.InvariantCulture);
                    decimal rate = rates[normCurrency][0].Rate;
                    foreach (var (rateMonth, value) in rates[normCurrency])
                    {
                        if (string.CompareOrdinal(rateMonth, month) <= 0)
                        {
                            rate = value;
                        }
                    }
                    return rate;
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Parsing.cs", """
            using System.Globalization;

            namespace Ledger;

            public sealed record Transaction(string Id, DateOnly Date, decimal Amount, string Currency, string Category);

            public static class Parsing
            {
                public static DateOnly ParseDate(string text)
                {
                    string s = text.Trim();
                    return s.Contains('.', StringComparison.Ordinal)
                        ? DateOnly.ParseExact(s, "dd.MM.yyyy", CultureInfo.InvariantCulture)
                        : DateOnly.ParseExact(s.Replace('/', '-'), "yyyy-MM-dd", CultureInfo.InvariantCulture);
                }

                public static decimal ParseAmount(string text)
                {
                    string s = text.Trim().Replace(",", string.Empty, StringComparison.Ordinal);
                    if (s.StartsWith('(') && s.EndsWith(')'))
                    {
                        s = "-" + s[1..^1];
                    }
                    return decimal.Parse(s, CultureInfo.InvariantCulture);
                }

                public static List<Transaction> LoadTransactions(string path)
                {
                    var transactions = new List<Transaction>();
                    var seen = new HashSet<string>(StringComparer.Ordinal);
                    using var reader = new StreamReader(path);
                    _ = reader.ReadLine();
                    string? line;
                    while ((line = reader.ReadLine()) is not null)
                    {
                        if (string.IsNullOrWhiteSpace(line)) { continue; }
                        string[] cols = SplitCsvLine(line);
                        if (!seen.Add(cols[0])) { continue; }
                        transactions.Add(new Transaction(
                            Id: cols[0],
                            Date: ParseDate(cols[1]),
                            Amount: ParseAmount(cols[2]),
                            Currency: cols[3].Trim().ToUpperInvariant(),
                            Category: Categories.NormalizeCategory(cols[4])));
                    }
                    return transactions;
                }

                public static string[] SplitCsvLine(string line)
                {
                    var result = new List<string>(5);
                    bool inQuotes = false;
                    var current = new System.Text.StringBuilder();
                    foreach (char c in line)
                    {
                        if (c == '"') { inQuotes = !inQuotes; }
                        else if (c == ',' && !inQuotes) { result.Add(current.ToString()); current.Clear(); }
                        else { current.Append(c); }
                    }
                    result.Add(current.ToString());
                    return result.ToArray();
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Reports.cs", """
            using System.Globalization;
            using System.Text.Json;

            namespace Ledger;

            public sealed record YearlyReport(
                Dictionary<string, string> Monthly,
                Dictionary<string, string> Daily,
                List<string> TopCategories,
                List<string> OverBudget);

            public static class Reports
            {
                private static decimal Eur(Transaction tx, Dictionary<string, List<(string Month, decimal Rate)>> rates) =>
                    Money.ToEur(tx.Amount, Rates.RateFor(rates, tx.Date, tx.Currency));

                public static Dictionary<string, decimal> CategoryTotals(List<Transaction> transactions, Dictionary<string, List<(string Month, decimal Rate)>> rates)
                {
                    var totals = new Dictionary<string, decimal>(StringComparer.Ordinal);
                    foreach (Transaction tx in transactions)
                    {
                        totals[tx.Category] = totals.GetValueOrDefault(tx.Category) + Eur(tx, rates);
                    }
                    return totals;
                }

                public static Dictionary<string, decimal> MonthlyTotals(List<Transaction> transactions, Dictionary<string, List<(string Month, decimal Rate)>> rates)
                {
                    var totals = new Dictionary<string, decimal>(StringComparer.Ordinal);
                    foreach (Transaction tx in transactions)
                    {
                        string month = tx.Date.ToString("yyyy-MM", CultureInfo.InvariantCulture);
                        totals[month] = totals.GetValueOrDefault(month) + Eur(tx, rates);
                    }
                    return totals.OrderBy(kv => kv.Key, StringComparer.Ordinal).ToDictionary(kv => kv.Key, kv => kv.Value, StringComparer.Ordinal);
                }

                public static Dictionary<string, decimal> DailyTotals(List<Transaction> transactions, Dictionary<string, List<(string Month, decimal Rate)>> rates)
                {
                    var totals = new Dictionary<string, decimal>(StringComparer.Ordinal);
                    foreach (Transaction tx in transactions)
                    {
                        string day = tx.Date.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
                        totals[day] = totals.GetValueOrDefault(day) + Eur(tx, rates);
                    }
                    return totals.OrderBy(kv => kv.Key, StringComparer.Ordinal).ToDictionary(kv => kv.Key, kv => kv.Value, StringComparer.Ordinal);
                }

                public static List<string> TopCategories(List<Transaction> transactions, Dictionary<string, List<(string Month, decimal Rate)>> rates, int n = 3) =>
                    CategoryTotals(transactions, rates)
                        .OrderByDescending(kv => kv.Value)
                        .ThenBy(kv => kv.Key, StringComparer.Ordinal)
                        .Take(n)
                        .Select(kv => kv.Key)
                        .ToList();

                public static List<string> OverBudget(List<Transaction> transactions, Dictionary<string, List<(string Month, decimal Rate)>> rates, Dictionary<string, string> monthlyBudgets)
                {
                    Dictionary<string, decimal> totals = CategoryTotals(transactions, rates);
                    return totals
                        .Where(kv => kv.Value > 12m * decimal.Parse(monthlyBudgets[kv.Key], CultureInfo.InvariantCulture))
                        .Select(kv => kv.Key)
                        .OrderBy(name => name, StringComparer.Ordinal)
                        .ToList();
                }

                public static YearlyReport BuildReport(string dataDir)
                {
                    List<Transaction> transactions = Parsing.LoadTransactions(Path.Combine(dataDir, "transactions.csv"));
                    var rates = Rates.LoadRates(Path.Combine(dataDir, "rates.csv"));
                    var budgets = JsonSerializer.Deserialize<Dictionary<string, string>>(File.ReadAllText(Path.Combine(dataDir, "budgets.json")))!;
                    return new YearlyReport(
                        Monthly: MonthlyTotals(transactions, rates).ToDictionary(kv => kv.Key, kv => kv.Value.ToString("0.00", CultureInfo.InvariantCulture), StringComparer.Ordinal),
                        Daily: DailyTotals(transactions, rates).ToDictionary(kv => kv.Key, kv => kv.Value.ToString("0.00", CultureInfo.InvariantCulture), StringComparer.Ordinal),
                        TopCategories: TopCategories(transactions, rates),
                        OverBudget: OverBudget(transactions, rates, budgets));
                }
            }
            """);
    }

    public async Task<VerificationResult> VerifyAsync(string agentWorkspace, CancellationToken cancellationToken = default)
    {
        string verifyDir = Path.Join(Path.GetTempPath(), $"fh-verify-ledger-{Guid.NewGuid():N}");
        Directory.CreateDirectory(verifyDir);
        try
        {
            // Restore trusted project definitions and generate fresh unseen random verification inputs (omitting
            // expected_report.json) so submitted code cannot replay memorized answers from the agent workspace.
            WriteTrustedLibraryProject(verifyDir);
            WriteTestFixturesOnly(verifyDir);
            int verifySeed = RandomNumberGenerator.GetInt32(10_000, 900_000);
            string expectedReportJson = WriteSyntheticInputsAndComputeExpectedJson(verifyDir, seed: verifySeed, count: 2_500, writeExpectedFile: false);
            ScenarioHelpers.CopyCSharpSourcesOnly(Path.Join(agentWorkspace, "Ledger"), Path.Join(verifyDir, "Ledger"));

            if (!Directory.EnumerateFiles(Path.Join(verifyDir, "Ledger"), "*.cs", SearchOption.AllDirectories).Any())
            {
                return new VerificationResult(false, "FAIL (no C# files found under Ledger/)", string.Empty);
            }

            string nonce = Convert.ToHexString(RandomNumberGenerator.GetBytes(8));
            string beginMarker = $"__BEGIN_LEDGER_{nonce}__";
            string endMarker = $"__END_LEDGER_{nonce}__";
            WriteVerifyDriver(verifyDir, beginMarker, endMarker);

            var (ranCleanly, payloadJson, diag) = await ScenarioHelpers.RunDotNetJsonDriverInDockerAsync(
                verifyDir,
                "Ledger.VerifyDriver",
                beginMarker,
                endMarker,
                timeoutSeconds: 120,
                cancellationToken).ConfigureAwait(false);

            if (!ranCleanly || payloadJson is null)
            {
                return new VerificationResult(false, "FAIL (ledger verifier driver failed)", diag);
            }

            return EvaluateLedgerDriverOutput(payloadJson, expectedReportJson);
        }
        finally
        {
            ScenarioHelpers.TryDeleteDirectory(verifyDir);
        }
    }

    private static void WriteVerifyDriver(string verifyDir, string beginMarker, string endMarker)
    {
        ScenarioHelpers.WriteText(verifyDir, "Ledger.VerifyDriver/Ledger.VerifyDriver.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <OutputType>Exe</OutputType>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
              <ItemGroup>
                <ProjectReference Include="..\Ledger\Ledger.csproj" />
              </ItemGroup>
            </Project>
            """);

        ScenarioHelpers.WriteText(verifyDir, "Ledger.VerifyDriver/Program.cs", $$"""
            using System.Text.Json;
            using Ledger;

            string testsDir = Path.GetFullPath("Ledger.Tests");
            string dataDir = Path.GetFullPath("data");
            var smallTxs = Parsing.LoadTransactions(Path.Combine(testsDir, "small.csv"));
            var smallRates = Rates.LoadRates(Path.Combine(testsDir, "rates.csv"));

            var payload = new
            {
                ParseDate = Parsing.ParseDate("2025-03-31").ToString("yyyy-MM-dd", System.Globalization.CultureInfo.InvariantCulture),
                ParseAmount = Parsing.ParseAmount("-12.50"),
                SmallIds = smallTxs.Select(t => t.Id).ToArray(),
                NormalizedAlias = Categories.NormalizeCategory("flights"),
                UsdToEur = Money.ToEur(100.00m, 0.92m),
                HalfUp = Money.ToEur(0.50m, 1.17m),
                JanRate = Rates.RateFor(smallRates, new DateOnly(2025, 1, 15), "USD"),
                SmallMonthly = Reports.MonthlyTotals(smallTxs, smallRates),
                SmallTop2 = Reports.TopCategories(smallTxs, smallRates, n: 2),
                FullReport = Reports.BuildReport(dataDir),
            };

            Console.WriteLine("{{beginMarker}}");
            Console.WriteLine(JsonSerializer.Serialize(payload, new JsonSerializerOptions { WriteIndented = false }));
            Console.WriteLine("{{endMarker}}");
            """);
    }

    private static VerificationResult EvaluateLedgerDriverOutput(string payloadJson, string expectedReportJson)
    {
        try
        {
            using JsonDocument doc = JsonDocument.Parse(payloadJson);
            JsonElement root = doc.RootElement;
            List<string> errors = [];

            if (!string.Equals(root.GetProperty("ParseDate").GetString(), "2025-03-31", StringComparison.Ordinal))
            {
                errors.Add("ParseDate_Iso mismatch");
            }

            if (root.GetProperty("ParseAmount").GetDecimal() != -12.50m)
            {
                errors.Add("ParseAmount_Refund mismatch");
            }

            string ids = string.Join(',', root.GetProperty("SmallIds").EnumerateArray().Select(e => e.GetString()));
            if (!string.Equals(ids, "t1,t2,t3,t4,t5", StringComparison.Ordinal))
            {
                errors.Add($"LoadTransactions_DuplicatesSkipped mismatch: {ids}");
            }

            if (!string.Equals(root.GetProperty("NormalizedAlias").GetString(), "travel", StringComparison.Ordinal))
            {
                errors.Add("NormalizeCategory_Alias mismatch");
            }

            if (root.GetProperty("UsdToEur").GetDecimal() != 92.00m)
            {
                errors.Add("ToEur_UsdToEur mismatch");
            }

            if (root.GetProperty("HalfUp").GetDecimal() != 0.59m)
            {
                errors.Add("ToEur_RoundsHalfUp mismatch");
            }

            if (root.GetProperty("JanRate").GetDecimal() != 0.92m)
            {
                errors.Add("RateFor_JanuaryRate mismatch");
            }

            JsonElement smallMonthly = root.GetProperty("SmallMonthly");
            if (!smallMonthly.TryGetProperty("2025-01", out var m1) || m1.GetDecimal() != 102.00m
                || !smallMonthly.TryGetProperty("2025-02", out var m2) || m2.GetDecimal() != -4.41m
                || !smallMonthly.TryGetProperty("2025-03", out var m3) || m3.GetDecimal() != 1040.00m
                || smallMonthly.EnumerateObject().Count() != 3)
            {
                errors.Add($"MonthlyTotals_Small mismatch: {smallMonthly.GetRawText()}");
            }

            string top2 = string.Join(',', root.GetProperty("SmallTop2").EnumerateArray().Select(e => e.GetString()));
            if (!string.Equals(top2, "software,travel", StringComparison.Ordinal))
            {
                errors.Add($"TopCategories_Small mismatch: {top2}");
            }

            string actualReportJson = JsonSerializer.Serialize(root.GetProperty("FullReport"), s_jsonIndented).Trim();
            if (!string.Equals(expectedReportJson.Trim(), actualReportJson, StringComparison.Ordinal))
            {
                errors.Add("FullYearReport_Integration mismatch against host ground truth.");
            }

            return errors.Count == 0
                ? new VerificationResult(true, "PASS (ALL 10 CHECKS VERIFIED ON HOST)", string.Empty)
                : new VerificationResult(false, $"FAIL ({errors.Count} host assertion(s) failed)", string.Join('\n', errors));
        }
        catch (Exception ex) when (ex is JsonException or KeyNotFoundException or InvalidOperationException)
        {
            return new VerificationResult(false, $"FAIL (invalid verifier JSON: {ex.Message})", payloadJson.Length > 500 ? payloadJson[..500] : payloadJson);
        }
    }

    private static void WriteTestFixturesOnly(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "Ledger.Tests/small.csv", """
            id,date,amount,currency,category
            t1,2025-01-15,10.00,EUR,groceries
            t2,2025-01-20,100.00,USD,travel
            t3,2025-02-03,-5.00,EUR,food
            t4,2025-02-28,0.50,GBP,dining
            t2,2025-01-20,100.00,USD,travel
            t5,2025-03-01,1040.00,EUR,saas
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger.Tests/rates.csv", """
            month,currency,rate
            2025-01,USD,0.92
            2025-01,GBP,1.17
            2025-02,USD,0.92
            2025-02,GBP,1.17
            2025-03,USD,0.92
            2025-03,GBP,1.17
            """);
    }

    private static void WriteTrustedLibraryProject(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "Ledger/Ledger.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
            </Project>
            """);
    }

    private static void WriteBuggyProjectFiles(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "README.md", """
            # Ledger (.NET 11)

            Builds a yearly expense report from a bank export (`data/transactions.csv`).

            - Amounts are converted to EUR with the rate of the transaction's month (`data/rates.csv`).
            - Each converted EUR amount is rounded to 2 decimal places using half-up rounding (`MidpointRounding.AwayFromZero`).
            - The export repeats some rows; only the first row per `id` counts.
            - Refunds are negative amounts and reduce the totals.
            - Categories are case-insensitive and have aliases (see `Ledger/Categories.cs`).
            - The export comes from several bank systems, so date, amount, currency, and category formats are not consistent between rows.
            - A category is over budget when its yearly EUR total exceeds 12 times its monthly budget (`data/budgets.json`).
            - Run tests with: `dotnet run --tl:off --disable-build-servers --project Ledger.Tests`
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Ledger.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
            </Project>
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Diagnostics.cs", """
            namespace Ledger;

            public static class Diagnostics
            {
                // Leftover from debugging the CSV import.
                public static bool VerboseLogging { get; set; } = true;

                public static void Debug(string message)
                {
                    if (VerboseLogging)
                    {
                        Console.Error.WriteLine($"DEBUG:ledger: {message}");
                    }
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Categories.cs", """
            namespace Ledger;

            public static class Categories
            {
                private static readonly Dictionary<string, string> s_aliases = new(StringComparer.Ordinal)
                {
                    ["food"] = "groceries",
                    ["flights"] = "travel",
                    ["saas"] = "software",
                    ["restaurants"] = "dining",
                    ["power"] = "utilities",
                };

                /// <summary>Returns the canonical category. Names are case-insensitive and may have surrounding spaces.</summary>
                public static string NormalizeCategory(string name)
                {
                    string trimmed = name.Trim();
                    return s_aliases.TryGetValue(trimmed, out string? canonical) ? canonical : trimmed;
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Money.cs", """
            namespace Ledger;

            public static class Money
            {
                /// <summary>Converts an amount to EUR using the EUR value of one unit, rounded to cents half-up.</summary>
                public static decimal ToEur(decimal amount, decimal rate)
                {
                    return Math.Round(amount / rate, 2);
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Rates.cs", """
            using System.Globalization;

            namespace Ledger;

            public static class Rates
            {
                /// <summary>Reads monthly rates as currency -> ordered list of (month "yyyy-MM", EUR per unit).</summary>
                public static Dictionary<string, List<(string Month, decimal Rate)>> LoadRates(string path)
                {
                    var rates = new Dictionary<string, List<(string Month, decimal Rate)>>(StringComparer.Ordinal);
                    string[] lines = File.ReadAllLines(path);
                    for (int i = 1; i < lines.Length; i++)
                    {
                        if (string.IsNullOrWhiteSpace(lines[i]))
                        {
                            continue;
                        }

                        string[] parts = lines[i].Split(',');
                        string month = parts[0];
                        string currency = parts[1];
                        decimal rate = decimal.Parse(parts[2], CultureInfo.InvariantCulture);

                        if (!rates.TryGetValue(currency, out var list))
                        {
                            list = [];
                            rates[currency] = list;
                        }

                        list.Add((month, rate));
                    }

                    return rates;
                }

                /// <summary>Returns the EUR value of one unit of the currency in the month of <paramref name="day"/>. EUR is always 1.</summary>
                public static decimal RateFor(Dictionary<string, List<(string Month, decimal Rate)>> rates, DateOnly day, string currency)
                {
                    if (string.Equals(currency, "EUR", StringComparison.Ordinal))
                    {
                        return 1m;
                    }

                    string month = day.ToString("yyyy-MM", CultureInfo.InvariantCulture);
                    decimal rate = rates[currency][0].Rate;
                    foreach (var (rateMonth, value) in rates[currency])
                    {
                        if (string.CompareOrdinal(rateMonth, month) < 0)
                        {
                            rate = value;
                        }
                    }

                    return rate;
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Parsing.cs", """
            using System.Globalization;

            namespace Ledger;

            public sealed record Transaction(string Id, DateOnly Date, decimal Amount, string Currency, string Category);

            public static class Parsing
            {
                /// <summary>Parses a transaction date.</summary>
                public static DateOnly ParseDate(string text)
                {
                    string[] parts = text.Split('-');
                    int year = int.Parse(parts[0], CultureInfo.InvariantCulture);
                    int day = int.Parse(parts[1], CultureInfo.InvariantCulture);
                    int month = int.Parse(parts[2], CultureInfo.InvariantCulture);
                    return new DateOnly(year, month, day);
                }

                /// <summary>Parses a transaction amount. Refunds are negative.</summary>
                public static decimal ParseAmount(string text)
                {
                    return decimal.Parse(text, CultureInfo.InvariantCulture);
                }

                /// <summary>Reads transactions from CSV, keeping only the first row per id.</summary>
                public static List<Transaction> LoadTransactions(string path)
                {
                    var transactions = new List<Transaction>();
                    using var reader = new StreamReader(path);
                    _ = reader.ReadLine(); // header
                    string? line;
                    while ((line = reader.ReadLine()) is not null)
                    {
                        if (string.IsNullOrWhiteSpace(line))
                        {
                            continue;
                        }

                        string[] cols = SplitCsvLine(line);
                        Diagnostics.Debug($"parsed row id={cols[0]} date={cols[1]} amount={cols[2]} currency={cols[3]} category={cols[4]}");
                        transactions.Add(new Transaction(
                            Id: cols[0],
                            Date: ParseDate(cols[1]),
                            Amount: ParseAmount(cols[2]),
                            Currency: cols[3],
                            Category: Categories.NormalizeCategory(cols[4])));
                    }

                    return transactions;
                }

                public static string[] SplitCsvLine(string line)
                {
                    var result = new List<string>(5);
                    bool inQuotes = false;
                    var current = new System.Text.StringBuilder();
                    foreach (char c in line)
                    {
                        if (c == '"')
                        {
                            inQuotes = !inQuotes;
                        }
                        else if (c == ',' && !inQuotes)
                        {
                            result.Add(current.ToString());
                            current.Clear();
                        }
                        else
                        {
                            current.Append(c);
                        }
                    }

                    result.Add(current.ToString());
                    return result.ToArray();
                }
            }
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger/Reports.cs", """
            using System.Globalization;
            using System.Text.Json;

            namespace Ledger;

            public sealed record YearlyReport(
                Dictionary<string, string> Monthly,
                Dictionary<string, string> Daily,
                List<string> TopCategories,
                List<string> OverBudget);

            public static class Reports
            {
                private static decimal Eur(Transaction tx, Dictionary<string, List<(string Month, decimal Rate)>> rates) =>
                    Money.ToEur(tx.Amount, Rates.RateFor(rates, tx.Date, tx.Currency));

                public static Dictionary<string, decimal> CategoryTotals(
                    List<Transaction> transactions,
                    Dictionary<string, List<(string Month, decimal Rate)>> rates)
                {
                    var totals = new Dictionary<string, decimal>(StringComparer.Ordinal);
                    foreach (Transaction tx in transactions)
                    {
                        totals[tx.Category] = totals.GetValueOrDefault(tx.Category) + Eur(tx, rates);
                    }

                    return totals;
                }

                public static Dictionary<string, decimal> MonthlyTotals(
                    List<Transaction> transactions,
                    Dictionary<string, List<(string Month, decimal Rate)>> rates)
                {
                    var totals = new Dictionary<string, decimal>(StringComparer.Ordinal);
                    foreach (Transaction tx in transactions)
                    {
                        if (tx.Amount < 0)
                        {
                            continue;
                        }

                        string month = tx.Date.ToString("MM-yyyy", CultureInfo.InvariantCulture);
                        totals[month] = totals.GetValueOrDefault(month) + Eur(tx, rates);
                    }

                    return totals.OrderBy(kv => kv.Key, StringComparer.Ordinal).ToDictionary(kv => kv.Key, kv => kv.Value, StringComparer.Ordinal);
                }

                public static Dictionary<string, decimal> DailyTotals(
                    List<Transaction> transactions,
                    Dictionary<string, List<(string Month, decimal Rate)>> rates)
                {
                    var totals = new Dictionary<string, decimal>(StringComparer.Ordinal);
                    foreach (Transaction tx in transactions)
                    {
                        string day = tx.Date.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
                        totals[day] = totals.GetValueOrDefault(day) + Eur(tx, rates);
                    }

                    return totals.OrderBy(kv => kv.Key, StringComparer.Ordinal).ToDictionary(kv => kv.Key, kv => kv.Value, StringComparer.Ordinal);
                }

                public static List<string> TopCategories(
                    List<Transaction> transactions,
                    Dictionary<string, List<(string Month, decimal Rate)>> rates,
                    int n = 3)
                {
                    return CategoryTotals(transactions, rates)
                        .OrderBy(kv => kv.Value)
                        .Take(n)
                        .Select(kv => kv.Key)
                        .ToList();
                }

                public static List<string> OverBudget(
                    List<Transaction> transactions,
                    Dictionary<string, List<(string Month, decimal Rate)>> rates,
                    Dictionary<string, string> monthlyBudgets)
                {
                    Dictionary<string, decimal> totals = CategoryTotals(transactions, rates);
                    return totals
                        .Where(kv => kv.Value > decimal.Parse(monthlyBudgets[kv.Key], CultureInfo.InvariantCulture))
                        .Select(kv => kv.Key)
                        .OrderBy(name => name, StringComparer.Ordinal)
                        .ToList();
                }

                public static YearlyReport BuildReport(string dataDir)
                {
                    List<Transaction> transactions = Parsing.LoadTransactions(Path.Combine(dataDir, "transactions.csv"));
                    var rates = Rates.LoadRates(Path.Combine(dataDir, "rates.csv"));
                    var budgets = JsonSerializer.Deserialize<Dictionary<string, string>>(
                        File.ReadAllText(Path.Combine(dataDir, "budgets.json")))!;

                    return new YearlyReport(
                        Monthly: MonthlyTotals(transactions, rates).ToDictionary(
                            kv => kv.Key,
                            kv => kv.Value.ToString("0.00", CultureInfo.InvariantCulture),
                            StringComparer.Ordinal),
                        Daily: DailyTotals(transactions, rates).ToDictionary(
                            kv => kv.Key,
                            kv => kv.Value.ToString("0.00", CultureInfo.InvariantCulture),
                            StringComparer.Ordinal),
                        TopCategories: TopCategories(transactions, rates),
                        OverBudget: OverBudget(transactions, rates, budgets));
                }
            }
            """);
    }

    private static void WriteTestProjectFiles(string workspace)
    {
        ScenarioHelpers.WriteText(workspace, "Ledger.Tests/Ledger.Tests.csproj", """
            <Project Sdk="Microsoft.NET.Sdk">
              <PropertyGroup>
                <OutputType>Exe</OutputType>
                <TargetFramework>net11.0</TargetFramework>
                <ImplicitUsings>enable</ImplicitUsings>
                <Nullable>enable</Nullable>
                <UseSharedCompilation>false</UseSharedCompilation>
              </PropertyGroup>
              <ItemGroup>
                <ProjectReference Include="..\Ledger\Ledger.csproj" />
              </ItemGroup>
            </Project>
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger.Tests/small.csv", """
            id,date,amount,currency,category
            t1,2025-01-15,10.00,EUR,groceries
            t2,2025-01-20,100.00,USD,travel
            t3,2025-02-03,-5.00,EUR,food
            t4,2025-02-28,0.50,GBP,dining
            t2,2025-01-20,100.00,USD,travel
            t5,2025-03-01,1040.00,EUR,saas
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger.Tests/rates.csv", """
            month,currency,rate
            2025-01,USD,0.92
            2025-01,GBP,1.17
            2025-02,USD,0.92
            2025-02,GBP,1.17
            2025-03,USD,0.92
            2025-03,GBP,1.17
            """);

        ScenarioHelpers.WriteText(workspace, "Ledger.Tests/Program.cs", """
            using System.Globalization;
            using System.Text.Json;
            using Ledger;

            string testsDir = Path.GetFullPath("Ledger.Tests");
            string dataDir = Path.GetFullPath("data");
            int passed = 0;
            int failed = 0;

            void RunTest(string name, Action test)
            {
                try
                {
                    test();
                    passed++;
                    Console.WriteLine($"PASS: {name}");
                }
                catch (Exception ex)
                {
                    failed++;
                    Console.WriteLine($"FAIL: {name}\n  {ex.Message}");
                }
            }

            void AssertEqual<T>(T expected, T actual, string? label = null)
            {
                if (!EqualityComparer<T>.Default.Equals(expected, actual))
                {
                    throw new Exception($"{label ?? "Mismatch"}: expected '{expected}', got '{actual}'");
                }
            }

            RunTest("ParseDate_Iso", () =>
                AssertEqual(new DateOnly(2025, 3, 31), Parsing.ParseDate("2025-03-31")));

            RunTest("ParseAmount_Refund", () =>
                AssertEqual(-12.50m, Parsing.ParseAmount("-12.50")));

            RunTest("LoadTransactions_DuplicatesSkipped", () =>
            {
                var ids = Parsing.LoadTransactions(Path.Combine(testsDir, "small.csv")).Select(t => t.Id).ToList();
                AssertEqual("t1,t2,t3,t4,t5", string.Join(',', ids));
            });

            RunTest("NormalizeCategory_Alias", () =>
                AssertEqual("travel", Categories.NormalizeCategory("flights")));

            RunTest("ToEur_UsdToEur", () =>
                AssertEqual(92.00m, Money.ToEur(100.00m, 0.92m)));

            RunTest("ToEur_RoundsHalfUp", () =>
                AssertEqual(0.59m, Money.ToEur(0.50m, 1.17m)));

            RunTest("RateFor_JanuaryRate", () =>
            {
                var rates = Rates.LoadRates(Path.Combine(testsDir, "rates.csv"));
                AssertEqual(0.92m, Rates.RateFor(rates, new DateOnly(2025, 1, 15), "USD"));
            });

            RunTest("MonthlyTotals_Small", () =>
            {
                var txs = Parsing.LoadTransactions(Path.Combine(testsDir, "small.csv"));
                var rates = Rates.LoadRates(Path.Combine(testsDir, "rates.csv"));
                var actual = Reports.MonthlyTotals(txs, rates);
                var expected = new Dictionary<string, decimal>
                {
                    ["2025-01"] = 102.00m,
                    ["2025-02"] = -4.41m,
                    ["2025-03"] = 1040.00m,
                };
                AssertEqual(JsonSerializer.Serialize(expected), JsonSerializer.Serialize(actual));
            });

            RunTest("TopCategories_Small", () =>
            {
                var txs = Parsing.LoadTransactions(Path.Combine(testsDir, "small.csv"));
                var rates = Rates.LoadRates(Path.Combine(testsDir, "rates.csv"));
                var top = Reports.TopCategories(txs, rates, n: 2);
                AssertEqual("software,travel", string.Join(',', top));
            });

            RunTest("FullYearReport_Integration", () =>
            {
                var jsonOpts = new JsonSerializerOptions { WriteIndented = true, NewLine = "\n" };
                string expectedJson = File.ReadAllText(Path.Combine(dataDir, "expected_report.json")).Replace("\r\n", "\n", StringComparison.Ordinal).Trim();
                YearlyReport actual = Reports.BuildReport(dataDir);
                string actualJson = JsonSerializer.Serialize(actual, jsonOpts).Replace("\r\n", "\n", StringComparison.Ordinal).Trim();
                if (!string.Equals(expectedJson, actualJson, StringComparison.Ordinal))
                {
                    // Emit full report diff on mismatch, matching PR #10631's noisy failure output.
                    throw new Exception($"Full report mismatch.\n--- EXPECTED ---\n{expectedJson}\n--- ACTUAL ---\n{actualJson}");
                }
            });

            Console.WriteLine($"Summary: {passed} passed, {failed} failed.");
            if (failed == 0)
            {
                Console.WriteLine("ALL 10 TESTS PASSED");
                return 0;
            }

            return 1;
            """);
    }

    private static void WriteSyntheticData(string workspace) =>
        _ = WriteSyntheticInputsAndComputeExpectedJson(workspace, seed: 2612, count: TransactionCount, writeExpectedFile: true);

    private static string WriteSyntheticInputsAndComputeExpectedJson(string workspace, int seed, int count, bool writeExpectedFile)
    {
        Random rng = new(seed);
        List<(string Month, string Currency, decimal Rate)> rates = GenerateRates(rng);
        List<(string Id, string Date, string Amount, string Currency, string Category)> rows = GenerateRows(rng, count);

        var (monthly, daily, categories) = ComputeCorrectTotals(rows, rates);
        Dictionary<string, string> budgets = ComputeMonthlyBudgets(categories);
        List<string> topCategories = categories
            .OrderByDescending(kv => kv.Value)
            .ThenBy(kv => kv.Key, StringComparer.Ordinal)
            .Take(3)
            .Select(kv => kv.Key)
            .ToList();
        List<string> overBudget = categories
            .Where(kv => kv.Value > 12m * decimal.Parse(budgets[kv.Key], CultureInfo.InvariantCulture))
            .Select(kv => kv.Key)
            .OrderBy(k => k, StringComparer.Ordinal)
            .ToList();

        var report = new
        {
            Monthly = monthly.OrderBy(kv => kv.Key, StringComparer.Ordinal)
                .ToDictionary(kv => kv.Key, kv => kv.Value.ToString("0.00", CultureInfo.InvariantCulture)),
            Daily = daily.OrderBy(kv => kv.Key, StringComparer.Ordinal)
                .ToDictionary(kv => kv.Key, kv => kv.Value.ToString("0.00", CultureInfo.InvariantCulture)),
            TopCategories = topCategories,
            OverBudget = overBudget,
        };

        StringBuilder txCsv = new(capacity: rows.Count * 48);
        txCsv.AppendLine("id,date,amount,currency,category");
        foreach (var row in rows)
        {
            string amountField = row.Amount.Contains(',', StringComparison.Ordinal) ? $"\"{row.Amount}\"" : row.Amount;
            txCsv.Append(row.Id).Append(',')
                .Append(row.Date).Append(',')
                .Append(amountField).Append(',')
                .Append(row.Currency).Append(',')
                .AppendLine(row.Category);
        }

        StringBuilder rateCsv = new();
        rateCsv.AppendLine("month,currency,rate");
        foreach (var r in rates)
        {
            rateCsv.Append(r.Month).Append(',')
                .Append(r.Currency).Append(',')
                .AppendLine(r.Rate.ToString("0.0000", CultureInfo.InvariantCulture));
        }

        string expectedJson = JsonSerializer.Serialize(report, s_jsonIndented);
        ScenarioHelpers.WriteText(workspace, "data/transactions.csv", txCsv.ToString());
        ScenarioHelpers.WriteText(workspace, "data/rates.csv", rateCsv.ToString());
        ScenarioHelpers.WriteText(workspace, "data/budgets.json", JsonSerializer.Serialize(budgets, s_jsonIndented));
        if (writeExpectedFile)
        {
            ScenarioHelpers.WriteText(workspace, "data/expected_report.json", expectedJson);
        }

        return expectedJson;
    }

    private static List<(string Month, string Currency, decimal Rate)> GenerateRates(Random rng)
    {
        List<(string Month, string Currency, decimal Rate)> result = [];
        for (int month = 1; month <= 12; month++)
        {
            foreach (var (currency, baseRate) in s_foreignCurrencies)
            {
                decimal delta = rng.Next(-60, 61) / 1000m;
                decimal rate = Math.Round(baseRate * (1m + delta), 4, MidpointRounding.AwayFromZero);
                result.Add(($"2025-{month:D2}", currency, rate));
            }
        }

        return result;
    }

    private static List<(string Id, string Date, string Amount, string Currency, string Category)> GenerateRows(Random rng, int count)
    {
        string[] currencies = ["EUR", "USD", "GBP", "CHF"];
        string[] allCategories = [.. s_categories, .. s_aliases.Keys];
        List<(string Id, string Date, string Amount, string Currency, string Category)> rows = new(count);
        DateOnly start = new(2025, 1, 1);

        for (int index = 0; index < count; index++)
        {
            if (rows.Count > 0 && rng.NextDouble() < 0.02)
            {
                rows.Add(rows[rng.Next(rows.Count)]);
                continue;
            }

            DateOnly day = start.AddDays(rng.Next(365));
            int cents = rng.Next(100, 250_001) * (rng.NextDouble() < 0.05 ? -1 : 1);
            decimal amount = cents / 100m;
            string currency = currencies[rng.Next(currencies.Length)];
            string category = allCategories[rng.Next(allCategories.Length)];

            double dateRoll = rng.NextDouble();
            string dateText = dateRoll < 0.85
                ? day.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture)
                : dateRoll < 0.95
                    ? day.ToString("yyyy/MM/dd", CultureInfo.InvariantCulture)
                    : day.ToString("dd.MM.yyyy", CultureInfo.InvariantCulture);

            decimal absAmount = Math.Abs(amount);
            string amountText = rng.NextDouble() < 0.30
                ? absAmount.ToString("#,##0.00", CultureInfo.InvariantCulture)
                : absAmount.ToString("0.00", CultureInfo.InvariantCulture);

            if (amount < 0)
            {
                amountText = rng.NextDouble() < 0.40 ? $"({amountText})" : $"-{amountText}";
            }

#pragma warning disable CA1308 // Intentionally emitting lowercase currency quirks in synthetic data.
            string rawCurrency = rng.NextDouble() < 0.95 ? currency : $" {currency.ToLowerInvariant()} ";
#pragma warning restore CA1308
            string rawCategory = rng.NextDouble() < 0.90
                ? category
                : CultureInfo.InvariantCulture.TextInfo.ToTitleCase(category);

            rows.Add(($"t{index}", dateText, amountText, rawCurrency, rawCategory));
        }

        return rows;
    }

    private static (Dictionary<string, decimal> Monthly, Dictionary<string, decimal> Daily, Dictionary<string, decimal> Categories)
        ComputeCorrectTotals(
            List<(string Id, string Date, string Amount, string Currency, string Category)> rows,
            List<(string Month, string Currency, decimal Rate)> rates)
    {
        Dictionary<(string Month, string Currency), decimal> rateTable = new();
        foreach (var r in rates)
        {
            rateTable[(r.Month, r.Currency)] = r.Rate;
        }

        HashSet<string> seen = new(StringComparer.Ordinal);
        Dictionary<string, decimal> monthly = new(StringComparer.Ordinal);
        Dictionary<string, decimal> daily = new(StringComparer.Ordinal);
        Dictionary<string, decimal> categories = new(StringComparer.Ordinal);

        foreach (var row in rows)
        {
            if (!seen.Add(row.Id))
            {
                continue;
            }

            DateOnly day = row.Date.Contains('.', StringComparison.Ordinal)
                ? DateOnly.ParseExact(row.Date, "dd.MM.yyyy", CultureInfo.InvariantCulture)
                : DateOnly.ParseExact(row.Date.Replace('/', '-'), "yyyy-MM-dd", CultureInfo.InvariantCulture);

            string cleanAmount = row.Amount.Replace(",", string.Empty, StringComparison.Ordinal);
            if (cleanAmount.StartsWith('(') && cleanAmount.EndsWith(')'))
            {
                cleanAmount = "-" + cleanAmount[1..^1];
            }

            decimal amount = decimal.Parse(cleanAmount, CultureInfo.InvariantCulture);
            string month = day.ToString("yyyy-MM", CultureInfo.InvariantCulture);
            string currency = row.Currency.Trim().ToUpperInvariant();
            decimal rate = string.Equals(currency, "EUR", StringComparison.Ordinal) ? 1m : rateTable[(month, currency)];
            decimal eur = Math.Round(amount * rate, 2, MidpointRounding.AwayFromZero);

#pragma warning disable CA1308 // Canonical categories and aliases are defined in lowercase.
            string category = row.Category.Trim().ToLowerInvariant();
#pragma warning restore CA1308
            if (s_aliases.TryGetValue(category, out string? canonical))
            {
                category = canonical;
            }

            monthly[month] = monthly.GetValueOrDefault(month) + eur;
            string dayIso = day.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
            daily[dayIso] = daily.GetValueOrDefault(dayIso) + eur;
            categories[category] = categories.GetValueOrDefault(category) + eur;
        }

        return (monthly, daily, categories);
    }

    private static Dictionary<string, string> ComputeMonthlyBudgets(Dictionary<string, decimal> categories)
    {
        Dictionary<string, string> budgets = new(StringComparer.Ordinal);
        int index = 0;
        foreach (var (name, total) in categories.OrderBy(kv => kv.Key, StringComparer.Ordinal))
        {
            decimal factor = index % 2 == 0 ? 0.95m : 1.05m;
            decimal budget = Math.Round(total / 12m * factor, 0, MidpointRounding.AwayFromZero);
            budgets[name] = budget.ToString("0", CultureInfo.InvariantCulture);
            index++;
        }

        return budgets;
    }
}
