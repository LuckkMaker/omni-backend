# OMNI 后端协议（link protocol 2；bus / esp / motor protocol 1）

本文件是 **协议唯一来源**。GUI（omni-link / omni-bus）与 CLI（omni-cli）都按这里
的约定与后端通信；`omni-cli/docs/backend-protocol.md` 只是指向本文件的一行链接，
避免两份漂移。

后端只是"能力的宿主"：调试/烧录/总线类命令的状态都在后端进程里。后端与客户端
可以独立发版（后端随 GUI 安装包分发、CLI 独立安装或作为 submodule），因此需要
显式契约来避免"命令写到一半发现后端不认"。

## 1. 服务发现

后端启动后把自己的 `{service, pid, host, port, version, protocol, executable, started_at}`
写入用户级注册表文件，客户端读取它来发现并复用**同一个**后端进程（不要另起一个去抢设备）。
若同一服务已登记、仍在健康响应且版本**高于**本进程，旧进程不得覆盖该登记表；登记表失效
（进程已退出/端口不可达/service/pid 不匹配）时才允许接管。

| 服务 | 注册表文件 | 环境变量覆盖 |
| --- | --- | --- |
| `link`（ARM 探针/烧录/RTT/调试；不再含 ESP） | `%LOCALAPPDATA%\omni-link\backend.json` | `OMNI_STATE_DIR` |
| `bus`（串口/网络/Modbus/USB） | `%LOCALAPPDATA%\omni-bus\backend.json` | `OMNI_BUS_STATE_DIR` |
| `esp`（ESP USB Serial/JTAG / esptool） | `%LOCALAPPDATA%\omni-esp\backend.json` | `OMNI_ESP_STATE_DIR` |
| `motor`（电机协议/控制/遥测/参数/诊断） | `%LOCALAPPDATA%\omni-motor\backend.json` | `OMNI_MOTOR_STATE_DIR` |

- 非 Windows：`$XDG_STATE_HOME/<service>`（默认 `~/.local/state/<service>`）。
- 文件名固定 `backend.json`；写入是原子的（临时文件 + `os.replace`）。
- 进程退出时删除登记表，且**仅当 `pid` 与自身一致才删**（避免误删后启动的新后端）。

注册表示例：

```json
{
  "service": "link",
  "pid": 17904,
  "host": "127.0.0.1",
  "port": 57123,
  "version": "1.0.0",
  "protocol": 2,
  "executable": "C:\\Program Files\\OMNI Link\\resources\\python\\omni-link-backend.exe",
  "started_at": "2026-11-17T07:19:48+00:00"
}
```

### 1.0 后端构建清单

每个服务的 PyInstaller 构建会在 exe 同目录生成：

- `backend-manifest.ini`：`[backend]` 段，字段 `schema/service/version/protocol/commit/artifact/sha256/built_at`；
  安装器按其中的 `service`、`version`、`sha256` 做分服务版本检测与降级保护，CLI 用它选择已安装的
  最高兼容版本；
- `backend-version.txt`：仅保留 `version` 文本，供旧版安装器过渡识别。

清单由后端构建脚本生成并随 exe 一起复制（GUI 的 `extraResources`），GUI 的 `-SkipBackend`
必须沿用清单，不能按当前源码重写版本。

客户端侧的端口优先级：`--backend-port` → 注册表 → 客户端自己的常驻后端记录
（`.backend_runtime.json`）→ `backend.config.json` 的开发端口 → `OMNI_BACKEND_PORT`。

### 1.1 启动握手

后端只从 `--port 0` 自动分配端口（`backend.config.json` 仅开发态可覆盖），
并在 uvicorn 绑定前向 **stdout** 打印一行：

```json
{"port": 57123}
```

日志一律走 **stderr**，保证 stdout 只有这一行握手 JSON。

## 2. 协议版本与兼容

- 后端在 `GET /api/health` 返回 `{status, pid, service, version, protocol, ws_connections}`。
- `protocol` 是整数，按服务递增：当前 `link = 2`（移除 `/api/esp/*` 的破坏性变更），
  `bus = esp = motor = 1`；只增不改语义，新增字段/接口不算破坏性变更。
- CLI 声明 `BACKEND_PROTOCOL = 2`：
  - 响应缺 `protocol`（老后端）→ 按兼容处理；
  - `protocol > BACKEND_PROTOCOL` → stderr 提示"建议升级 OMNI CLI"，不阻断；
  - 兼容窗口：CLI 至少支持最近 N 个后端协议版本，超出窗口后新命令直接报错并给出升级指引。
