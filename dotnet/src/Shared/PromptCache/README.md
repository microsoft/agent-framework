# PromptCache

Shared internal chat-client middleware (`PromptCachePreservingChatClient`) that normalizes service responses as they arrive to preserve provider prompt-cache prefixes across in-loop tool calls and replayed chat history.

To use this in your project, add the following to your `.csproj` file:

```xml
<PropertyGroup>
  <InjectSharedPromptCache>true</InjectSharedPromptCache>
</PropertyGroup>
```
