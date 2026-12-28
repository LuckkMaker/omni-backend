"""Thin Xtensa GDB batch bridge for ESP32-S3 source-level debug commands."""

from __future__ import annotations

import glob
import os
import re
import shlex
import shutil
import subprocess

try:
    from common import bundled_tools
except ImportError:
    bundled_tools = None


class GdbError(RuntimeError):
    def __init__(self, message: str, status_code: int = 500):
        super().__init__(message)
        self.status_code = status_code


def _split(text: str) -> list[str]:
    if os.name == "nt":
        parts = shlex.split(text, posix=False)
        return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] == '"' else p for p in parts]
    return shlex.split(text)


def resolve_gdb() -> list[str]:
    override = os.environ.get("OMNI_GDB", "").strip()
    if override:
        cmd = _split(override)
        exe = cmd[0]
        if os.path.isfile(exe) or shutil.which(exe):
            return cmd
    if bundled_tools:
        bundled = (bundled_tools.bundled_tool("gdb", "xtensa-esp32s3-elf-gdb.exe")
                   or bundled_tools.bundled_tool("gdb", "bin", "xtensa-esp32s3-elf-gdb.exe"))
        if bundled:
            return [bundled]
    idf = os.environ.get("IDF_TOOLS_PATH", "")
    if idf:
        patterns = (
            os.path.join(idf, "tools", "xtensa-esp-elf-gdb", "*", "xtensa-esp-elf-gdb",
                         "bin", "xtensa-esp32s3-elf-gdb.exe"),
            os.path.join(idf, "tools", "xtensa-esp-elf-gdb", "*", "xtensa-esp-elf-gdb",
                         "bin", "xtensa-esp32s3-elf-gdb"),
        )
        found = []
        for pattern in patterns:
            found.extend(glob.glob(pattern))
        if found:
            return [sorted(set(found), reverse=True)[0]]
    which = shutil.which("xtensa-esp32s3-elf-gdb")
    if which:
        return [which]
    raise GdbError(
        "未找到 xtensa-esp32s3-elf-gdb：设置 OMNI_GDB 或 IDF_TOOLS_PATH（需包含 tools/xtensa-esp-elf-gdb）",
        503,
    )