- 破坏性改动（删除/改变既有字段或路由语义）必须递增**对应服务**的 `protocol`，并同步
  客户端支持的协议上限与最低版本基线。

## 3. 生命周期接口

- `GET /api/health`：健康探测（客户端用它区分"没进程"与"进程僵死"）。
- `POST /api/system/shutdown`：优雅关停；后端先回响应，再触发 uvicorn 退出，
  并带看门狗（宽限期 10s）兜底强退——探针/串口清理卡死时进程也必须消失。
  各服务由 `common/omni_service.install_shutdown` 统一注册，行为一致。
- CLI `omni backend stop` 在拿不到优雅关停时按端口定位进程树强杀。

## 4. 流式数据

CLI 不订阅 WebSocket（零第三方依赖），所有流式数据都用"后端环形缓存 + seq 游标 + 轮询"：

- 后端把接收数据存进有上限的环形缓存，并维护 `oldest_seq` / `next_seq` / `dropped_chunks`。
- CLI 用 `--since <seq>` 拉取，返回 `{chunks, oldest_seq, next_seq, cursor, lost, truncated, session_reset}`；
  `lost=true` 表示请求的游标已被覆盖，`session_reset=true` 表示后端重启后 seq 重新开始。
- CLI 的 `--follow` 只是把上一次的 `cursor` 当成下一次的 `since`，间隔默认 0.2s。
- 现有实现：`omni rtt read --follow`（`link/core/rtt_backend.py::read_capture`）与
  `omni serial read --follow`（`bus/core/serial_capture.py`，另有 `POST /api/serial/read`
  同步等读：`timeout_ms` 内等首批数据，供 AT 命令式交互）；`net` 沿用同一契约。
- `POST /api/serial/clear`（bus ≥ 0.4.0）清空接收缓冲：`{connection_id}` →
  `{cleared_bytes, cleared_chunks, oldest_seq, next_seq}`。seq 不重置（避免其它客户端误判
  `session_reset`）；清空后落后游标的读端得到 `lost=true` + 空数据。

### 4.1 StreamHub WebSocket（`/ws/stream`，协议 v1 内新增）

`/ws/stream` 是独立的实时流订阅端点，**不是旧 `/ws`**。旧 `/ws` 的 JSON 事件、广播语义、旧二进制帧（`[type:1][seq:4][len:4]`）与现有生产者/前端全部保持兼容；StreamHub 只向 `/ws/stream` 上显式订阅且匹配的连接投递新帧。

#### 连接与文本控制

连接建立后服务器先发一条 JSON 文本：

```json
{"event":"stream.hello","data":{"protocol":1,"max_batch_bytes":1048576,"max_id_bytes":128,"queue_capacity_batches":128,"queue_max_bytes":4194304}}
```

- 客户端 → 服务器只支持 JSON 文本消息：`{"action":"<name>","request_id":<可选>,"...":...}`；`request_id`（建议 int/string）在对应回执中原样回显。
- 服务器控制回执统一为 `{"event":"<event>","data":{...}}`；数据批次为二进制帧（见下）。

| action | 请求字段 | 服务器响应 event | data 字段 |
|---|---|---|---|
| `stream.subscribe` | `topics`: 非空 string[] | `stream.subscribed` | `request_id`, `subscriptions`（当前订阅模式排序/去重列表） |
| `stream.unsubscribe` | `topics`: 非空 string[] | `stream.unsubscribed` | `request_id`, `subscriptions` |
| `stream.stats` | 无 | `stream.stats` | `request_id`, `queued_batches`, `queued_bytes`, `dropped_batches`, `dropped_bytes`, `subscriptions`, `queue_capacity_batches`, `queue_max_bytes` |
| `stream.ping` | 无 | `stream.pong` | `timestamp`（ISO 本地时间字符串，同旧 `/ws` 风格） |
| 未知 action | — | `stream.error` | `request_id`, `code`, `message` |

- 订阅 topic 为 `"<session>/<channel>"`，恰好一个 `/`；两段分别为非空字面量或单独的 `*` 通配符。`*/*` 表示全部；`serial:COM3/*` 表示该 session 所有 channel；`*/raw` 表示所有 session 的 raw。不支持部分通配符/多个 `/`。
- `topics` 必须是非空列表；`stream.subscribe` 对当前集合做并集去重，`stream.unsubscribe` 移除给定模式（不存在则静默忽略）；非法 topics 整批拒绝且不改变现有订阅。
- 错误码：`invalid-json`（非法 JSON/非对象；`request_id` 为 `null`）、`invalid-action`（action 缺失/非字符串/未知）、`invalid-topics`（列表/模式非法）。收到错误后连接保持可用。
- 初始无订阅（必须显式订阅）；订阅/退订/查询统计可随时进行；断开后服务器的连接状态、队列、订阅和 writer 全部清理。

