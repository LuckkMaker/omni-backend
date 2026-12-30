# AGENTS.md — OMNI Backend

本仓库是 OMNI 平台的**后端唯一源码仓库**：一个仓库承载四个彼此独立的 FastAPI 服务，
供 Electron GUI（`omni-link` / `omni-bus` / `omni-link-esp` / `omni-motor`）与
`omni-cli` 通过本地 HTTP（及各自需要的 WebSocket）调用。README 面向使用者，本文件
写给在这个仓库里改代码的 agent。

- 用户文档：`README.md`
- 协议唯一来源：`docs/protocol.md`
- 后端迁出/拆分历史：`docs/migration.md`（历史资料，可能已落后于当前代码）
- 增量重构方法：`.agents/skills/incremental-refactor-coaching/SKILL.md`
- Git 流程：`.agents/skills/git-workflow/SKILL.md`（`main` 只接受 PR；新工作从最新 `main` 创建 feature 分支，`dev` 已废弃）

## 1. 四个服务与不可破坏的边界

| 服务 | 目录 | 职责 | 当前版本 / protocol | 状态目录（环境变量 → 默认目录） |
|---|---|---|---|---|
| `link` | `link/` | ARM 探针枚举 / 烧录 / RTT / Monitor / Commander / pyOCD 调试 | `1.1.0` / `2` | `OMNI_STATE_DIR` → `omni-link` |
| `bus` | `bus/` | 串口 / 网络（TCP/UDP/TFTP）/ Modbus / USB 抓包与分析 | `0.7.1` / `1` | `OMNI_BUS_STATE_DIR` → `omni-bus` |
| `esp` | `esp/` | ESP32-S3 USB Serial/JTAG 通道、esptool 烧录/校验/擦除/回读/复位 | `0.1.1` / `1` | `OMNI_ESP_STATE_DIR` → `omni-esp` |
| `motor` | `motor/` | 电机协议 / 控制 / 遥测 / 参数 / 标定 / 诊断 / 日志 | 见 `motor/` 源码 | `OMNI_MOTOR_STATE_DIR` → `omni-motor` |

规则：

- 四个服务**永远独立进程、互不 import**，只允许共享 `common/`（`omni_service.py` 的登记表/
  health/优雅关停，`com_lease.py` 的跨服务 COM 租约）。不要把某服务逻辑 import 到另一个服务。
- `link` 只做 ARM 调试，**不再包含 ESP 路由、ESP 探针合并、esptool 或 pyserial 依赖**；
  ESP 只由 `esp` 服务提供同名 `/api/esp/*` 路由（`link` 自 1.0.0/protocol 2 起已移除）。
- `esp` 烧录/校验/擦除/回读/复位与 `bus` 串口必须经过 `common/com_lease.py` 的 COM 租约；
  owner/service/operation 语义不能绕过。esptool 仍由用户环境或 `OMNI_ESPTOOL` 提供，不强行捆绑。
- 每个服务的 `server.py`：
  - 启动后 stdout 第一行（且只有这一行协议数据）输出 `{"port": N}`，日志走 stderr；
  - 写用户级登记表 `<状态目录>/backend.json`（字段 `service/pid/host/port/version/protocol/started_at`）；
  - 提供 `/api/health`、`/api/system/shutdown`；`link`/`bus`/`esp` 还提供 `/api/system/info`；
  - 支持 `--host`、`--port`（`0` = 自动分配）、`--log-level`；在任意 cwd 启动。
- 共享 COM 租约目录默认 `%LOCALAPPDATA%/omni-com`，测试可用 `OMNI_COM_LEASE_DIR` 隔离；
  数据目录用 `OMNI_DATA_DIR`（测试/自检不要把状态写进源码目录或真实用户目录）。

## 2. 后端、CLI 与 GUI 的分布方式

```text
omni-backend（本仓，四服务源码）── git submodule vendor/omni-backend ──▶ GUI 应用仓库
   ├─ link  → omni-link（ARM GUI）          ── build.ps1 ──▶ resources/python/omni-link-backend.exe
   ├─ bus   → omni-bus（总线 GUI）          ── build.ps1 ──▶ resources/python/omni-bus-backend.exe
   ├─ esp   → omni-link-esp（ESP GUI）      ── build.ps1 ──▶ resources/python/esp/omni-esp-backend.exe
   │            └─ bus 也随 omni-link-esp 打包到 resources/python/bus/omni-bus-backend.exe
   └─ motor → omni-motor（电机 GUI）        ── build.ps1 ──▶ resources/python/omni-motor-backend.exe

omni-cli（独立仓库 omni-cli）── 不嵌入本仓、不打包进本仓产物
   ├─ 安装形态：wheel / 源码 `python -m omni_cli` / 独立 exe + NSIS 安装包
   ├─ GUI 安装器可按各自 build.ps1 内嵌 CLI 独立安装包作为可选组件
   └─ CLI 通过 HTTP 调本仓服务；安装版/源码版按服务登记表发现端口
```

