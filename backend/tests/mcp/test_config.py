import json

import pytest
from app.mcp.config import McpConfigError, load_mcp_config


def test_parse_sse(tmp_path):
    f = tmp_path / "mcp.json"
    f.write_text(json.dumps({
        "mcpServers": {
            "howtocook-mcp": {"type": "sse", "url": "https://example/sse"}
        }
    }), encoding="utf-8")
    servers = load_mcp_config(str(f))
    assert len(servers) == 1
    s = servers[0]
    assert s.name == "howtocook-mcp"
    assert s.type == "sse"
    assert s.url == "https://example/sse"


def test_parse_streamable_http(tmp_path):
    f = tmp_path / "mcp.json"
    f.write_text(json.dumps({
        "mcpServers": {
            "howtocook-mcp": {"type": "streamable_http", "url": "https://example/mcp"}
        }
    }), encoding="utf-8")
    servers = load_mcp_config(str(f))
    assert len(servers) == 1
    s = servers[0]
    assert s.type == "streamable_http"
    assert s.url == "https://example/mcp"


def test_parse_stdio(tmp_path):
    f = tmp_path / "mcp.json"
    f.write_text(json.dumps({
        "mcpServers": {
            "local": {"type": "stdio", "command": "npx", "args": ["-y", "x"], "env": {"K": "v"}}
        }
    }), encoding="utf-8")
    servers = load_mcp_config(str(f))
    s = servers[0]
    assert s.type == "stdio"
    assert s.command == "npx"
    assert s.args == ["-y", "x"]
    assert s.env == {"K": "v"}


def test_missing_file_returns_empty(tmp_path):
    assert load_mcp_config(str(tmp_path / "nope.json")) == []


# --- 配置校验：结构/字段错误抛 McpConfigError（fail-fast，取代静默跳过）---

def _write(tmp_path, data):
    f = tmp_path / "mcp.json"
    f.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return str(f)


def test_invalid_type_raises(tmp_path):
    f = _write(tmp_path, {"mcpServers": {"x": {"type": "http", "url": "u"}}})
    with pytest.raises(McpConfigError, match="type"):
        load_mcp_config(f)


def test_sse_missing_url_raises(tmp_path):
    f = _write(tmp_path, {"mcpServers": {"x": {"type": "sse"}}})
    with pytest.raises(McpConfigError, match="url"):
        load_mcp_config(f)


def test_streamable_http_missing_url_raises(tmp_path):
    f = _write(tmp_path, {"mcpServers": {"x": {"type": "streamable_http"}}})
    with pytest.raises(McpConfigError, match="url"):
        load_mcp_config(f)


def test_stdio_missing_command_raises(tmp_path):
    f = _write(tmp_path, {"mcpServers": {"x": {"type": "stdio"}}})
    with pytest.raises(McpConfigError, match="command"):
        load_mcp_config(f)


def test_invalid_json_raises(tmp_path):
    f = _write(tmp_path, "{ not valid json")
    with pytest.raises(McpConfigError, match="解析失败"):
        load_mcp_config(f)


def test_mcpServers_wrong_type_raises(tmp_path):
    f = _write(tmp_path, {"mcpServers": [{"type": "sse", "url": "u"}]})
    with pytest.raises(McpConfigError, match="mcpServers"):
        load_mcp_config(f)
