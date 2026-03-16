"""
Interactive test client for the S3 CSV Logs MCP Server.
Run: python test_mcp.py
"""

import json
import sys
import boto3

REGION = "us-west-2"
FUNCTION_NAME = "s3-csv-logs-mcp-server"

client = boto3.client("lambda", region_name=REGION)


def invoke_mcp(method, params=None):
    payload = {"jsonrpc": "2.0", "method": method, "id": 1}
    if params:
        payload["params"] = params

    event = {
        "version": "2.0",
        "requestContext": {"http": {"method": "POST", "path": "/"}},
        "headers": {"content-type": "application/json"},
        "body": json.dumps(payload),
        "isBase64Encoded": False,
    }

    resp = client.invoke(FunctionName=FUNCTION_NAME, Payload=json.dumps(event))
    result = json.loads(resp["Payload"].read())
    rpc = json.loads(result["body"])
    return rpc.get("result", rpc.get("error", {}))


def call_tool(tool_name, arguments=None):
    resp = invoke_mcp("tools/call", {
        "name": tool_name,
        "arguments": arguments or {},
    })
    text = resp["content"][0]["text"]
    return json.loads(text) if isinstance(text, str) else text


def show(data):
    print(json.dumps(data, indent=2, default=str)[:3000])
    total = len(data.get("results", data.get("records", data.get("files", []))))
    if total > 10:
        print(f"\n... showing first entries of {total} total")


def list_tools():
    resp = invoke_mcp("tools/list")
    tools = resp.get("tools", [])
    print("\nAvailable tools:")
    for i, t in enumerate(tools, 1):
        params = list(t["inputSchema"].get("properties", {}).keys())
        params_str = f"({', '.join(params)})" if params else "(no params)"
        print(f"  {i}. {t['name']} {params_str}")
    print()
    return tools


def interactive():
    print("=" * 60)
    print("  MCP Server Interactive Test Client")
    print("=" * 60)

    # Show tools on startup
    tools = list_tools()
    tool_names = [t["name"] for t in tools]

    print("Commands:")
    print("  <tool_name>              - Call a tool (prompts for params)")
    print("  sql <query>              - Shortcut for query_logs")
    print("  tools                    - List all tools")
    print("  exit                     - Quit")
    print()

    while True:
        try:
            user_input = input(">> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye!")
            break

        if not user_input:
            continue

        if user_input.lower() == "exit":
            print("Bye!")
            break

        if user_input.lower() == "tools":
            tools = list_tools()
            tool_names = [t["name"] for t in tools]
            continue

        # Shortcut: "sql SELECT ..."
        if user_input.lower().startswith("sql "):
            sql = user_input[4:].strip()
            print(f"\nCalling query_logs...")
            result = call_tool("query_logs", {"query": sql})
            show(result)
            print()
            continue

        # Check if input matches a tool name
        parts = user_input.split(maxsplit=1)
        tool_name = parts[0]

        if tool_name not in tool_names:
            # Maybe it's a number
            try:
                idx = int(tool_name) - 1
                if 0 <= idx < len(tool_names):
                    tool_name = tool_names[idx]
                else:
                    print(f"Unknown tool: {tool_name}. Type 'tools' to see available tools.")
                    continue
            except ValueError:
                print(f"Unknown tool: {tool_name}. Type 'tools' to see available tools.")
                continue

        # Get tool schema
        tool_schema = next(t for t in tools if t["name"] == tool_name)
        properties = tool_schema["inputSchema"].get("properties", {})
        required = tool_schema["inputSchema"].get("required", [])

        # Collect arguments
        arguments = {}

        # If tool has a single param and user provided it inline, use it
        if len(properties) == 1 and len(parts) > 1:
            param_name = list(properties.keys())[0]
            arguments[param_name] = parts[1]
        elif properties:
            print(f"\nParameters for {tool_name}:")
            for param_name, param_info in properties.items():
                is_required = param_name in required
                desc = param_info.get("description", "")
                prompt = f"  {param_name}"
                if not is_required:
                    prompt += " (optional, Enter to skip)"
                prompt += f": "

                if desc:
                    print(f"    [{desc[:80]}]")

                value = input(prompt).strip()
                if value:
                    if param_info.get("type") == "integer":
                        try:
                            value = int(value)
                        except ValueError:
                            pass
                    arguments[param_name] = value
                elif is_required:
                    print(f"  {param_name} is required!")
                    break

        print(f"\nCalling {tool_name}({json.dumps(arguments)[:100]})...")
        result = call_tool(tool_name, arguments)
        show(result)
        print()


if __name__ == "__main__":
    interactive()
