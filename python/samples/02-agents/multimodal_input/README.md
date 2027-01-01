# Multimodal Input Examples

This folder contains examples demonstrating how to send multimodal content (images, audio, PDF files) to AI agents using the Agent Framework.

## Examples

### OpenAI Chat Client

- **File**: `openai_chat_multimodal.py`
- **Description**: Shows how to send images and PDFs with `OpenAIChatClient` (Responses API) and audio with `OpenAIChatCompletionClient` (Chat Completions API)
- **Supported formats**: PNG/JPEG images, WAV/MP3 audio, PDF documents

### Microsoft Foundry Image Input

- **File**: `azure_chat_multimodal.py`
- **Description**: Shows how to send images to Microsoft Foundry with `FoundryChatClient` (Responses API)
- **Supported formats**: PNG/JPEG images (this sample sends an image; `FoundryChatClient` uses the Responses API and also supports PDFs)

### Microsoft Foundry Image and PDF Input

- **File**: `azure_responses_multimodal.py`
- **Description**: Shows how to send images and PDF files to Microsoft Foundry with `FoundryChatClient` (Responses API)
- **Supported formats**: PNG/JPEG images, PDF documents (full multimodal support)

## Environment Variables

Set the following environment variables before running the examples:

**For OpenAI:**
- `OPENAI_API_KEY`: Your OpenAI API key

**For Microsoft Foundry (both Azure examples):**

- `FOUNDRY_PROJECT_ENDPOINT`: Your full Foundry project endpoint, e.g. `https://your-account.services.ai.azure.com/api/projects/your-project`
- `FOUNDRY_MODEL`: Your Foundry model deployment name

**Note:** You can also provide configuration directly in code instead of using environment variables:
```python
from agent_framework.foundry import FoundryChatClient
from azure.identity import AzureCliCredential

client = FoundryChatClient(
    credential=AzureCliCredential(),
    project_endpoint="https://your-account.services.ai.azure.com/api/projects/your-project",
    model="your-deployment-name",
)
```

## Authentication

Both Azure examples use `AzureCliCredential`. Run `az login` before starting either example. To use another Azure Identity credential, pass it to `FoundryChatClient` through `credential`.

## Running the Examples

```bash
# Run OpenAI example
python openai_chat_multimodal.py

# Run Azure Chat example
python azure_chat_multimodal.py

# Run Azure Responses example
python azure_responses_multimodal.py
```

## Using Your Own Files

The examples include small embedded test files for demonstration. To use your own files:

### Method 1: Data URIs (recommended)

```python
import base64

# Load and encode your file
with open("path/to/your/image.jpg", "rb") as f:
    image_data = f.read()
    image_base64 = base64.b64encode(image_data).decode('utf-8')
    image_uri = f"data:image/jpeg;base64,{image_base64}"

# Use in DataContent
Content.from_uri(
    uri=image_uri,
    media_type="image/jpeg"
)
```

### Method 2: Raw bytes

```python
# Load raw bytes
with open("path/to/your/image.jpg", "rb") as f:
    image_bytes = f.read()

# Use in DataContent
Content.from_data(
    data=image_bytes,
    media_type="image/jpeg"
)
```

## Supported File Types

| Type      | Formats              | Notes                          |
| --------- | -------------------- | ------------------------------ |
| Images    | PNG, JPEG, GIF, WebP | Most common image formats      |
| Audio     | WAV, MP3             | For transcription and analysis |
| Documents | PDF                  | Text extraction and analysis   |

## API Differences

- **OpenAI (`openai_chat_multimodal.py`)**: Uses `OpenAIChatClient` (Responses API) for images and PDFs, and `OpenAIChatCompletionClient` (Chat Completions API) for audio
- **Microsoft Foundry (`azure_chat_multimodal.py`, `azure_responses_multimodal.py`)**: Both samples use `FoundryChatClient` (Responses API), which supports images and PDF files

Choose the appropriate client based on your multimodal needs and available APIs.