#### 二进制 DATA 批次帧

固定 28 字节 **little-endian** 头 + UTF-8 session + UTF-8 channel + payload，无对齐填充：

| 偏移 | 大小 | 字段 | 值/范围 |
|---:|---:|---|---|
| 0 | 4 | magic | ASCII `OMS1` |
| 4 | 1 | version | `1`（不等于 1 客户端应跳过/报协议版本不兼容） |
| 5 | 1 | frame_type | `1` = DATA 批次；其它值保留，客户端忽略未知类型 |
| 6 | 2 | flags | v1 保留，必须为 `0`；客户端忽略未知位 |
| 8 | 4 | seq | 每个 `(session, channel)` 独立、从 1 单调递增的 u32（回绕到 1） |
| 12 | 8 | timestamp_ns | 批次采集时间，Unix epoch 纳秒（u64）；生产者可显式传入或由 hub 用发布时间 |
| 20 | 2 | session_len | UTF-8 session 字节数（1..128） |
| 22 | 2 | channel_len | UTF-8 channel 字节数（1..128） |
| 24 | 4 | payload_len | payload 字节数（0..1048576） |
| 28 | session_len | session | UTF-8，不含 `/`、`*` |
| … | channel_len | channel | UTF-8，不含 `/`、`*` |
| … | payload_len | payload | 原始二进制批次（由上层解码器解释） |

Python 打包/解包格式：`struct.Struct("<4sBBHIQHHI")`，`size=28`。`payload_len` 必须等于剩余字节数；超限（payload>1 MiB、ID>128B、非法字符）由 `publish` 拒绝且不分配 seq。

#### 有界队列、背压与丢弃计数

- 每个订阅连接有独立 writer 与有界队列：默认上限 **128 个编码帧** 或 **4 MiB 编码帧字节**（含 28B 头、ID、payload）。`stream.stats.queued_batches/queued_bytes` 为当前深度。
- 新帧到达时若加入将超过任一边界：循环丢弃队列中最旧的帧直到新帧能容纳，再追加新帧（**丢最旧、保留最新**）；每丢一帧 `dropped_batches += 1`、`dropped_bytes += 该编码帧长度`。两计数是该连接生命周期累计，不因订阅变化/队列排空重置。
- 数据帧由该连接的 writer 顺序发送；控制文本经同一 socket 发送锁串行回执，不进入数据队列、不会被丢弃。`publish` 不在 socket 上等待；慢连接只触发自己的队列丢弃，不阻塞其它连接。
- 客户端可通过 `seq` 缺口与 `stream.stats.dropped_*` 判断/统计丢批；本版不主动推送 `stream.dropped` 控制事件。
- 本步不提供 ring buffer/cursor/持久化/录制；这些由后续流消费者/录制步骤实现，旧 `/ws` 仍由 EventManager 单独维护。

## 5. 错误约定

- HTTP 4xx/5xx 的 `detail` 直接展示给用户，命令退出码 1。
- 端口可连但 HTTP 超时 → "后端僵死/被硬件操作阻塞"，引导 `omni backend stop`。
- 端口无监听 → 引导 `omni backend start` 或 `--managed`（仅一次性命令可用）。

### 5.1 探针被占用（409）

`POST /api/probes/{uid}/connect` 发现探针被占用时返回 409，响应体在 `detail`
（字符串，仍可直接展示）之外附带结构化字段：

| 字段 | 说明 |
| --- | --- |
| `code` | `probe_busy`（另一个 OMNI 后端占用）/ `probe_external_busy`（Keil/Ozone/J-Link 等外部工具） |
| `owner` | `{pid, port, version, responsive, busy, activity}`，仅 `probe_busy` 时存在 |
| `takeover_available` | 是否可通过 `takeover: true` 强制接管；外部工具为 `false` |

- 占用者空闲（`busy=false`）→ 后端自动断开并重连，客户端无需处理。
- 占用者正在操作（`busy=true`）或已僵死（`responsive=false`）→ 客户端确认后
  带 `{"takeover": true}` 重试；后端会断开对端，僵死进程则终止其进程树。
- `GET /api/probes/states` 的每项附带 `busy` / `activity`，供占用判定使用。

