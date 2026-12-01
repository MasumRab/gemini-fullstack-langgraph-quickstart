import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.tools import StructuredTool

from agent.nodes import _exec_single_tool, _resolve_tool_result


async def _afetch(query: str) -> str:
    return f"async:{query}"


async def _mcp_fetch(**kwargs) -> str:
    return f"mcp:{kwargs.get('query')}"


@pytest.fixture()
def async_tool() -> StructuredTool:
    """The ``func=<async def>`` shape: ``invoke()`` returns a coroutine.

    This is *not* how ``load_mcp_tools()`` builds tools; it is the older shape
    that ``_resolve_tool_result`` unwraps. Kept so that path stays covered.
    """
    return StructuredTool.from_function(
        func=_afetch, name="afetch", description="Fetch something asynchronously."
    )


@pytest.fixture()
def mcp_style_tool() -> StructuredTool:
    """The shape ``load_mcp_tools()`` actually returns: ``coroutine=``, no ``func``."""
    return StructuredTool(
        name="mcp_echo",
        description="Echo through an MCP session.",
        args_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        coroutine=_mcp_fetch,
    )


class _LoopThread:
    """Run an event loop in a background thread, the way ``lifespan`` owns one."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._ready.set()
        self.loop.run_forever()

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)
        self.loop.close()


@pytest.fixture()
def owner_loop():
    thread = _LoopThread()
    try:
        yield thread.loop
    finally:
        thread.close()


def test_invoke_returns_an_unawaited_coroutine(async_tool):
    """Pin the LangChain behaviour the legacy unwrap depends on."""
    raw = async_tool.invoke({"query": "x"})
    assert hasattr(raw, "__await__")

    # Close it so the test does not leak a "never awaited" warning.
    raw.close()


def test_mcp_style_tool_has_no_sync_path(mcp_style_tool):
    """Pin the shape that made the pooled tools fail: no ``func``, so ``invoke`` raises."""
    assert mcp_style_tool.func is None
    with pytest.raises(NotImplementedError, match="does not support sync invocation"):
        mcp_style_tool.invoke({"query": "x"})


def test_resolve_awaits_the_coroutine(async_tool):
    raw = async_tool.invoke({"query": "x"})
    assert _resolve_tool_result(raw) == "async:x"


def test_resolve_passes_non_awaitables_through():
    assert _resolve_tool_result(["a", "b"]) == ["a", "b"]
    assert _resolve_tool_result("plain") == "plain"


def test_exec_single_tool_awaits_mcp_tools(async_tool):
    """End to end: the model gets the tool's result, not ``<coroutine object>``."""
    out = _exec_single_tool(
        {"name": "afetch", "args": {"query": "x"}}, {"afetch": async_tool}
    )
    assert out == "\nResult from afetch:\nasync:x\n"
    assert "coroutine object" not in out


def test_exec_single_tool_runs_mcp_style_tool_on_its_owner_loop(
    mcp_style_tool, owner_loop
):
    """The pooled-tool path: the call is driven on the loop that owns the session.

    ``_exec_single_tool`` runs on a worker thread, so this test calls it from the
    main thread with no running loop and points the tool at a loop in another
    thread — the same topology as ``lifespan`` plus a ``ThreadPoolExecutor``.
    """
    setattr(mcp_style_tool, "_mcp_owner_loop", owner_loop)

    out = _exec_single_tool(
        {"name": "mcp_echo", "args": {"query": "hi"}}, {"mcp_echo": mcp_style_tool}
    )

    assert out == "\nResult from mcp_echo:\nmcp:hi\n"
    assert "sync invocation" not in out


def test_exec_single_tool_falls_back_when_no_loop_is_recorded(mcp_style_tool):
    """A tool built outside the pool still resolves instead of hanging."""
    assert not hasattr(mcp_style_tool, "_mcp_owner_loop")

    out = _exec_single_tool(
        {"name": "mcp_echo", "args": {"query": "hi"}}, {"mcp_echo": mcp_style_tool}
    )

    assert out == "\nResult from mcp_echo:\nmcp:hi\n"


def test_exec_single_tool_reports_an_mcp_style_failure(owner_loop):
    tool = StructuredTool(
        name="mcp_bad",
        description="Fails.",
        args_schema={"type": "object", "properties": {}},
        coroutine=AsyncMock(side_effect=RuntimeError("boom")),
    )
    setattr(tool, "_mcp_owner_loop", owner_loop)

    out = _exec_single_tool({"name": "mcp_bad", "args": {}}, {"mcp_bad": tool})

    assert "Error executing mcp_bad: boom" in out


def test_exec_single_tool_still_runs_sync_tools():
    tool = MagicMock()
    tool.invoke.return_value = "sync-ok"
    out = _exec_single_tool({"name": "t", "args": {}}, {"t": tool})
    assert out == "\nResult from t:\nsync-ok\n"


def test_exec_single_tool_reports_an_async_failure():
    tool = MagicMock()
    tool.invoke = MagicMock(return_value=AsyncMock(side_effect=RuntimeError("boom"))())
    out = _exec_single_tool({"name": "t", "args": {}}, {"t": tool})
    assert "Error executing t: boom" in out


def test_exec_single_tool_ignores_an_unknown_tool(async_tool):
    assert _exec_single_tool({"name": "nope", "args": {}}, {"afetch": async_tool}) == ""