- 每个服务的 PyInstaller 构建入口：`python -B scripts/build.py --service <link|bus|esp|motor>`
  （`--service all` 构建全部），默认产物：
  - `dist/link/omni-link-backend/omni-link-backend.exe`
  - `dist/bus/omni-bus-backend/omni-bus-backend.exe`
  - `dist/esp/omni-esp-backend/omni-esp-backend.exe`
  - `dist/motor/omni-motor-backend/omni-motor-backend.exe`
  各 `build.py` 也支持 `--out` 供 GUI 的 `build.ps1` 输出到 `python/dist/<service>`。
- GUI 安装包以 git submodule commit 固定后端；`omni-link`/`omni-bus` 把 exe 放在
  `resources/python/` 根，`omni-motor` 也放在 `resources/python/`，`omni-link-esp` 放在
  `resources/python/esp` 与 `resources/python/bus`。改安装目标/文件名必须同步对应 GUI 的
  `package.json` extraResources、`electron/main.ts`、`build.ps1` 与 `build/installer.nsh`。
- `omni-cli` 是独立仓库（`core/` + `domains/` + `local/`），可执行文件/安装包由它自己的
  `build.ps1`/`scripts/` 构建；本仓只通过协议文档与它协作。`omni-link`/`omni-bus`/
  `omni-link-esp` 通过 `vendor/omni-cli` 子模块构建并内嵌 CLI 安装包；`omni-motor` 当前只打包
  后端，CLI 仍独立安装。不要把 CLI 代码复制进本仓或 GUI。
- 后端版本与 CLI 版本解耦：每个服务独立 tag（`link-vX.Y.Z`/`bus-vX.Y.Z`/`esp-vX.Y.Z`/`motor-vX.Y.Z`）。
  GUI 子模块指针更新前必须先把本仓改动提交，不能在指针后留未提交改动。

## 3. 开发方式

要求 Python 3.12（以仓库当前锁定/脚本为准），所有 Python 调用一律使用 `python -B`，避免写
`__pycache__`。

```powershell
# 安装依赖（按需安装要开发的服务）
.venv\Scripts\pip.exe install -r link\requirements.txt
.venv\Scripts\pip.exe install -r bus\requirements.txt
.venv\Scripts\pip.exe install -r esp\requirements.txt
.venv\Scripts\pip.exe install -r motor\requirements.txt

# 源码启动（任意 cwd；--port 0 自动分配；开发端口配置在各 <service>/backend.config.json）
python -B link\server.py --port 0
python -B bus\server.py --port 0
python -B esp\server.py --port 0
python -B motor\server.py --port 0
$env:OMNI_MOTOR_TRANSPORT = "fake"; python -B motor\server.py --port 0  # 电机无硬件模拟

# 契约自检（起真进程：stdout 握手 → health → 登记表 → shutdown → 清理，临时 state）
python -B scripts\selfcheck.py --service link
python -B scripts\selfcheck.py --service bus
python -B scripts\selfcheck.py --service esp
python -B scripts\selfcheck.py --service motor

# 服务测试
python -B -m unittest discover -s tests -v        # 公共契约（四服务启动自检等）
python -B -m pytest esp\tests -q                  # ESP 通道/esptool mock 单测
python -B -m pytest motor\tests -q                # 电机协议/fake REST/WS 集成测试
python -B -m pytest link\tests -q                 # 注意 3 个既有 collection error 文件见基线
python -B -m pytest bus\tests -q

# 打包（默认本机解释器；--clean 可选；构建后自动跑 <exe> --help 自检）
python -B scripts\build.py --service esp
python -B scripts\build.py --service link
python -B scripts\build.py --service all --clean
```

- 改动范围尽量落在对应服务目录与 `common/`；不要修改其他服务以绕过边界问题。
- API 路由/字段变化必须同步 `docs/protocol.md`；破坏性删除/改语义还要递增对应服务的
  `PROTOCOL_VERSION` 与 `BACKEND_VERSION`，并通知/同步 `omni-cli` 的 `BACKEND_PROTOCOL`、
  `BACKEND_MIN_VERSION` 及文档。当前 `link` 已是 protocol 2，其余服务为 protocol 1；CLI 需兼容旧 protocol。
- 不要提交生成物/缓存：`dist/`、`__pycache__/`、`.pytest_cache/`、`.venv/`、临时日志/截图。
- 只在用户明确要求时提交；提交前检查 `git status` 与 diff，不能混入无关改动。Conventional Commits
  风格（如 `fix(esp): ...` / `refactor(backend): ...`），中文描述聚焦原因。

## 4. 计划、评审与增量重构

- 大改/跨服务迁移/协议破坏性变更先读并遵循 `.agents/skills/incremental-refactor-coaching/SKILL.md`：
  先取证和写可独立验证的 step plan，再逐步实施、回填实测与评审；不要在同一个台阶里混合
  服务拆分、协议改动、GUI 集成和安装器改动。
- 仅当实现/验证确实完成才写“完成”；无硬件/无安装包环境时明确标“未验证/待验收”，
  fake/mock 只能证明逻辑，不能写成真机/安装通过。
- 记录可写入对应服务 README/changelog、`docs/protocol.md` 或用户指定的计划文档；跨仓库
  决策与实测同步到 `omni-embedded/debug_plan/records.md`（若当前任务以该仓计划为入口）。
