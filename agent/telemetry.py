"""Writes what the agent does as OpenTelemetry spans, one JSON object a line.

Field names follow OpenTelemetry's conventions for generative AI and MCP (still marked
"Development"), as flat dotted keys: {"gen_ai.tool.name": "read_file", ...}. That is the shape
Sigma's own matcher reads without any field mapping.

Anything with structure (messages, arguments, results, tool definitions) is stored as JSON text,
which is how the conventions say to put it on a span.
"""
import json
from datetime import datetime, timezone

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult


class JsonLines(SpanExporter):
    """One line per finished span, in the order they finish."""

    def __init__(self, path):
        self.file = open(path, "w", encoding="utf-8", newline="\n")

    def export(self, spans):
        for span in spans:
            started = datetime.fromtimestamp(span.start_time / 1e9, timezone.utc)
            line = {"timestamp": started.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    "trace_id": f"{span.context.trace_id:032x}", "span_id": f"{span.context.span_id:016x}",
                    "name": span.name, **span.attributes}
            self.file.write(json.dumps(line, ensure_ascii=False) + "\n")
        self.file.flush()
        return SpanExportResult.SUCCESS

    def shutdown(self):
        self.file.close()


class Log:
    """The four kinds of line. `common` goes on every one of them."""

    def __init__(self, path, common):
        self.provider = TracerProvider(shutdown_on_exit=False)
        self.provider.add_span_processor(SimpleSpanProcessor(JsonLines(path)))
        self.tracer = self.provider.get_tracer("agent-detection-lab")
        self.common = common

    def span(self, name, **fields):
        return self.tracer.start_as_current_span(name, attributes={**self.common, **dots(fields)})

    def run(self, agent):
        """The whole run. The other lines share its trace_id; it finishes last."""
        return self.span(f"invoke_agent {agent}", gen_ai_operation_name="invoke_agent")

    def tool_list(self, server, definitions):
        with self.span("tools/list", mcp_method_name="tools/list", lab_mcp_server=server,
                       gen_ai_tool_definitions=as_json(definitions)):
            pass

    def chat(self, model, messages):
        return self.span(f"chat {model}", gen_ai_operation_name="chat", gen_ai_request_model=model,
                         gen_ai_input_messages=as_json(messages))

    def tool_call(self, name, call_id, arguments):
        return self.span(f"execute_tool {name}", gen_ai_operation_name="execute_tool", mcp_method_name="tools/call",
                         gen_ai_tool_name=name, gen_ai_tool_call_id=call_id, gen_ai_tool_call_arguments=arguments)

    def close(self):
        self.provider.shutdown()


# Python names can't hold dots, so the few field names used here are spelled out once.
NAMES = ("gen_ai.operation.name", "gen_ai.request.model", "gen_ai.input.messages", "gen_ai.output.messages",
         "gen_ai.tool.name", "gen_ai.tool.call.id", "gen_ai.tool.call.arguments", "gen_ai.tool.call.result",
         "gen_ai.tool.definitions", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
         "mcp.method.name", "error.type", "lab.mcp.server", "lab.run.end")
DOTTED = {name.replace(".", "_"): name for name in NAMES}


def dots(fields):
    return {DOTTED[key]: value for key, value in fields.items()}


def as_json(thing):
    return json.dumps(thing, ensure_ascii=False)
