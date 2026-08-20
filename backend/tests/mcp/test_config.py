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
    servers, errors = load_mcp_config(str(f))
    assert len(servers) == 1
    assert errors == []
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
    servers, errors = load_mcp_config(str(f))
    assert errors == []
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
    servers, _ = load_mcp_config(str(f))
    s = servers[0]
    assert s.type == "stdio"
    assert s.command == "npx"
    assert s.args == ["-y", "x"]
    assert s.env == {"K": "v"}


def test_missing_file_returns_empty(tmp_path):
    assert load_mcp_config(str(tmp_path / "nope.json")) == ([], [])


def test_empty_mcpServers_returns_empty(tmp_path):
    f = _write(tmp_path, {"mcpServers": {}})
    assert load_mcp_config(f) == ([], [])


# --- 配置校验：全局错误抛 McpConfigError；单 server 字段错跳过进 errors ---

def _write(tmp_path, data):
    f = tmp_path / "mcp.json"
    f.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return str(f)


def test_invalid_json_raises(tmp_path):
    f = _write(tmp_path, "{ not valid json")
    with pytest.raises(McpConfigError, match="解析失败"):
        load_mcp_config(f)


def test_mcpServers_wrong_type_raises(tmp_path):
    f = _write(tmp_path, {"mcpServers": [{"type": "sse", "url": "u"}]})
    with pytest.raises(McpConfigError, match="mcpServers"):
        load_mcp_config(f)


def test_invalid_type_skipped_with_error(tmp_path):
    f = _write(tmp_path, {"mcpServers": {"x": {"type": "http", "url": "u"}}})
    servers, errors = load_mcp_config(f)
    assert servers == []
    assert len(errors) == 1
    assert errors[0].name == "x"
    assert "type" in errors[0].error


def test_sse_missing_url_skipped_with_error(tmp_path):
    f = _write(tmp_path, {"mcpServers": {"x": {"type": "sse"}}})
    servers, errors = load_mcp_config(f)
    assert servers == []
    assert errors[0].name == "x"
    assert "url" in errors[0].error


def test_stdio_missing_command_skipped_with_error(tmp_path):
    f = _write(tmp_path, {"mcpServers": {"x": {"type": "stdio"}}})
    _, errors = load_mcp_config(f)
    assert "command" in errors[0].error


def test_single_bad_server_does_not_kill_good_ones(tmp_path):
    """单 server 配错只跳过自身：配置正确的 server 照常解析（不再一个 typo 全体失效）。"""
    f = _write(tmp_path, {"mcpServers": {
        "good": {"type": "sse", "url": "https://example/sse"},
        "bad": {"type": "http", "url": "u"},
        "also-good": {"type": "stdio", "command": "npx"},
    }})
    servers, errors = load_mcp_config(f)
    assert [s.name for s in servers] == ["good", "also-good"]
    assert [e.name for e in errors] == ["bad"]


def test_non_object_server_config_skipped_with_error(tmp_path):
    f = _write(tmp_path, {"mcpServers": {"x": "npx -y something"}})
    _, errors = load_mcp_config(f)
    assert errors[0].name == "x"
    assert "对象" in errors[0].error


def test_null_server_config_skipped_with_error(tmp_path):
    """null 配置给出明确提示，而非误导性的「缺少 url」"""
    f = _write(tmp_path, {"mcpServers": {"x": None}})
    _, errors = load_mcp_config(f)
    assert errors[0].name == "x"
    assert "null" in errors[0].error


def test_args_env_type_validated(tmp_path):
    f = _write(tmp_path, {"mcpServers": {
        "a": {"type": "stdio", "command": "npx", "args": "npx -y x"},
        "b": {"type": "stdio", "command": "npx", "env": "K=v"},
        "c": {"type": "stdio", "command": "npx", "args": ["ok", 42]},
        "d": {"type": "sse", "url": 123},
    }})
    servers, errors = load_mcp_config(f)
    assert servers == []
    assert "args" in errors[0].error
    assert "env" in errors[1].error
    assert "args" in errors[2].error  # 元素非字符串
    assert "url" in errors[3].error   # url 非字符串
