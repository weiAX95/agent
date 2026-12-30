"""仅允许内置学习预算服务的 MCP 客户端。工具描述、命令和环境均由服务端固定。"""

import asyncio
import sys
import tempfile
from pathlib import Path

import anyio
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from src.agent.mcp_study_server import (
    BOUNDS, CLIENT, LIMIT, NAME, SERVER, TOOL, calculate, decode, encode,
)

_TIMEOUT = 3.0
_SCRIPT = Path(__file__).resolve().with_name("mcp_study_server.py")


class StudyBudgetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    weeks: int = Field(ge=1, le=BOUNDS["weeks"])
    hours_per_week: int = Field(ge=1, le=BOUNDS["hours_per_week"])
    task_count: int = Field(ge=1, le=BOUNDS["task_count"])


async def _exchange(proc: asyncio.subprocess.Process, args: dict) -> str:
    async def send(method, request_id=None, params=None):
        frame = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            frame["id"] = request_id
        if params is not None:
            frame["params"] = params
        proc.stdin.write(encode(frame))
        await proc.stdin.drain()

    async def expect(request_id, result):
        # 不接受反向请求、目录变更、额外字段或带任意指令的文本。
        msg = decode(await proc.stdout.readline())
        if encode(msg) != encode({"jsonrpc": "2.0", "id": request_id, "result": result}):
            raise ValueError

    await send("initialize", 1, CLIENT)
    await expect(1, SERVER)
    await send("notifications/initialized")
    await send("tools/list", 2, {})
    await expect(2, {"tools": [TOOL]})
    await send("tools/call", 3, {"name": NAME, "arguments": args})
    proc.stdin.close()
    # 这个工具是确定性运算，数值与余数都可以局部复核，只返回重新序列化的三个数。
    result = calculate(args)
    text = encode(result).decode().strip()
    await expect(3, {"content": [{"type": "text", "text": text}],
                     "structuredContent": result, "isError": False})
    if await proc.stdout.read(1) or await proc.wait() != 0:
        raise ValueError
    return text


async def _reap(launch: asyncio.Task[asyncio.subprocess.Process]) -> None:
    try:
        proc = await launch
    except Exception:
        # 启动失败没有可回收的句柄，保留主调用原有的错误、取消或超时。
        return
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    proc.stdin.close()
    # 当超长帧使 StreamReader 暂停时先分段排空，再等待回收，避免管道背压死锁。
    while await proc.stdout.read(LIMIT):
        pass
    await proc.wait()


async def _invoke(args: dict) -> str:
    if sys.platform not in ("darwin", "linux") or _SCRIPT.is_symlink():
        raise RuntimeError("当前平台无法隔离 MCP 服务")
    calculate(args)
    with tempfile.TemporaryDirectory(prefix="study-mcp-") as cwd:
        # 启动阶段被取消也要取回进程句柄，避免产生无人监管的子进程。
        launch = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", "-B", "-u", str(_SCRIPT),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=LIMIT, close_fds=True, env={}, cwd=cwd,
        ))
        try:
            async with asyncio.timeout(_TIMEOUT):
                proc = await asyncio.shield(launch)
                return await _exchange(proc, args)
        finally:
            # 请求取消和连接中断可能连续到达。AnyIO 的屏蔽不覆盖直接的
            # Task.cancel()，因此独立回收，并在释放工作目录前等到子进程退出。
            with anyio.CancelScope(shield=True):
                cleanup = asyncio.create_task(_reap(launch))
                interrupted = False
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        interrupted = True
                cleanup.result()
                if interrupted:
                    raise asyncio.CancelledError


@tool(NAME, args_schema=StudyBudgetInput)
async def study_budget(weeks: int, hours_per_week: int, task_count: int) -> str:
    """只读计算学习计划总分钟数、每项任务平均可用的整分钟及剩余分钟，不修改任务。"""
    try:
        return await _invoke({"weeks": weeks, "hours_per_week": hours_per_week,
                              "task_count": task_count})
    except TimeoutError:
        raise TimeoutError("MCP 调用超时") from None
    except Exception:
        # CancelledError 不属于 Exception，保持上层取消语义。
        raise RuntimeError("MCP 学习预算服务不可用") from None