## 6. 版本与发布

- 每个服务独立打 tag：`link-v1.0.0`、`bus-v0.x`、`esp-v0.x`、`motor-v0.x`；同一仓库一套 CI。
- GUI 安装包按 submodule commit 固定后端版本，与 CLI 版本解耦。

## 7. 服务的边界

| 能力 | link | bus | esp | motor |
| --- | --- | --- | --- | --- |
| ARM 探针枚举 / 烧录 / 擦除 / 校验 | ✅ | ❌ | ❌ | ❌ |
| 目标芯片 / CMSIS-Pack / 自定义 FLM | ✅ | ❌ | ❌ | ❌ |
| Commander / RTT / Monitor / ELF / RTOS / Zone | ✅ | ❌ | ❌ | ❌ |
| 通用串口 / 网络（TCP/UDP/TFTP） / Modbus | ❌ | ✅ | ❌ | ❌ |
| USB 抓包分析 / 描述符 / HID / CDC / WinUSB / DFU | ❌ | ✅ | ❌ | ❌ |
| ESP USB Serial/JTAG 通道与 esptool 烧录/校验/擦除/回读/复位 | ❌ | ❌ | ✅ | ❌ |
| 电机帧协议 / 参数 / 控制 / 遥测 / 标定 / 诊断 / 日志 | ❌ | ❌ | ❌ | ✅ |
| `/api/health`、`/api/system/shutdown` | ✅ | ✅ | ✅ | ✅ |
| `/api/system/info` | ✅ | ✅ | ✅ | ❌ |

四个服务**互不 import**，只共享 `common/`（登记表、health 载荷、优雅关停、COM 租约）。
`link` 自 **1.0.0 / protocol 2** 起不再提供 `/api/esp/*`、不再枚举 ESP 探针通道；
ESP 操作由 `esp` 服务的同名 `/api/esp/*` 路由提供。

## 8. USB 扩展路由（protocol 1 内新增）

