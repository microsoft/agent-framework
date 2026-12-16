# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from random import randint
from typing import TYPE_CHECKING, Annotated

from agent_framework import Message, tool
from agent_framework.foundry import FoundryChatClient
from agent_framework.observability import enable_sensitive_telemetry
from azure.identity import AzureCliCredential
from dotenv import load_dotenv
from opentelemetry.metrics import set_meter_provider
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.semconv._incubating.attributes.service_attributes import SERVICE_NAME
from opentelemetry.trace import set_tracer_provider
from pydantic import Field

if TYPE_CHECKING:
    import opentelemetry.sdk._logs as sdk_logs
    from opentelemetry._logs import LogRecord, set_logger_provider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, ConsoleLogRecordExporter
else:
    try:
        from opentelemetry.logs import set_logger_provider
    except ModuleNotFoundError as ex:
        if ex.name != "opentelemetry.logs":
            raise
        from opentelemetry._logs import set_logger_provider

    try:
        import opentelemetry.sdk.logs as sdk_logs
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor, ConsoleLogRecordExporter
    except ModuleNotFoundError as ex:
        if ex.name not in {"opentelemetry.sdk.logs", "opentelemetry.sdk.logs.export"}:
            raise
        import opentelemetry.sdk._logs as sdk_logs
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, ConsoleLogRecordExporter

# Load environment variables from .env file
load_dotenv()

"""
This sample shows how to manually configure to send traces, logs, and metrics to the console,
without using the `configure_otel_providers` helper function.
"""

resource = Resource.create({SERVICE_NAME: "ManualSetup"})


def setup_logging():
    # Create and set a global logger provider for the application.
    logger_provider = sdk_logs.LoggerProvider(resource=resource)
    # Log processors are initialized with an exporter which is responsible
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(ConsoleLogRecordExporter()))
    # Sets the global default logger provider
    set_logger_provider(logger_provider)
    # Create a logging handler to write logging records, in OTLP format, to the exporter.
    if hasattr(sdk_logs, "LoggingHandler"):
        handler = sdk_logs.LoggingHandler(logger_provider=logger_provider)
    else:
        # SDK 1.46 moved the handler to opentelemetry-instrumentation-logging.
        from opentelemetry.instrumentation.logging.handler import LoggingHandler as BaseLoggingHandler

        class NativeBodyLoggingHandler(BaseLoggingHandler):
            def _translate(self, record: logging.LogRecord) -> LogRecord:
                translated = super()._translate(record)
                if (
                    not self.formatter
                    and not record.args
                    and not isinstance(record.msg, str)
                    and isinstance(record.msg, (type(None), bool, bytes, int, float, str, Sequence, Mapping))
                ):
                    translated.body = record.msg
                return translated

        handler = NativeBodyLoggingHandler(logger_provider=logger_provider, log_code_attributes=True)
    # Attach the handler to the root logger. `getLogger()` with no arguments returns the root logger.
    # Events from all child loggers will be processed by this handler.
    logger = logging.getLogger()
    logger.addHandler(handler)
    # Set the logging level to NOTSET to allow all records to be processed by the handler.
    logger.setLevel(logging.NOTSET)


def setup_tracing():
    # Initialize a trace provider for the application. This is a factory for creating tracers.
    tracer_provider = TracerProvider(resource=resource)
    # Span processors are initialized with an exporter which is responsible
    # for sending the telemetry data to a particular backend.
    tracer_provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    # Sets the global default tracer provider
    set_tracer_provider(tracer_provider)


def setup_metrics():
    # Initialize a metric provider for the application. This is a factory for creating meters.
    meter_provider = MeterProvider(
        metric_readers=[PeriodicExportingMetricReader(ConsoleMetricExporter(), export_interval_millis=5000)],
        resource=resource,
    )
    # Sets the global default meter provider
    set_meter_provider(meter_provider)


# NOTE: approval_mode="never_require" is for sample brevity.
# Use "always_require" in production; see samples/02-agents/tools/function_tool_with_approval.py
# and samples/02-agents/tools/function_tool_with_approval_and_sessions.py.
@tool(approval_mode="never_require")
async def get_weather(
    location: Annotated[str, Field(description="The location to get the weather for.")],
) -> str:
    """Get the weather for a given location."""
    await asyncio.sleep(randint(0, 10) / 10.0)  # Simulate a network call
    conditions = ["sunny", "cloudy", "rainy", "stormy"]
    return f"The weather in {location} is {conditions[randint(0, 3)]} with a high of {randint(10, 30)}°C."


async def run_chat_client() -> None:
    """Run an AI service.

    This function runs an AI service and prints the output.
    Telemetry will be collected for the service execution behind the scenes,
    and the traces will be sent to the configured telemetry backend.

    The telemetry will include information about the AI service execution.

    Remarks:
        By default, the built-in non-`Raw...Client` chat clients already compose
        the layers in this order:
        `FunctionInvocationLayer -> ChatMiddlewareLayer -> ChatTelemetryLayer -> Raw/Base client`.

        When `FunctionInvocationLayer` is outside `ChatTelemetryLayer`,
        each call to the model is handled as a separate span.
        Keep `ChatMiddlewareLayer` outside telemetry
        so middleware latency does not skew those timings.
        By contrast, when telemetry is placed outside the function loop,
        a single span can cover one or more rounds of function calling.

        So for the scenario below, you should see the following:

        2 spans with gen_ai.operation.name=chat
            The first has finish_reason "tool_calls"
            The second has finish_reason "stop"
        2 spans with gen_ai.operation.name=execute_tool

    """
    client = FoundryChatClient(credential=AzureCliCredential())
    message = "What's the weather in Amsterdam and in Paris?"
    print(f"User: {message}")
    print("Assistant: ", end="")
    async for chunk in client.get_response(
        [Message(role="user", contents=[message])],
        stream=True,
        options={"tools": [get_weather]},
    ):
        if chunk.text:
            print(chunk.text, end="")
    print("")


async def main():
    """Run the selected scenario(s)."""
    setup_logging()
    setup_tracing()
    setup_metrics()
    # Instrumentation is enabled by default; call this to also capture sensitive data.
    enable_sensitive_telemetry()

    await run_chat_client()


if __name__ == "__main__":
    asyncio.run(main())
