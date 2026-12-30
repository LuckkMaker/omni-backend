# omni DFU Windows driver (KMDF)

`omni_dfu.sys` 是 omni 自研的 KMDF USB DFU function driver，按 VID/PID/接口绑定
`0xC251:0x0018`、`0xC251:0x001A` 与 `0xC251:0x001A&MI_02`，提供 DFU 1.1/DfuSe
单次控制传输 IOCTL。协议状态机/DfuSe 轮询在 omni-backend 的 `bus/core/usb_dfu.py`。

## 构建

需要 Visual Studio Build Tools（MSVC）+ 匹配的 Windows SDK/WDK（当前 10.0.22621.0）。
本目录的 `build.ps1` 直接调用 `cl.exe`/`link.exe` + WDK 头文件/库，不依赖 VS 的 WDK
项目工具集：

```powershell
powershell -ExecutionPolicy Bypass -File build.ps1
```

产物在 `out/`：`omni_dfu.sys`、`omni_dfu.inf`、`omni_dfu.pdb`（生成物不提交）。
`Inf2Cat` 生成 `omni_dfu.cat`：

```powershell
& 'C:\Program Files (x86)\Windows Kits\10\bin\10.0.22621.0\x86\Inf2Cat.exe' /driver:out /os:10_X64
```

## 测试签名与安装（管理员）

1. 开启测试签名并重启（Secure Boot 开启时需先关闭）：

```powershell
bcdedit /set testsigning on
```

2. 以管理员身份运行 `sign-test.ps1 -Install`：创建/信任测试证书、用 `signtool`
   签 `omni_dfu.sys` 与 `omni_dfu.cat`、`pnputil /add-driver out\omni_dfu.inf /install`。
3. 插上跑 `usbd_dfu`（`0xC251:0x0018`）或 `usbd_dfu_runtime`（`0xC251:0x001A`）的板子，
   设备管理器应显示 `omni USB DFU Device`，绑定 `omni DFU Driver`。

卸载：

```powershell
pnputil /enum-drivers
pnputil /delete-driver oemNN.inf /uninstall /force
```

## IOCTL（METHOD_BUFFERED）

| IOCTL | 输入 | 输出 |
|---|---|---|
| `OMNI_DFU_IOCTL_GET_INFO` | 无 | `OMNI_DFU_GET_INFO`（含 layout 字符串） |
| `OMNI_DFU_IOCTL_GET_STATUS` | 无 | 6 字节 GETSTATUS |
| `OMNI_DFU_IOCTL_GET_STATE` | 无 | 1 字节 |
| `OMNI_DFU_IOCTL_CLR_STATUS` | 无 | 无 |
| `OMNI_DFU_IOCTL_ABORT` | 无 | 无 |
| `OMNI_DFU_IOCTL_DETACH` | `{ULONG TimeoutMs}` | 无 |
| `OMNI_DFU_IOCTL_DNLOAD` | `{ULONG Block, ULONG Length, UCHAR Data[]}` | 无 |
| `OMNI_DFU_IOCTL_UPLOAD` | `{ULONG Block, ULONG Length}` | `{ULONG Length, UCHAR Data[]}` |

- IOCTL 编号 = `CTL_CODE(FILE_DEVICE_UNKNOWN, 0x800..0x807, METHOD_BUFFERED, FILE_ANY_ACCESS)`。
- 设备接口 GUID：`{3D1B2C4A-5E6F-4A7B-8C9D-0E1F2A3B4C5D}`。
- 驱动只做单次控制传输；`DNLOAD`/`UPLOAD` 的 `Length` 不得超过设备 `wTransferSize`（≤1024）。

## 状态

- 已编译通过（x64，WDK 10.0.22621.0，WDF 1.15）；INF 通过 Inf2Cat 可签名测试。
- 未安装/未实机验证（需要测试签名 + 重启 + 管理员安装 + F407IG 板子）。
- `usbd_dfu_runtime` 的 `MI_02` 复合接口与 DFU mode 单接口切换、`usbd_dfu` 下载/回读仍待上板验证。

## 与 ST 0483:DF11 的关系

- 本驱动 INF **不匹配** `USB\VID_0483&PID_DF11`：该设备由 STM32CubeProgrammer 的 WinUSB 驱动
  （`STM32Bootloader.inf`，GUID `{01105872-BF45-43BE-8B67-3C0F2B8CF0D9}`）绑定。
- **2026-12-23 用户决定：暂不兼容 omni host 访问 `0483:DF11`**；`usbd_dfu_mal` 只用
  STM32CubeProgrammer 验证，omni-backend 不实现 WinUSB DFU transport。以后要兼容再加。
- CubeProgrammer 的 VID/PID 输入框只是过滤条件；其驱动 INF 的 `DeviceID` 是固定的，修改 INF
  的 `DeviceID` 并重新生成/签名 `.cat` 才能绑定其他 VID/PID。
