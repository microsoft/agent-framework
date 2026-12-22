# What this sample demonstrates

This sample shows how to implement a **signal protocol** as a custom `LoopEvaluator` for `LoopAgent`. The agent signals that it wants to stop by starting a line with `TASK_COMPLETE:` (the task is done) or `NEED_INPUT:` (it needs the user to answer a question).

The parsing lives in the sample rather than in the framework, so you can change the tokens, the matching rules, and the exit-reason values for your own use case.

## How it works

1. The agent's instructions teach it to emit `TASK_COMPLETE: <summary>` or `NEED_INPUT: <question>` at the start of a line.
2. `SignalLoopEvaluator` scans the assistant messages of the latest response, skipping fenced code blocks. When it finds a signal, it records `"completed"` or `"need_input"` under the `"loop_exit_reason"` key of `LoopContext.AdditionalProperties` and returns `LoopEvaluation.Stop()`. `TASK_COMPLETE:` wins over `NEED_INPUT:`.
3. On a non-streaming run, `LoopAgent` copies that value to `AgentResponse.AdditionalProperties["loop_exit_reason"]`, so the caller can read the exit reason without parsing the response text again.

The framework itself records only the reasons it owns: `"iteration_cap_reached"` when `MaxIterations` stops the loop, and `"completed"` when an `AIJudgeLoopEvaluator` decides the request was answered.

### Iteration-cap precedence

`LoopAgent` checks `MaxIterations` before it calls the evaluators. When the cap stops the loop, it records `"iteration_cap_reached"` and skips the evaluators, so they don't see a signal on that last iteration. The third run in the sample shows how to classify the final response explicitly. It keeps the framework's reason and treats the signal as a separate application outcome.

## Prerequisites

1. A Microsoft Foundry project with a deployed model (e.g., `gpt-5.4`)
2. Azure CLI installed and authenticated (`az login`)

## Environment Variables

```bash
# Required: Your Microsoft Foundry project endpoint
export FOUNDRY_PROJECT_ENDPOINT="https://your-account.services.ai.azure.com/api/projects/your-project"

# Optional: Model deployment name (defaults to gpt-5.4)
export FOUNDRY_MODEL="gpt-5.4"
```

## Running the Sample

```bash
cd dotnet
dotnet run --project samples/02-agents/Harness/Harness_Step07_LoopSignalProtocol
```

## What to Expect

The program runs three loops and prints each exit reason and final response:

1. A task the agent can finish: the exit reason is `completed`.
2. A task that needs a date from the user: the exit reason is `need_input`, and the response contains the question.
3. The first task with `MaxIterations = 1`: the exit reason is `iteration_cap_reached`, and the sample prints the signal it finds in the final response.
