"""ESP Commander adapter: a controlled OpenOCD/GDB-backed command console.

The command names follow the OpenOCD Tcl console commands where an equivalent
exists. A small allow-list of GDB-backed commands reuses the existing debug
runner for source-level inspection. Arbitrary Tcl is deliberately not exposed.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from .esp_backend import EspError

logger = logging.getLogger(__name__)

OPENOCD_BACKED = frozenset({"halt", "resume", "step", "reset", "reg", "mdw", "mww", "bp", "rbp"})
GDB_BACKED = frozenset({"disasm", "stack", "locals"})
ALIASES = {
    "continue": "resume",
    "c": "resume",
    "backtrace": "stack",
    "bt": "stack",
    "disassemble": "disasm",
}
_PREFIXES = ("mon", "monitor")


def _example(cmd: str, desc: str) -> dict[str, str]:
    return {"cmd": cmd, "desc": desc}


COMMAND_DEFS: list[dict[str, Any]] = [
    {
        "name": "status",
        "aliases": [],
        "category": "运行控制",
        "usage": "status",
        "help": "查询当前目标状态、PC、调试原因和（如可用）debugcause。",
        "extra_help": "",
        "requires_connection": True,
        "examples": [_example("status", "查看目标运行状态")],
    },
    {
        "name": "halt",
        "aliases": [],
        "category": "运行控制",
        "usage": "halt",
        "help": "暂停目标核心（OpenOCD 原生命令）。",
        "extra_help": "",
        "requires_connection": True,
        "examples": [_example("halt", "暂停目标")],
    },
    {
        "name": "resume",
        "aliases": ["continue", "c"],
        "category": "运行控制",
        "usage": "resume",
        "help": "继续运行目标（OpenOCD 原生命令）；continue/c 为 GDB 风格别名。",
        "extra_help": "OpenOCD 原生名：resume。",
        "requires_connection": True,
        "examples": [_example("resume", "继续运行目标")],
    },
    {
        "name": "step",
        "aliases": [],
        "category": "运行控制",
        "usage": "step",
        "help": "单步执行一条指令（OpenOCD step；需目标已暂停）。",
        "extra_help": "",
        "requires_connection": True,
        "examples": [_example("step", "单步执行")],
    },
    {
        "name": "reset",
        "aliases": [],
        "category": "运行控制",
        "usage": "reset halt | reset run",
        "help": "复位目标并停在 halt 或直接 run（OpenOCD reset halt / reset run）。",
        "extra_help": "示例：monitor reset halt。",
        "requires_connection": True,
        "examples": [_example("reset halt", "复位并暂停"), _example("reset run", "复位并运行")],
    },
    {
        "name": "stop",
        "aliases": [],
        "category": "会话",
        "usage": "stop",
        "help": "关闭当前 ESP USB-JTAG 调试会话（不改变目标运行/Flash 状态）。",
        "extra_help": "适配层命令；下次命令会重新启动 OpenOCD 会话。",
        "requires_connection": True,
        "examples": [_example("stop", "关闭调试会话")],
    },
    {
        "name": "reg",
        "aliases": ["info registers", "info reg"],
        "category": "寄存器",
        "usage": "reg [name ...]",
        "help": "读取全部或指定寄存器（OpenOCD reg）；需目标已暂停。",
        "extra_help": "GDB 风格可输入 info registers 或 info reg。",
        "requires_connection": True,
        "examples": [
            _example("reg", "读取全部寄存器"),
            _example("reg pc ps", "读取 PC 与 PS"),
            _example("info registers pc", "GDB 风格读取 PC"),
        ],
    },
    {
        "name": "mdw",
        "aliases": [],
        "category": "内存",
        "usage": "mdw <addr> [count]",
        "help": "按 32 位字读取内存（OpenOCD mdw）；count 为字数，默认 1。",
        "extra_help": "需目标已暂停；ESP32-S3 常用 0x3FC8xxxx / 0x4200xxxx 地址。",
        "requires_connection": True,
        "examples": [
            _example("mdw 0x3FC88000 8", "读取 8 个 32 位字"),
        ],
    },
    {
        "name": "mww",
        "aliases": [],
        "category": "内存",
        "usage": "mww <addr> <value> [value ...]",
        "help": "按 32 位字写入内存（OpenOCD mww）；写入后回读校验。",
        "extra_help": "需目标已暂停；请确认地址可写，避免写到代码/外设寄存器。",
        "requires_connection": True,
        "examples": [
            _example("mww 0x3FC88000 0x12345678", "写入一个 32 位字"),
        ],
    },
    {
        "name": "bp",
        "aliases": [],
        "category": "断点",
        "usage": "bp [addr [length [hw]]]",
        "help": "无参数列出断点；带地址设置硬件断点（OpenOCD bp，默认 length=2、hw）。",
        "extra_help": "Xtensa 硬件断点长度支持 2 或 4 字节。",
        "requires_connection": True,
        "examples": [
            _example("bp", "列出断点"),
            _example("bp 0x42000000 2 hw", "在 0x42000000 设置 2 字节硬件断点"),
        ],
    },
    {
        "name": "rbp",
        "aliases": [],
        "category": "断点",
        "usage": "rbp <addr> | rbp all",
        "help": "删除指定地址或全部断点（OpenOCD rbp）。",
        "extra_help": "",
        "requires_connection": True,
        "examples": [
            _example("rbp 0x42000000", "删除指定断点"),
            _example("rbp all", "删除全部断点"),
        ],
    },
    {
        "name": "disasm",
        "aliases": ["disassemble"],
        "category": "反汇编",
        "usage": "disasm <addr> [length] [count]",
        "help": "GDB 反汇编指定地址（GDB-backed；需先 elf load 且目标已暂停）。",
        "extra_help": "length 默认 64 字节，count 默认 32 条指令；别名 disassemble。",
        "requires_connection": True,
        "examples": [
            _example("disasm 0x42000000", "反汇编当前函数附近"),
            _example("disasm 0x42000000 32 8", "反汇编 32 字节、最多 8 条指令"),
        ],
    },
    {
        "name": "stack",
        "aliases": ["backtrace", "bt"],
        "category": "调用栈",
        "usage": "stack [--locals]",
        "help": "GDB 调用栈回溯（GDB-backed；需先 elf load 且目标已暂停）。",
        "extra_help": "--locals 追加当前帧局部变量；别名 backtrace/bt。",
        "requires_connection": True,
        "examples": [
            _example("stack", "查看调用栈"),
            _example("stack --locals", "同时查看当前帧局部变量"),
            _example("bt", "GDB 风格别名"),
        ],
    },
    {
        "name": "locals",
        "aliases": ["info locals"],
        "category": "调用栈",
        "usage": "locals",
        "help": "读取当前函数局部变量/形参（GDB-backed；需先 elf load 且目标已暂停）。",
        "extra_help": "GDB 风格可输入 info locals。",
        "requires_connection": True,
        "examples": [_example("locals", "查看局部变量"), _example("info locals", "GDB 风格")],
    },
    {
        "name": "elf",
        "aliases": [],
        "category": "ELF",
        "usage": "elf load <path> | elf info",
        "help": "加载 ELF 符号文件或查询当前已加载 ELF。",
        "extra_help": "路径支持引号；符号用于 disasm/stack/locals。",
        "requires_connection": True,
        "examples": [
            _example("elf load \"C:\\fw\\app.elf\"", "加载 ELF"),
            _example("elf info", "查询已加载 ELF"),
        ],
    },
    {
        "name": "help",
        "aliases": [],
        "category": "帮助",
        "usage": "help [command]",
        "help": "列出 ESP Commander 命令或查看单个命令帮助。",
        "extra_help": "所有 OpenOCD 原生命令都可带 monitor/mon 前缀，例如 monitor reset halt。",
        "requires_connection": False,
        "examples": [_example("help", "查看全部命令"), _example("help reg", "查看 reg 用法")],
    },
]

_BY_NAME = {item["name"]: item for item in COMMAND_DEFS}


def _commands_copy() -> list[dict[str, Any]]:
    return copy.deepcopy(COMMAND_DEFS)


def _tokenize(command: str) -> list[str]:
    """Split a command line, supporting single/double quoted paths.

    Backslashes are kept literally (important for Windows ELF paths). Command
    separators/newlines are rejected by command validation instead of being
    passed to OpenOCD. This is a whitespace/quote splitter, not a shell.
    """
    if any(ch in command for ch in ("\n", "\r", "\x00")):
        raise EspError("命令不能包含换行或控制字符", 400)
    tokens: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in command:
        if quote:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
        elif ch in ('"', "'"):
            quote = ch
        elif ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if quote:
        raise EspError("引号未闭合", 400)
    if buf:
        tokens.append("".join(buf))
    return tokens


def _parse_uint(token: str, label: str, maximum: int = 0xFFFFFFFF) -> int:
    text = token.strip()
    try:
        if text.lower().startswith("0x"):
            value = int(text, 16)
        elif text.isdigit():
            value = int(text, 10)
        else:
            raise ValueError
    except ValueError:
        raise EspError(f"{label} 无效: {token}", 400) from None
    if value < 0 or value > maximum:
        raise EspError(f"{label} 超出范围: {token}", 400)
    return value


def _hex_addr(value: int | None) -> str:
    return f"0x{value:08X}" if isinstance(value, int) else "-"


def _format_status(data: dict[str, Any]) -> str:
    state = data.get("state", "unknown")
    pc = data.get("pc")
    parts = [f"状态: {state}", f"PC: {_hex_addr(pc) if isinstance(pc, int) else '-'}"]
    cause = data.get("debugcause")
    if isinstance(cause, int):
        parts.append(f"debugcause: 0x{cause:08X}")
    reason = data.get("debug_reason")
    if reason:
        parts.append(f"原因: {reason}")
    if data.get("recovered"):
        action = data.get("recovery_action") or "session_reset"
        parts.append(f"已自动恢复 ({action})")
    return "  ".join(parts)


def _format_status_return(result: dict[str, Any]) -> str:
    return _format_status(result if isinstance(result, dict) else {})


class EspCommanderBackend:
    """Allow-listed Commander command executor for the ESP debug session."""

    def __init__(self, jtag=None):
        self._jtag = jtag

    @property
    def jtag(self):
        if self._jtag is None:
            from .jtag_backend import jtag_backend
            self._jtag = jtag_backend
        return self._jtag

    def get_commands(self, uid: str | None = None) -> list[dict[str, Any]]:
        # The catalog is static; uid is accepted for API symmetry with ARM.
        _ = uid
        return _commands_copy()

    def execute(self, uid: str, command: str) -> dict[str, Any]:
        raw = (command or "").strip()
        if not raw:
            return {"success": False, "output": "", "error": "空命令", "command": raw}
        try:
            tokens = _tokenize(raw)
            if not tokens:
                return {"success": False, "output": "", "error": "空命令", "command": raw}
            canonical, args = self._resolve(tokens)
            output = self._dispatch(uid, canonical, args)
            return {"success": True, "output": output, "error": None, "command": raw}
        except EspError as exc:
            return {"success": False, "output": "", "error": str(exc), "command": raw}
        except Exception as exc:  # noqa: BLE001 - keep command failures in the terminal
            logger.exception("ESP Commander command failed: %s", raw)
            return {"success": False, "output": "", "error": str(exc), "command": raw}

    def _resolve(self, tokens: list[str]) -> tuple[str, list[str]]:
        first = tokens[0].lower()
        if first in _PREFIXES:
            if len(tokens) < 2:
                raise EspError("用法: monitor <openocd command> ...", 400)
            inner = tokens[1].lower()
            canonical = ALIASES.get(inner, inner)
            if canonical not in OPENOCD_BACKED:
                raise EspError(
                    f"monitor 前缀仅支持 OpenOCD 原生命令；不支持 {tokens[1]!r}", 400)
            return canonical, tokens[2:]
        if first == "info":
            if len(tokens) >= 2:
                sub = tokens[1].lower()
                if sub in ("registers", "reg"):
                    return "reg", tokens[2:]
                if sub == "locals":
                    return "locals", tokens[2:]
            raise EspError('未知命令 "info"；可用 info registers / info locals', 400)
        canonical = ALIASES.get(first, first)
        if canonical in _BY_NAME:
            return canonical, tokens[1:]
        raise EspError(f'未知命令 "{tokens[0]}"；输入 help 查看可用命令', 400)

    def _dispatch(self, uid: str, canonical: str, args: list[str]) -> str:
        handler = getattr(self, f"_cmd_{canonical}", None)
        if handler is None:
            raise EspError(f'未知命令 "{canonical}"', 400)
        return handler(uid, args)

    @staticmethod
    def _no_args(args: list[str], usage: str) -> None:
        if args:
            raise EspError(f"用法: {usage}", 400)

    @staticmethod
    def _require_args(args: list[str], min_args: int, usage: str) -> None:
        if len(args) < min_args:
            raise EspError(f"用法: {usage}", 400)

    def _cmd_status(self, uid: str, args: list[str]) -> str:
        self._no_args(args, "status")
        return _format_status_return(self.jtag.debug_status(uid))

    def _cmd_halt(self, uid: str, args: list[str]) -> str:
        self._no_args(args, "halt")
        return _format_status_return(self.jtag.debug_halt(uid))

    def _cmd_resume(self, uid: str, args: list[str]) -> str:
        self._no_args(args, "resume")
        return _format_status_return(self.jtag.debug_run(uid))

    def _cmd_step(self, uid: str, args: list[str]) -> str:
        self._no_args(args, "step")
        return _format_status_return(self.jtag.debug_step(uid, "into"))

    def _cmd_reset(self, uid: str, args: list[str]) -> str:
        if len(args) != 1 or args[0].lower() not in ("halt", "run"):
            raise EspError("用法: reset halt | reset run", 400)
        return _format_status_return(self.jtag.debug_reset(uid, args[0].lower()))

    def _cmd_stop(self, uid: str, args: list[str]) -> str:
        self._no_args(args, "stop")
        self.jtag.debug_stop(uid)
        return "调试会话已停止"

    def _cmd_reg(self, uid: str, args: list[str]) -> str:
        data = self.jtag.debug_regs(uid)
        registers = data.get("registers", []) if isinstance(data, dict) else []
        wanted = [arg.lower() for arg in args]
        by_name = {str(item.get("name", "")).lower(): item for item in registers}
        if wanted:
            missing = [name for name in wanted if name not in by_name]
            if missing:
                raise EspError(f"未知寄存器: {', '.join(missing)}", 400)
            selected = [by_name[name] for name in wanted]
        else:
            selected = registers
        if not selected:
            return "没有寄存器数据"
        width = max(len(str(item.get("name", ""))) for item in selected)
        return "\n".join(
            f"{str(item.get('name', '')):<{width}} = {_hex_addr(item.get('value') if isinstance(item.get('value'), int) else None)}"
            for item in selected
        )

    def _cmd_mdw(self, uid: str, args: list[str]) -> str:
        self._require_args(args, 1, "mdw <addr> [count]")
        if len(args) > 2:
            raise EspError("用法: mdw <addr> [count]", 400)
        address = _parse_uint(args[0], "地址")
        count = _parse_uint(args[1], "字数", maximum=1024) if len(args) == 2 else 1
        if count <= 0:
            raise EspError("字数必须大于 0", 400)
        data = self.jtag.debug_mem_read(uid, address, count * 4, 32)
        raw = bytes.fromhex(str(data.get("data_hex", ""))) if isinstance(data, dict) else b""
        if len(raw) < count * 4:
            raise EspError("内存返回长度不足", 500)
        lines = []
        for index in range(count):
            word = int.from_bytes(raw[index * 4:index * 4 + 4], "little")
            lines.append(f"{_hex_addr(address + index * 4)}: 0x{word:08X}")
        return "\n".join(lines)

    def _cmd_mww(self, uid: str, args: list[str]) -> str:
        self._require_args(args, 2, "mww <addr> <value> [value ...]")
        if len(args) > 1025:
            raise EspError("一次写入的字数过多", 400)
        address = _parse_uint(args[0], "地址")
        values = [_parse_uint(token, "写入值") for token in args[1:]]
        result = self.jtag.debug_mem_write(uid, address, 32, values)
        written = result.get("written", len(values)) if isinstance(result, dict) else len(values)
        return f"已写入 {written} 个 32 位字 @ {_hex_addr(address)}"

    def _cmd_bp(self, uid: str, args: list[str]) -> str:
        if not args:
            data = self.jtag.debug_bp_list(uid)
            breakpoints = data.get("breakpoints", []) if isinstance(data, dict) else []
            if not breakpoints:
                return "当前没有断点"
            lines = ["当前断点:"]
            for item in breakpoints:
                address = item.get("address")
                length = item.get("length")
                hardware = "hw" if item.get("hardware", True) else "sw"
                lines.append(
                    f"  {_hex_addr(address if isinstance(address, int) else None)}  "
                    f"len={length}  {hardware}"
                )
            return "\n".join(lines)
        if len(args) > 3:
            raise EspError("用法: bp [addr [length [hw]]]", 400)
        address = _parse_uint(args[0], "断点地址")
        length = _parse_uint(args[1], "断点长度", maximum=4) if len(args) >= 2 else 2
        hardware = True
        if len(args) >= 3:
            flag = args[2].lower()
            if flag in ("hw", "hardware"):
                hardware = True
            elif flag in ("sw", "software"):
                hardware = False
            else:
                raise EspError("断点类型只能是 hw 或 sw", 400)
        result = self.jtag.debug_bp_add(uid, address, length, hardware)
        actual_length = result.get("length", length) if isinstance(result, dict) else length
        kind = "hardware" if hardware else "software"
        return f"已设置 {kind} 断点 @ {_hex_addr(address)} (len={actual_length})"

    def _cmd_rbp(self, uid: str, args: list[str]) -> str:
        if len(args) != 1:
            raise EspError("用法: rbp <addr> | rbp all", 400)
        if args[0].lower() == "all":
            self.jtag.debug_bp_clear(uid)
            return "已清除全部断点"
        address = _parse_uint(args[0], "断点地址")
        self.jtag.debug_bp_remove(uid, address)
        return f"已删除断点 @ {_hex_addr(address)}"

    def _cmd_disasm(self, uid: str, args: list[str]) -> str:
        self._require_args(args, 1, "disasm <addr> [length] [count]")
        if len(args) > 3:
            raise EspError("用法: disasm <addr> [length] [count]", 400)
        address = _parse_uint(args[0], "地址")
        length = _parse_uint(args[1], "长度", maximum=4096) if len(args) >= 2 else 64
        count = _parse_uint(args[2], "指令条数", maximum=256) if len(args) >= 3 else 32
        if length <= 0 or count <= 0:
            raise EspError("反汇编长度/条数必须大于 0", 400)
        data = self.jtag.debug_disasm(uid, address, length, count)
        rows = data.get("rows", []) if isinstance(data, dict) else []
        if not rows:
            return "没有反汇编结果"
        lines = []
        for row in rows:
            row_address = row.get("address")
            address_text = _hex_addr(row_address if isinstance(row_address, int) else None)
            raw = str(row.get("bytes", "")).ljust(8)
            mnemonic = str(row.get("mnemonic", ""))
            operands = str(row.get("op_str", ""))
            lines.append(f"{address_text}: {raw} {mnemonic} {operands}".rstrip())
        return "\n".join(lines)

    def _format_variables(self, data: dict[str, Any]) -> str:
        variables = (data.get("locals") or {}).get("variables", []) if isinstance(data, dict) else []
        if not variables:
            return "没有可用的局部变量"
        lines = []
        for item in variables:
            name = item.get("name", "?")
            value = item.get("value", "")
            kind = "（形参）" if item.get("is_param") else ""
            lines.append(f"{name} = {value}{kind}")
        return "\n".join(lines)

    def _cmd_locals(self, uid: str, args: list[str]) -> str:
        self._no_args(args, "locals")
        return self._format_variables(self.jtag.debug_locals(uid))

    def _cmd_stack(self, uid: str, args: list[str]) -> str:
        with_locals = False
        if args:
            if args == ["--locals"]:
                with_locals = True
            else:
                raise EspError("用法: stack [--locals]", 400)
        data = self.jtag.debug_stack(uid, with_locals)
        frames = data.get("frames", []) if isinstance(data, dict) else []
        if not frames:
            return "没有可用的调用栈"
        lines = []
        for frame in frames:
            index = frame.get("index", "?")
            address = frame.get("address", frame.get("function_address"))
            function = frame.get("function") or "<unknown>"
            line = f"#{index} {_hex_addr(address if isinstance(address, int) else None)} in {function}"
            if frame.get("file"):
                location = f"{frame['file']}:{frame.get('line', '?')}"
                line += f" at {location}"
            lines.append(line)
        if with_locals:
            lines.append("")
            lines.append("当前帧局部变量:")
            locals_data = self.jtag.debug_locals(uid)
            lines.append(self._format_variables(locals_data))
        return "\n".join(lines)

    def _cmd_elf(self, uid: str, args: list[str]) -> str:
        self._require_args(args, 1, "elf load <path> | elf info")
        sub = args[0].lower()
        if sub == "info":
            if len(args) != 1:
                raise EspError("用法: elf info", 400)
            data = self.jtag.elf_info(uid)
            if not data.get("loaded"):
                return "未加载 ELF；使用 elf load <path> 加载符号文件"
            lines = [f"已加载 ELF: {data.get('path', '')}"]
            files = data.get("source_files") or []
            if files:
                lines.append(f"源文件: {len(files)}")
            return "\n".join(lines)
        if sub == "load":
            if len(args) < 2:
                raise EspError("用法: elf load <path>", 400)
            path = " ".join(args[1:])
            data = self.jtag.elf_load(uid, path)
            lines = [f"ELF 已加载: {data.get('path', path)}"]
            if "function_count" in data:
                lines.append(f"函数数: {data.get('function_count')}")
            return "\n".join(lines)
        raise EspError("用法: elf load <path> | elf info", 400)

    def _cmd_help(self, uid: str, args: list[str]) -> str:
        _ = uid
        if args:
            name = " ".join(args).strip().lower()
            definition = _find_command(name)
            if definition is None:
                raise EspError(f'未知命令 "{name}"', 400)
            return _format_command_help(definition)
        categories: dict[str, list[dict[str, Any]]] = {}
        for item in COMMAND_DEFS:
            categories.setdefault(item["category"], []).append(item)
        lines = ["ESP Commander 命令（OpenOCD + GDB-backed；输入 help <command> 查看详情）"]
        for category, items in categories.items():
            lines.append("")
            lines.append(f"[{category}]")
            for item in items:
                alias_text = ""
                if item["aliases"]:
                    alias_text = "  (别名: " + ", ".join(item["aliases"]) + ")"
                lines.append(f"  {item['name']}{alias_text} — {item['usage']}")
        lines.append("")
        lines.append("OpenOCD 命令支持 monitor/mon 前缀，例如: monitor reset halt")
        return "\n".join(lines)


def _find_command(name: str) -> dict[str, Any] | None:
    token = name.strip().lower()
    for item in COMMAND_DEFS:
        if token == item["name"] or token in (alias.lower() for alias in item["aliases"]):
            return item
    return None


def _format_command_help(item: dict[str, Any]) -> str:
    lines = [
        f"命令: {item['name']}",
        f"用法: {item['usage']}",
        f"说明: {item['help']}",
    ]
    if item.get("aliases"):
        lines.append("别名: " + ", ".join(item["aliases"]))
    if item.get("extra_help"):
        lines.append(f"备注: {item['extra_help']}")
    examples = item.get("examples") or []
    if examples:
        lines.append("示例:")
        for example in examples:
            lines.append(f"  {example['cmd']}  — {example.get('desc', '')}")
    return "\n".join(lines)


esp_commander_backend = EspCommanderBackend()