只增不改，不触及既有抓包路由；CLI 的 `omni usb` 与后续 GUI 共用。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/usb/environment` | USBPcap 安装 / 权限 / root hub |
| GET | `/api/usb/capture/status` | 捕获或离线解析状态（含 `progress`） |
| POST | `/api/usb/capture/start` | `{device_id, usbpcap_path?, snaplen?, bufferlen?, devices?}` |
| POST | `/api/usb/capture/stop`、`/save`、`/open` | 停止 / 导出 / 离线解析 |
| GET | `/api/usb/transfers` | 传输列表；响应含 `oldestId` / `nextId` / `buffered`，支持 `after_id` 增量 |
| GET | `/api/usb/transfers/{id}` | 单条详情（SETUP / hex / 解码树） |
| GET | `/api/usb/devices` | 抓包重建的设备描述符树 |
| GET | `/api/usb/desc/templates`、`/templates/{name}` | 描述符模板 |
| POST | `/api/usb/desc/parse` | `{hex}` 或 `{dataB64}` → 自动识别（Setup/设备/配置/字符串/BOS/限定符） |
| POST | `/api/usb/desc/validate` | `{document}` → `{ok, errors[], warnings[]}` |
| POST | `/api/usb/desc/build` | `{document}` → `{device, configurations[], strings[], bos, validation}` |
| POST | `/api/usb/desc/from-capture` | `{path, bus?, device?}` → 每设备一份文档 |
| GET | `/api/usb/test/schema` | 用例格式示例 |
| POST | `/api/usb/test/run` | `{case|path, junit?, stopOnFailure?}` → 步骤级报告 |

用例支持两类步骤：离线 pcap 断言（`transfers/transfer/device/errors/descriptor`）
与真机动作（`open/control/write/read/echo/close`，`device.channel=winusb|hid|cdc`）。
样例见 `docs/examples/usb/*.json`，格式定义见 `bus/core/usb_test.py::case_schema`。
| POST | `/api/serial/break` | `{connection_id, duration_ms}` → 发送 BREAK（CDC `SEND_BREAK` 等价） |
| GET | `/api/usb/hid/devices` | HID 设备枚举（VID/PID/产品名/报告长度） |
| POST | `/api/usb/hid/open` | `{id, vid, pid, serial?, path?, timeout_ms?}` |
| GET | `/api/usb/hid/status` | 会话状态 |
| POST | `/api/usb/hid/close` | `{id}` |
| POST | `/api/usb/hid/read` | `{id, length?, timeout_ms?}` → 一条 Input 报告 |
| POST | `/api/usb/hid/write` | `{id, hex|dataB64, report_id?, timeout_ms?}` |
| POST | `/api/usb/hid/feature/get`、`/feature/set` | Feature 报告读写 |
| GET | `/api/usb/winusb/devices` | 枚举绑定 WinUSB 的接口（可选 `guid=` 覆盖） |
| GET | `/api/usb/winusb/all-devices` | 枚举系统 USB 设备；Windows hub IOCTL 可用时附加 `hubIndex`、`captureAddresses`、`usbBus`、`usbDeviceAddress`、`addressSource=hub_ioctl`，无需启动抓包 |
| POST | `/api/usb/winusb/open` | `{id, path?|vid?/pid?, interface?, timeout_ms?, guids?}` |
| GET | `/api/usb/winusb/status`、POST `/close` | 会话状态 / 关闭 |
| POST | `/api/usb/winusb/control` | `{id, request_type, request, value, index, length, hex?}` |
| POST | `/api/usb/winusb/transfer` | `{id, pipe, direction: in|out, length?, hex?}` |
| POST | `/api/usb/winusb/pipe` | `{id, pipe, action: abort|flush|reset}` |
| POST | `/api/usb/winusb/echo` | `{id, out_pipe, in_pipe, size, count, pipeline, pattern, seed}` |
| GET | `/api/usb/dfu/devices` | 枚举 omni DFU WinUSB 设备（`0xC251:0x0018/0x001A/0x001E`） |
| POST | `/api/usb/dfu/open` | `{id, path?, vid?, pid?, interface?, timeout_ms?}`；`interface` 省略时自动选择 DFU 接口 |
| POST | `/api/usb/dfu/close`、GET `/api/usb/dfu/status` | 关闭会话 / 查询 `info`（protocol、transferSize、layout）与 `status`（GETSTATUS） |
| POST | `/api/usb/dfu/detach` | `{id, timeout_ms?}`：发送 DETACH 并关闭会话，runtime 随后重新枚举为 DFU 模式 |
| POST | `/api/usb/dfu/download` | `{id, address, dataB64, erase?}`：DfuSe 擦除/写入二进制 |
| POST | `/api/usb/dfu/upload` | `{id, address, length}` → `{length, dataB64}` |
| POST | `/api/usb/dfu/leave` | `{id}`：零长度 DNLOAD manifest；非 tolerant 设备随后复位 |

USB 相关错误码（响应 `code` 字段，`success=false`）：

`usbpcap_not_found`、`not_elevated`、`capture_already_running`、`device_busy`、
`invalid_bufferlen`、`invalid_devices`、`desc_parse_failed`、`document_invalid`、
`template_not_found`、`input_too_large`、`pcap_not_found`、`pcap_open_failed`、
`pcap_parse_error`、`case_missing`、`case_invalid`、`case_not_found`、
`case_too_large`、`case_read_failed`、`hid_unavailable`、`hid_not_found`、
`hid_busy`、`hid_read_failed`、`hid_write_failed`、`hid_feature_failed`、
`hid_invalid`、`winusb_unavailable`、`winusb_not_found`、`winusb_open_failed`、
`winusb_transfer_failed`、`winusb_invalid`、`dfu_not_found`、`dfu_not_open`、`dfu_invalid`、
`dfu_descriptor_error`、`dfu_short_response`、`dfu_status_error`、`dfu_timeout`。

## 9. RTOS 扩展路由（protocol 1 内新增）

只读接口，目标必须已暂停且已加载 ELF；返回规范化的任务/线程快照，供 CLI 与 GUI 共用。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/probes/{uid}/zone/rtos?rtos=auto&stack=0` | 自动检测或指定 `freertos`/`rtx5`/`threadx`/`zephyr`/`argon`；`stack=1` 时附带 FreeRTOS 任务栈剩余 |

响应字段：

- `detected` / `rtos.id` / `rtos.name` / `halted` / `scheduler_running`
- `stack_supported`：当前 RTOS 是否支持栈剩余扫描（仅 FreeRTOS 为 true）
- `count` / `tasks[]`：`id`、`name`、`state`、`state_kind`、`state_id`、`priority`、
  `current`、`sp`、`description`、`kind`、`stack`
- `stack`：`{"free_bytes": int, "truncated": bool, "source": "fill-0xA5"}`；
  从 TCB 的 `pxStack` 向上扫描 0xA5 填充，`free_bytes` 为高水位剩余栈；未请求或不支持时为 `null`
- `state_kind`：`running` / `ready` / `blocked` / `suspended` / `terminated` / `handler` / `unknown`

## 10. ESP USB-JTAG 调试补充（esp 0.4.0，protocol 1）

`esp` 0.4.0 在既有 `/api/esp/{uid}/debug/*` 路由上新增字段/行为支持，不改变路由路径，
protocol 仍为 1：

- `GET /api/esp/{uid}/debug/status`（以及 run/halt/reset 等返回的状态对象）在目标 halted 时
  附带 `debugcause`（整数，如 `0x20` 表示 Xtensa `DEBUGCAUSE.DI`）和 `debug_reason`
  （OpenOCD 的原因字符串，如 `debug-request`/`breakpoint`）；目标 running 时为 `null`。
- `POST /api/esp/{uid}/debug/run` 在 resume 后最多等待约 0.5 s：若目标又 halted 且
  `debugcause` 含 DI 位，则判定为陈旧调试状态并复位恢复（会话内 reset halt → 补齐/保留
  启用断点 → resume；仍异常则新 OpenOCD 一次性 reset halt → 重开会话并重下断点 → resume）。
  恢复响应带 `recovered: true`、`recovery_reason: "stale-debugcause-di"`、
  `recovery_action: "session_reset"` 或 `"openocd_reset"`；恢复后可能命中原有硬件断点而
  `state=halted`。只读/暂停类命令不触发自动复位。
- `POST /api/esp/{uid}/debug/reset {"mode":"run"}` 也用 reset halt → 断点保留/补齐 → resume，
  避免 OpenOCD reset 清掉断点；`mode:"halt"` 复位后同样补齐被清掉的启用断点。
- `DELETE /api/esp/{uid}/debug/session` 语义不变（幂等，优雅关闭会话并释放目标租约）；

## 11. ESP Commander 适配层（esp 0.5.0，protocol 1）

`esp` 0.5.0 为现有 `/commander` 页面新增只增不改的 Commander 路由（protocol 仍为 1）：

- `GET /api/esp/commander/commands`（未连接时目录）
- `GET /api/esp/{uid}/commander/commands`
  - 返回 `{commands: CommandInfo[]}`，结构与 link 的 `/api/probes/{uid}/commander/commands` 相同。
  - 命令以 OpenOCD 原生命令为 canonical（`halt`/`resume`/`step`/`reset`/`reg`/`mdw`/`mww`/`bp`/`rbp`），适配层提供 `status`/`stop`/`help`，GDB-backed 扩展为 `disasm`/`stack`/`locals`/`elf load|info`；`monitor`/`mon` 前缀和语义等价的 GDB 别名见目录 `aliases`。
- `POST /api/esp/{uid}/commander/exec`
  - 请求 `{command: string}`；返回 `{success, output, error, command}`（与 link Commander 结果结构相同）。
  - 命令级错误以 HTTP 200 + `success:false` 返回并保留后端错误原文；仅允许服务端注册表/白名单命令，不开放任意 OpenOCD Tcl 透传。
- 对应调试能力通过 `GET /api/esp/channels` 的 `usb-jtag` transport capabilities 暴露（新增 `debug.step`/`debug.bp`/`debug.elf`/`debug.source`/`debug.stack`/`debug.locals`/`debug.disasm`/`debug.functions`/`debug.callgraph`/`debug.eval`）；无硬件时仅目录路由可用，`exec` 的连接/租约错误按原 debug API 语义返回。
  CLI `omni debug stop [--run]` 消费该接口，默认不改变目标当前状态。

## 12. ESP 断点配置快照（esp 0.5.1，protocol 1）

`esp` 0.5.1 在现有 `GET /api/esp/{uid}/debug/bp` 响应上只增字段，路由与 `breakpoints`（OpenOCD 当前活动断点）保持兼容，`PROTOCOL_VERSION` 仍为 1：

- 新增 `configured_breakpoints`：按地址返回后端保存的断点配置，每项至少包含 `address`、`length`、`hardware`、`enabled`、`active`（当前是否在 OpenOCD 活动列表中）；通过源码行添加的断点附带 `source: {file, line}`。
- 已禁用的断点仍保留在 `configured_breakpoints`（`enabled:false`、`active:false`），重新启用或重启会话后由后端重下；`breakpoints` 字段不包含它们，旧 Commander/CLI 调用方无需修改。
- `POST /api/esp/{uid}/debug/bp` 的源码行形式（`file`/`line`）会把 `source` 保存到配置表；按地址添加的断点 `source` 为空。
