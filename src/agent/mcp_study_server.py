"""内置单次 stdio MCP 服务。只接收三个整数，不导入业务代码或第三方插件。"""

import json
import sys

PROTOCOL = "2025-06-18"
NAME = "mcp_study_budget"
LIMIT = 4096
BOUNDS = {"weeks": 52, "hours_per_week": 80, "task_count": 500}
TOOL = {
    "name": NAME,
    "description": "按周数、每周小时数和任务数平均分配学习时间。",
    "inputSchema": {
        "type": "object",
        "properties": {k: {"type": "integer", "minimum": 1, "maximum": v}
                       for k, v in BOUNDS.items()},
        "required": list(BOUNDS),
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}
CLIENT = {"protocolVersion": PROTOCOL, "capabilities": {},
          "clientInfo": {"name": "agent", "version": "1"}}
SERVER = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
          "serverInfo": {"name": "study-budget", "version": "1"}}


def calculate(args: dict) -> dict:
    """服务端独立校验，不依赖模型、LangChain 或上游已经完成的检查。"""
    if (type(args) is not dict or args.keys() != BOUNDS.keys()
            or any(type(args[k]) is not int or not 1 <= args[k] <= v
                   for k, v in BOUNDS.items())):
        raise ValueError("无效的学习时间参数")
    total = args["weeks"] * args["hours_per_week"] * 60
    each, rest = divmod(total, args["task_count"])
    return {"total_minutes": total, "minutes_per_task": each, "remaining_minutes": rest}


def encode(value: dict) -> bytes:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    if len(raw) > LIMIT:
        raise ValueError("MCP 报文过长")
    return raw


def decode(raw: bytes) -> dict:
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("重复字段")
        return result

    if len(raw) > LIMIT or not raw.endswith(b"\n"):
        raise ValueError("无效的 MCP 帧")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError("无效的 MCP 报文")
    return obj


def _linux_policy(ffi):
    """使用系统 libseccomp。默认拒绝，只放行已加载 Python 运行时及管道所需调用。"""
    lib = ffi.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ffi.c_uint32]
    lib.seccomp_init.restype = ffi.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ffi.c_char_p]
    lib.seccomp_rule_add.argtypes = [ffi.c_void_p, ffi.c_uint32, ffi.c_int, ffi.c_uint]
    lib.seccomp_load.argtypes = [ffi.c_void_p]
    lib.seccomp_release.argtypes = [ffi.c_void_p]
    ctx = lib.seccomp_init(0)  # SCMP_ACT_KILL_THREAD；初始化时只有一个线程。
    if not ctx:
        raise RuntimeError
    try:
        for name in (b"read", b"write", b"close", b"exit", b"exit_group", b"futex",
                     b"brk", b"mmap", b"munmap", b"mremap", b"madvise", b"mprotect",
                     b"clock_gettime", b"rt_sigaction", b"rt_sigreturn", b"rt_sigprocmask",
                     b"sigaltstack", b"getpid", b"gettid"):
            nr = lib.seccomp_syscall_resolve_name(name)
            if nr < 0 or lib.seccomp_rule_add(ctx, 0x7FFF0000, nr, 0):  # SCMP_ACT_ALLOW
                raise RuntimeError
        if lib.seccomp_load(ctx):
            raise RuntimeError
    finally:
        lib.seccomp_release(ctx)


def _lock_down() -> None:
    """在读取任何报文之前收紧进程权限。缺失平台隔离能力时退出，禁止降级运行。"""
    import ctypes
    import resource

    def cap(which, amount):
        soft, hard = resource.getrlimit(which)
        limit = min(x for x in (soft, hard, amount) if x != resource.RLIM_INFINITY)
        resource.setrlimit(which, (limit, limit))

    cap(resource.RLIMIT_CPU, 2)
    cap(resource.RLIMIT_CORE, 0)
    cap(resource.RLIMIT_FSIZE, 0)
    cap(resource.RLIMIT_NPROC, 0)
    if sys.platform == "linux":
        cap(resource.RLIMIT_AS, 128 * 1024 * 1024)
        _linux_policy(ctypes)
    elif sys.platform == "darwin":
        init = ctypes.CDLL("/usr/lib/libsandbox.dylib").sandbox_init
        init.argtypes = [ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p)]
        if init(b"(version 1)(deny default)", 0, None):
            raise RuntimeError
        # macOS 出站、监听由内核沙箱拦截，但未连接套接字仍可能创建。
        # 进程只保留标准输入、输出和错误，锁定描述符上限作为第二道约束。
        cap(resource.RLIMIT_NOFILE, 3)
    else:
        raise RuntimeError


def _receive(method: str, request_id: int | None, params: dict | None) -> dict:
    msg = decode(sys.stdin.buffer.readline(LIMIT + 1))
    expected = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        expected["id"] = request_id
    if params is not None:
        expected["params"] = params
    # JSON 编码后比较，避免 True == 1、1.0 == 1 等类型混淆。
    if encode(msg) != encode(expected):
        raise ValueError
    return msg


def _reply(request_id: int, result: dict) -> None:
    sys.stdout.buffer.write(encode({"jsonrpc": "2.0", "id": request_id, "result": result}))
    sys.stdout.buffer.flush()


def main() -> None:
    _lock_down()
    _receive("initialize", 1, CLIENT)
    _reply(1, SERVER)
    _receive("notifications/initialized", None, None)
    _receive("tools/list", 2, {})
    _reply(2, {"tools": [TOOL]})
    call = decode(sys.stdin.buffer.readline(LIMIT + 1))
    args = call["params"]["arguments"]
    if encode(call) != encode({"jsonrpc": "2.0", "method": "tools/call", "id": 3,
                                "params": {"name": NAME, "arguments": args}}):
        raise ValueError
    result = calculate(args)
    _reply(3, {"content": [{"type": "text", "text": encode(result).decode().strip()}],
               "structuredContent": result, "isError": False})


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # 不向调用方泄漏输入、进程环境、文件路径和异常栈。
        sys.exit(1)