def run_batch(gdb_port: int, elf: str, commands: list[str], *, timeout: int = 20,
              runner=subprocess.run, gdb_provider=resolve_gdb) -> str:
    if not elf or not os.path.isfile(elf):
        raise GdbError("ESP 源码级调试需要先执行 `omni debug elf load <elf>`", 409)
    try:
        gdb = gdb_provider()
    except GdbError:
        raise
    args = [*gdb, "-batch", "-ex", "set pagination off", "-ex", "set confirm off",
            "-ex", f"target extended-remote 127.0.0.1:{int(gdb_port)}"]
    for command in commands:
        args.extend(["-ex", command])
    args.append(elf)
    if runner is subprocess.run:
        # subprocess.run's timeout can block on Windows if GDB spawned
        # helpers; use a Popen and kill the whole tree on timeout.
        try:
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace")
        except OSError as exc:
            raise GdbError(f"无法启动 GDB: {exc}", 503) from None
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=5)
                except Exception:  # noqa: BLE001
                    pass
            proc.kill()
            try:
                proc.communicate(timeout=3)
            except Exception:  # noqa: BLE001
                pass
            raise GdbError("GDB 命令超时", 504) from None
        from types import SimpleNamespace
        result = SimpleNamespace(returncode=proc.returncode, stdout=stdout, stderr=stderr)
    else:
        try:
            result = runner(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            raise GdbError("GDB 命令超时", 504) from None
        except OSError as exc:
            raise GdbError(f"无法启动 GDB: {exc}", 503) from None
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    if result.returncode != 0:
        tail = output.strip()[-500:]
        raise GdbError(f"GDB 失败（exit={result.returncode}）: {tail}", 500)
    return result.stdout or ""


def parse_backtrace(text: str) -> list[dict]:
    frames = []
    for line in text.splitlines():
        match = re.match(
            r"^#(\d+)\s+(?:0x([0-9a-fA-F]+)\s+)?(?:in\s+)?([^\s(]+)?\s*(?:\([^)]*\))?"
            r"(?:\s+at\s+(.+?):(\d+))?\s*$", line.strip())
        if not match:
            continue
        index, addr, func, file_name, line_no = match.groups()
        frames.append({
            "index": int(index),
            "address": int(addr, 16) if addr else None,
            "function": func or "<unknown>",
            "function_address": int(addr, 16) if addr else None,
            "file": file_name or "",
            "line": int(line_no) if line_no else None,
        })
    return frames


def parse_variables(text: str) -> list[dict]:
    variables = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("No ") or line.startswith("All "):
            continue
        if "=" in line:
            name, value = line.split("=", 1)
            name = name.strip()
            value = value.strip()
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
                variables.append({"name": name, "type": "", "value": value})
    return variables


def parse_disassemble(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        match = re.match(r"^\s*(0x[0-9a-fA-F]+)\s*(?:<[^>]*>)?:\s*(.*)$", line)
        if not match:
            continue
        address = int(match.group(1), 16)
        rest = match.group(2).strip()
        raw_bytes = ""
        # GDB's /r output prefixes raw bytes (either "0x36 0x00 ..." or bare hex).
        byte_match = re.match(r"^((?:\s*0x[0-9a-fA-F]{2})+\s+|(?:[0-9a-fA-F]{2}){2,}\s+)(.*)$", rest)
        if byte_match:
            raw_bytes = byte_match.group(1).strip()
            rest = byte_match.group(2).strip()
        parts = rest.split(None, 1)
        mnemonic = parts[0] if parts else ""
        op_str = parts[1].strip() if len(parts) > 1 else ""
        rows.append({"address": address, "bytes": raw_bytes, "mnemonic": mnemonic, "op_str": op_str})
    return rows


def parse_info_line(text: str) -> int | None:
    match = re.search(r"starts at address\s+0x([0-9a-fA-F]+)", text)
    return int(match.group(1), 16) if match else None


def parse_line_info(text: str) -> dict | None:
    """Parse GDB `info line` output (file/line; function when shown)."""
    match = re.search(r'Line\s+(\d+)\s+of\s+"([^"]+)"', text)
    if not match:
        return None
    line_no, file_name = match.groups()
    func = ""
    fm = re.search(r"(?:starts|is)\s+at\s+address\s+0x[0-9a-fA-F]+\s+<([^>+]+)", text)
    if fm:
        func = fm.group(1)
    return {"file": file_name, "line": int(line_no), "function": func}


def parse_info_sources(text: str) -> list[str]:
    files = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.endswith(":") or line.startswith("Source files"):
            continue
        for part in line.split(", "):
            candidate = part.strip()
            if re.match(r"^[A-Za-z]:[\\/]", candidate) or candidate.startswith("/"):
                if candidate not in files:
                    files.append(candidate)
    return files


def parse_functions(text: str) -> list[dict]:
    funcs = []
    for raw in text.splitlines():
        match = re.match(r"^\s*(0x[0-9a-fA-F]+)\s+([^\s].*)$", raw)
        if not match:
            continue
        addr, name = match.groups()
        name = name.split("(")[0].strip()
        name = re.sub(r"^in\s+", "", name)
        funcs.append({"name": name, "address": int(addr, 16), "size": None,
                      "file": "", "line": None})
    return funcs


def parse_call_targets(text: str) -> list[dict]:
    callees = []
    seen = set()
    for line in text.splitlines():
        match = re.search(r"\bcall\d*\s+0x([0-9a-fA-F]+)\s+<([^>+]+)(?:\+\d+)?>", line)
        if not match:
            continue
        addr = int(match.group(1), 16)
        name = match.group(2).strip()
        if addr in seen:
            continue
        seen.add(addr)
        callees.append({"name": name, "address": addr, "size": None})
    return callees
