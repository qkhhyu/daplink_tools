# DAPLink Tools

基于 PySide6 和 pyOCD 的 CMSIS-DAP / DAPLink 桌面工具，也可通过 pyOCD 的 J-Link 驱动使用 J-Link。当前实现烧录、擦除、内存读写和目标控制；默认目标为 nRF54L15。RTT 已实现后端、命令行和桌面终端页；变量观察（按 ELF 变量或地址周期读取、曲线和记录）、诊断（故障快照分析、按 SVD 查看外设寄存器）、串口终端、自动验证（烧录→复位→等待 RTT 或串口输出→报告）、GDB 服务和 OpenOCD 后端已实现，目前只在模拟模式下验证；其中 pyOCD 的 GDB 服务已在 nRF54L15 实机上验证连接、断点、单步和停止。J-Link 支持目前只经过模拟和适配测试，尚未实机验证。

## 便携版

`dist\DAPLinkTools.exe` 是打包好的单个程序（约 52 MB），复制到另一台 Windows 10/11 电脑就能运行，不需要安装 Python；已包含 pyOCD 和 OpenOCD。只有使用 J-Link 探针时需要另装 SEGGER J-Link 软件包，没装时探针列表会提示。生成方法：

```powershell
.\.venv\Scripts\python.exe -m pip install -e .[package]   # 只需一次
.\.venv\Scripts\python.exe scripts\build_exe.py          # 加 --folder 生成启动更快的文件夹版和 zip
```

在另一台电脑上打不开或缺功能时，运行 `DAPLinkTools.exe --self-check`，查看程序旁的 `self-check.json`。详见[便携版打包](docs/packaging.md)。

## 启动桌面工具

已建立本地 `.venv`。在当前电脑上双击 `run_gui.bat` 即可启动；首次换电脑时先运行 `setup_dev.bat`，需要 Python 3.10 或更高版本。

```powershell
# 使用真实探针（CMSIS-DAP，装有 SEGGER 软件包时也包括 J-Link）；启动时仅枚举，第一次烧录、读写或点击连接时才打开目标
.\run_gui.bat

# 模拟模式：不访问硬件，可以验证完整烧录、读写、擦除流程；默认模拟 CMSIS-DAP 与 J-Link 各一台
.\run_gui.bat --demo

# 模拟其它探针情况：missing_sdk（J-Link 软件库缺失）、jlink_busy、duplicate_serial、no_probes
.\run_gui.bat --demo --demo-scenario missing_sdk

# 加载项目预设，不自动连接或执行操作
.\run_gui.bat --profile examples\nrf54l15.json
```

手动安装和启动：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --timeout 180 -e ".[dev]"
.\.venv\Scripts\python.exe -m daplink_tools
```

如果官方源下载超时，可以由安装者选择镜像地址；仓库不修改全局 pip 源。当前 Windows Python 3.10 开发环境的版本快照见 `requirements-dev.lock`，可先用 `pip install -r requirements-dev.lock` 安装，再用 `pip install --no-deps -e .` 安装本项目。

## 当前桌面功能

- 日常烧录：选好固件后按 F5（或点“烧录”），工具自动查找探针、连接、擦写、逐字节读回校验，再按选项复位运行；普通烧录不弹二次确认。结果直接显示在烧录按钮上方。
- 固件：HEX / BIN / ELF / AXF / OUT。可拖到窗口任意位置、Ctrl+O 选择，或从最近使用（最多 8 个）中点选。选中后在后台解析，显示大小、地址段、SHA256 和各段在芯片内存中的位置。BIN 基地址必须明确填写；ELF 使用物理加载地址，忽略 BSS，只接受 32 位小端 ELF。
- 分区：固件所在目录或往上三层目录里有 nRF Connect SDK 构建生成的 `partitions.yml`（如 `build/merged.hex` 旁边的 `build/partitions.yml`）时，写入位置图按分区类型着色：引导程序、应用、安全固件（TF-M）、升级槽、数据存储各一种颜色，实色是这次写入的部分，浅色是分区中不写入的部分。下方的分区表列出每个分区的地址、大小、写入量和占分区的比例，可以一眼看出烧录会不会碰到升级槽和存储区。固件单独拷出来、旁边没有 `partitions.yml` 时，按镜像里的 MCUboot 镜像头区分应用和它前面的引导程序；同一目录下属于别的固件的 `partitions.yml` 不会被误用。
- 多镜像：一次选择或拖入多个文件（最多 16 个），或用“添加镜像”追加，例如 bootloader + 应用 + 设置数据。列表中每个 BIN 单独填写写入地址；写入位置图按镜像着色（有分区信息时按分区类型着色，哪个镜像写在哪里见分区表）。任意两个镜像地址重叠时标红并写明是哪两个文件，不能烧录。F5 一次擦写全部镜像，共用的擦除块只擦一次，烧录后逐镜像读回校验。项目配置保存全部镜像。
- 重新编译：监视选中的文件；构建产物更新后自动重新解析并标记“文件已更新”。烧录成功后标记“已于 HH:MM:SS 烧录”。烧录时总是重新读取文件，并以准备阶段的数据快照写入。
- 地址检查：落在 Flash 之外或配置区（如 UICR）的地址段，预览时就标红说明，烧录时拒绝。内存布局按目标记住，未连接时也能预览。
- 探针与连接：同时枚举 CMSIS-DAP 和 J-Link，列表写明类型；按“后端 + 探针类型 + 完整序列号”选择，不同类型序列号相同也不会混淆，同一类型序列号重复则拒绝连接。没有安装 J-Link 软件包时，列表末尾说明原因，CMSIS-DAP 照常可用。J-Link 不由本工具给目标供电，不弹 SEGGER 的选择窗口。目标可搜索输入，也可显式加载 CMSIS-Pack。SWD 时钟 100 kHz 至 20 MHz，默认 10 MHz（与原 BAT 一致）；设备页显示的是请求值，探针报告实际值时另外标出。连接模式、复位方式和 Pack 在连接栏的设置弹窗中；更改须先断开。

- 内存：Flash / RAM 按地址读取，按区域快速跳转，HEX 与 ASCII 表格（`FF`、`00` 淡化，悬停显示地址和 16/32 位值；再次读取同一段地址时，变化的字节标红），复制、完整 BIN 导出；按地址写 HEX 字节或 BIN 文件并读回校验。单次读取或镜像有效数据最大 16 MiB，表格最多预览前 64 KiB。
- 擦除：按地址范围擦除（输入时实时显示对齐后的实际擦除块）和整片擦除，完成后读回查空。按地址写入和擦除都先列出实际范围，确认后才执行。
- 备份与恢复：勾选 Flash 区域（默认整片可擦除 Flash）或添加地址范围，加备注后读取并保存为数据文件与描述文件（`.backup.json`，记录目标、探针、读取状态和各段 SHA256），默认放在工具根目录下的 `backups`。数据格式可选 Intel HEX（默认，一个文件，自带地址）或 BIN（每段一个原始文件，多段时文件名带起始地址）。“读取时暂停 CPU”默认勾选，读完恢复运行。配置区（如 UICR）可以备份和比对，恢复时不写入。备份列表显示格式和完整性；选中后先完整校验，数据被改动过的备份不能恢复。恢复可按段选择，经确认后擦写并逐字节读回，“完成后复位运行”默认勾选；备份来自其它目标时确认框醒目提示。
- 比对：A、B 两侧各选固件文件、备份或芯片（只能一侧是芯片）。列出不同字节数、差异区（合并间隔可调）、只有一侧有数据的范围，以及左右十六进制对照；可按地址跳转，导出制表符分隔的文本报告。文件之间的比对在本进程完成，不占用探针。“仅校验”失败时，结果上的“查看差异”直接打开比对。
- 设备：目标信息、内存布局；复位运行、复位并暂停、暂停、继续运行。
- RTT 终端：开始采集时若未连接，以附加方式连接（不复位、不暂停目标）；自动扫描 RAM、指定控制块地址或用 ELF `_SEGGER_RTT` 符号定位。多通道标签、主机接收时间、过滤（Ctrl+F）、暂停显示、HEX 视图；按文本或 HEX 发送到下行通道，换行符可选，↑ ↓ 调出最近发送，目标缓冲区满时自动续写且可取消。开始采集即写日志文件（可读 `.log` 和原始 `.jsonl`，分卷，默认在工具根目录下的 `rtt`），标题行“保存日志”决定保留还是在下次开始时删除，采集中和停止后都能切换；“⋯”菜单导出完整日志（合并各卷），或复制、导出当前视图。采集在后台持续，切换页面不中断；在 RTT 页按 F5 烧录会留在本页，直接看到新固件的启动日志；前台操作失败时采集保持暂停，由用户恢复。
- 变量观察：加载 ELF（可直接使用烧录页的固件或 RTT 页的 ELF，也可拖到变量页），按名字搜索全局和静态变量，或输入表达式（如 `g_state.sensors[0].raw`、`文件名::变量`）；不用 ELF 时按地址和类型添加。结构体展开为成员。最多 64 项、合计 4 KiB，周期 10 ms–60 s；未连接时以附加方式连接，不复位、不暂停目标。表格显示当前值（可切换十六进制）、类型、地址和来源；勾选的数值项画随时间的曲线（最多 8 条），数组可看最新一次采样的波形。目标运行中读取时各项不是同一时刻的值，界面会注明。“记录”把每个采样写入 CSV（Excel 可直接打开）和描述文件，默认在工具根目录下的 `watch`。在变量页按 F5 烧录后采样暂停：ELF 没变时直接继续，重新编译过则按新地址重新解析后开始。
- 串口终端：终端页标题行在“RTT / 串口”之间切换，两者各自在后台接收。端口列表标出当前探针的虚拟串口（USB 序列号相同）；文本或 HEX 收发、编码与分行方式、DTR / RTS、断开后自动重新打开；日志文件与 RTT 相同（默认在工具根目录下的 `serial`）。串口不占用 SWD 会话，烧录时照常收发。模拟模式提供 `SIM-UART0`，输出跟随模拟目标。
- 自动验证：烧录页标题行切换到“自动验证”，编辑流程（烧录、复位、等待输出、观察输出、发送、延时；等待条件为包含或正则，带超时和失败条件），F5 运行；逐步显示状态，结束后给出结果、失败原因和 JSON 报告（默认在工具根目录下的 `reports`），失败时保存故障快照，可在诊断页打开。流程只有固定的步骤和字段，没有脚本或外部命令。流程保存在项目配置中，也可导出为流程文件，用命令行 `daplink-flow` 运行。
- GDB 服务：设备页“调试服务”在当前连接上开启 GDB 远程端口（默认 3333，只允许本机），供 arm-none-eabi-gdb 或 VS Code Cortex-Debug（external）连接，可复制 GDB 命令和 `launch.json` 片段。运行期间由 GDB 独占目标，烧录、读写、RTT 和变量采样暂不可用。用法见 [GDB 调试](#gdb-调试)。
- OpenOCD 后端：连接设置中把后端改为 OpenOCD（只支持 CMSIS-DAP），在本机设置中填写 OpenOCD 程序、接口和目标配置。读写内存、RTT、变量、诊断和 GDB 服务可用；目标配置有覆盖 Flash 的 flash bank 时才能烧录和擦除，否则界面说明原因。设备页另有 OpenOCD 控制台。OpenOCD 进程随工作进程结束。
- 诊断：“读取快照”暂停 CPU 几十毫秒，读取内核寄存器、故障寄存器、栈和 PC 附近的代码后恢复运行（可选读取后保持暂停）；未连接时以附加方式连接，不复位、不暂停目标，故障现场不会被破坏。报告给出故障原因（逐位解释 CFSR、HFSR 等）、出错位置和指令、异常栈帧，以及按 ELF 的 CFI 得到的调用链，每一帧都能展开依据；没有 CFI 或栈不够时停止并说明原因，不猜测。ELF 与变量页、RTT 页共用。快照可以保存（默认在工具根目录下的 `snapshots`）并在没有硬件时打开，也可以导出文本报告。外设部分按 SVD 列出外设和寄存器，字段带枚举名；nRF54L15 使用 pyOCD 自带的 SVD，其它目标选择 SVD 文件。“读取”不暂停 CPU，只写和读后清除等有副作用的寄存器不自动读取。
- 辅助：浅色 / 深色 / 跟随系统主题；底部日志（Ctrl+L，有错误时显示计数）；JSON 项目配置；关闭时保存窗口和上次参数；工作进程重启；在安全边界取消。快捷键 Ctrl+1…9 切换页面，Ctrl+Enter 在烧录页开始烧录。

记住的探针（类型和完整序列号）不在时，自动操作会停止，不会选择另一台探针或另一种类型继续烧录、写入或擦除。请重新连接原探针并刷新，或在列表中明确选择其它设备。旧版本保存的设置和项目配置没有探针类型，按 CMSIS-DAP 处理。烧录结果根据后端实际返回的状态显示；校验通过但目标仍暂停、锁死或状态未知时，会提示运行状态需要确认。

界面设置保存在 `%LOCALAPPDATA%\DAPLinkTools\DAPLinkTools\settings.local.json`，模拟模式单独保存。项目配置只包含连接、操作、RTT 采集参数、变量观察项（ELF、周期、观察项）、诊断设置（ELF、SVD、快照选项）、串口设置和自动验证流程，不含窗口状态和本机路径（如 OpenOCD 程序位置），可以放进固件仓库给同事使用。

路径不写死：项目配置中的文件（固件、ELF、SVD、CMSIS-Pack、流程中的文件）按相对项目配置文件所在目录保存，项目目录整体移动或换一台电脑后仍能找到；在另一个盘上的文件仍保存绝对路径。日志、备份、记录、快照和报告使用默认目录时不写路径，总是当前工具根目录下的默认目录；工具根目录内的其它位置按相对路径保存。以前保存的绝对路径照常读取。详见[界面设计](docs/ui-design.md#路径的保存方式)。

桌面工具显式关闭 `auto_unlock`。受保护目标会报错，不会自动整片擦除。

使用 pyOCD 内置的 nRF54L15 或 nRF54LM20A 目标时，整片擦除仅清空主 RRAM（包括其中的 settings），按地址擦除会清空预览中列出的完整 4 KiB 页。两者都会先复位并暂停目标，跳过空白页，向其余页写入 `0xFF`，最后逐字节查空并保持暂停。两种操作均不写入 UICR、SICR，也不执行解锁。

Flash 写入默认保留涉及擦除块中未覆盖的数据，仍会使用目标 RAM 执行烧写算法。失败、掉电或取消后不能保证原数据完整。普通擦除和按地址写入完成后目标保持暂停。普通读取不主动暂停，运行中读取的数据可能随固件变化。

模拟模式数据仅在当前后端进程内保留，重启后端即清空。nRF54L15 已通过 CMSIS-DAP 实测主 RRAM 备份、测试字写入、普通整片擦除和断开重连后的全量查空。Recover 仅做了模拟测试和实机标识读取，尚未在锁定芯片上验收。完整固件烧录、恢复备份、比对、多镜像烧录、变量观察、诊断、串口、自动验证、经 GDB 的 `load` 和 OpenOCD 后端仍需单独实机验收。

### Recover 恢复解锁

**此操作不可撤销。** 它会清空固件和 settings，还可能清除 UICR、SICR 等配置。先备份能读取的数据。主 RRAM 备份不含配置区。如果芯片启用了[擦除保护](https://docs.nordicsemi.com/r/bundle/ps_nrf54l15/page/ctrl-ap.html-ctrlap_unlocking?contentId=ZbdFnH8pwgerTeclB3rhMQ)，Recover 可能无法执行。

1. 停止 RTT、变量观察和 GDB。选择 pyOCD、CMSIS-DAP 探针和内置目标 `nrf54l` 或 `nrf54lm20a`，不要加载外部 Pack。普通连接失败时可直接进行下一步。
2. 打开「擦除 → Recover 解锁…」，核对探针完整序列号、所接芯片和 SWD 时钟。确认要永久清空时，输入大写 `RECOVER` 并点击「执行 Recover」。
3. 等待 CTRL-AP 擦除、复位和主 RRAM 查空完成。期间无法取消，请保持供电和探针连接。操作结束后工具会断开连接，可重新连接并烧录。查空结果仅覆盖主 RRAM。

## GDB 调试

工具在已打开的连接上提供 GDB 远程端口，调试器连这个端口调试目标，不另开程序占用探针。可以用命令行 `arm-none-eabi-gdb`，也可以用 VS Code 的 Cortex-Debug 扩展做源码级调试。下面以 pyOCD 后端和 nRF54L15 为例。

### 准备

- 工具链：[Arm GNU Toolchain](https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads)，`arm-none-eabi-gdb` 需 9 及以上版本（已用 14.3 验证）。把它的 `bin` 目录加入 PATH，或在 VS Code 配置中指定（见下文）。
- 固件的 ELF：必须和板子上正在运行的固件是同一次编译的产物，否则源码行、变量和断点都对不上。Zephyr / nRF Connect SDK 工程的 ELF 在构建目录中：用 sysbuild 时为 `build/<应用名>/zephyr/zephyr.elf`，否则为 `build/zephyr/zephyr.elf`。HEX、BIN 没有符号，只能看寄存器、内存和汇编。

### 启动 GDB 服务

1. 用 pyOCD 后端连接目标。
2. 打开设备页（Ctrl+6）的“调试服务”。端口默认 3333，“只允许本机连接”默认勾选，保持即可。
3. 点“启动 GDB 服务”，状态变为“监听中”。如果 RTT 采集或变量采样正在进行，会先确认停止它们。

服务运行期间由 GDB 独占目标：烧录、读写内存、运行控制、RTT 采集和变量采样都不可用，连接栏显示 GDB 标记。调试器连上时目标暂停，状态变为“GDB 已连接”；最后一个调试器断开后目标恢复运行，服务继续监听，可以再次连接。用完点“停止 GDB 服务”（还有调试器连着时会先确认），调试器的连接随即关闭，目标交还工具。

### 命令行 GDB

在 PowerShell 或 cmd 中运行（在 Git Bash 中按 Ctrl+C 可能直接结束 GDB）：

```powershell
arm-none-eabi-gdb build\zephyr\zephyr.elf -ex "target extended-remote localhost:3333"
```

“调试服务”中的“复制”按钮复制的就是 `target extended-remote localhost:3333`。常用命令：

| 命令 | 作用 |
| --- | --- |
| `bt`、`info registers` | 调用栈、寄存器 |
| `p 变量名`、`x/16wx 0x20000000` | 变量、内存 |
| `break 函数名`、`break main.c:120` | 设断点 |
| `continue`；Ctrl+C | 继续运行；暂停 |
| `next`、`step`、`finish` | 单步跳过、单步进入、运行到当前函数返回 |
| `detach`，再 `quit` | 结束调试，目标继续运行 |

### VS Code（Cortex-Debug）

Cortex-Debug 以 `external` 方式连接工具的 GDB 服务，探针仍由工具持有。不要使用 `servertype` 为 `pyocd`、`openocd` 或 `jlink` 的配置：那样 Cortex-Debug 会自己再启动一个 GDB 服务器，与工具争用探针。

**第一次使用时配置**

1. 在 VS Code 扩展中安装 Cortex-Debug（`marus25.cortex-debug`）。外设寄存器、内存等面板会作为依赖一起安装。
2. 用 VS Code 打开固件工程目录，打开 `.vscode/launch.json`；没有就新建，可直接使用下面的完整示例。
3. 在工具的“调试服务”中点“复制 Cortex-Debug 配置”，把复制的配置项粘贴到 `configurations` 数组中。`executable` 取烧录页的 ELF；烧录页是 HEX 等文件时取终端页（RTT）的 ELF；都没有时是默认路径，需要手动改。
4. 确认 `executable` 指向正在运行的固件的 ELF；sysbuild 工程一般要改为 `${workspaceFolder}/build/<应用名>/zephyr/zephyr.elf`。路径用 `/` 分隔。

```json
{
  "version": "0.2.0",
  "configurations": [
    {
      "name": "DAPLink Tools (GDB)",
      "type": "cortex-debug",
      "request": "attach",
      "servertype": "external",
      "gdbTarget": "localhost:3333",
      "executable": "${workspaceFolder}/build/zephyr/zephyr.elf",
      "cwd": "${workspaceFolder}"
    }
  ]
}
```

按需在配置项中添加：

- `"armToolchainPath"`：工具链不在 PATH 中时，填它的 `bin` 目录，如 `"C:/Program Files (x86)/Arm GNU Toolchain arm-none-eabi/14.3 rel1/bin"`。Cortex-Debug 从这里找 GDB、`objdump` 和 `nm`。也可以在 VS Code 用户设置中填 `cortex-debug.armToolchainPath`，对所有工程生效。
- `"svdFile"`：让 XPERIPHERALS 面板按 SVD 显示外设寄存器。nRF54L15 的 SVD 在 nRF Connect SDK 中：v3.2 为 `<SDK>/modules/hal/nordic/nrfx/bsp/stable/mdk/nrf54l15_application.svd`，v2.9、v3.0 为 `<SDK>/modules/hal/nordic/nrfx/mdk/nrf54l15_application.svd`。
- 在工具中改了端口时，`gdbTarget` 跟着改。

**开始调试**

1. 在工具中启动 GDB 服务。
2. 在 VS Code 的“运行和调试”视图（Ctrl+Shift+D）中选择“DAPLink Tools (GDB)”，按 F5。
3. 连上后目标停在当前位置：编辑器跳到对应的源码行，“调用堆栈”面板显示停在哪个函数，工具中的状态变为“GDB 已连接”。这是附加方式，不复位、不烧录。
4. 在行号左侧单击设断点，按 F5 继续运行。

| 操作 | 按键 |
| --- | --- |
| 继续 | F5 |
| 暂停 | F6 |
| 单步跳过 | F10 |
| 单步进入 | F11 |
| 跳出当前函数 | Shift+F11 |
| 断开连接 | Shift+F5 |

“变量”和“监视”面板查看变量，XPERIPHERALS 面板查看外设寄存器（需要 `svdFile`）。“调试控制台”中可以直接输入 GDB 命令，如 `info registers`、`x/16wx 0x20000000`。

**结束调试**：点调试工具栏的“断开连接”（Shift+F5）。Cortex-Debug 先暂停目标、删除断点再分离，之后目标继续运行；工具中的服务回到“监听中”，再按 F5 可以重新连接。

不要点调试工具栏的“重启”（Ctrl+Shift+F5）和 Cortex-Debug 的“Reset device”：两者都发送 `monitor reset halt` 复位芯片，尚未在实机上验证。`request` 也保持 `attach`：`launch` 会复位芯片并用 GDB 的 `load` 下载固件，这两步同样未验证。烧录请用工具的烧录页。

### 改代码后重新调试

1. 结束调试：VS Code 中断开连接，或在 GDB 中 `detach` 后 `quit`。
2. 在工具中停止 GDB 服务，在烧录页烧录新固件。
3. 再次启动 GDB 服务，在 VS Code 中按 F5 连接。ELF 路径没变时不用改配置。

### 注意事项

- 断点：代码在 RRAM 中，只能用硬件断点，数量有限；用完后新断点会设置失败，删掉不用的即可。
- 连上就暂停：调试器连上时目标暂停。如果蓝牙等无线协议栈正在运行，暂停后可能断连，或进入固件自己的故障处理。
- HardFault：服务运行期间固件发生 HardFault 时，CPU 停在故障入口（pyOCD 默认的向量捕获），连上就能看调用栈和寄存器；停止服务后恢复原来的设置。
- RTT：服务运行期间工具不能采集 RTT，Cortex-Debug 的 RTT 也用不了。需要看日志时用串口终端（不占用 SWD），或停止服务后再采集。
- 编译优化：单步时跳来跳去、变量显示 `<optimized out>`，是编译优化造成的。Zephyr 工程调试时可在 `prj.conf` 中加 `CONFIG_DEBUG_OPTIMIZATIONS=y`（代码会变大）。
- 连不上：先看工具中服务是否为“监听中”、端口是否与 `gdbTarget` 一致；VS Code 提示找不到 GDB 时设置 `armToolchainPath`。仍有问题时在配置项中加 `"showDevDebugOutput": "raw"` 再连接一次，把调试控制台的输出和工具的日志一起反馈。

实机验证情况（nRF54L15 + CMSIS-DAP）：GDB 服务的连接、读寄存器和内存、断点、单步和断开已验证。VS Code 的连接和断开流程按 Cortex-Debug 1.12.1 的实现核对过，连接时发送的 `monitor halt` 已用模拟目标测试，尚未在实机上运行。`load` 和 `monitor reset halt` 尚未验证。

## RTT 后端与命令行

无需硬件即可体验模拟 RTT 固件的启动日志、双上行通道、心跳和下行回显：

```powershell
.\.venv\Scripts\python.exe -m daplink_tools.rtt.cli --demo --duration 5 --send hello --record-dir logs\rtt-demo
```

桌面和命令行默认将日志写入 `<工具根目录>/rtt`，开始记录时自动创建目录；源码运行时工具根目录为仓库根目录，打包后为可执行文件所在目录，与启动时的工作目录无关。已保存的旧自动默认目录会迁移，自选目录保留。命令行可用 `--record-dir` 指定其它位置，或 `--no-record` 关闭写盘；直接调用 worker 的 `record_dir=""` 仍表示不记录。运行日志目录已被 Git 忽略。

支持自动 RAM 搜索、指定控制块地址、ELF `_SEGGER_RTT` 符号定位、通道读写、增量文本解码、原始字节和时间戳分卷记录、原探针重连。采集和烧录复用同一 worker、同一硬件线程；前台任务成功后重新定位，失败或取消则保持采集暂停。桌面窗口的 RTT 页使用同一套后端，见上文“当前桌面功能”。

记录后端在指定目录后从采集开始写盘，默认生成可读 `.log` 和带文件头的 JSONL，记录实际收发及状态变化。新增 `record_keep` 与 `rtt_record`，支持采集中或停止后决定保留；临时文件在下次开始或正常退出时清理。默认不删旧卷，磁盘剩余空间低于 512 MiB 时停止记录并告警，采集继续。桌面 RTT 页已接入保存开关、日志文件设置和完整日志导出，见 [桌面界面设计](docs/ui-design.md#rtt-终端页)。

真实目标需先运行 `python -m daplink_tools.rtt.cli --list` 枚举（同时列出各驱动的状态），再通过 `--probe` 指定完整序列号；J-Link 另加 `--probe-type jlink`，默认 `cmsisdap`。固件须已启用 RTT，命令行使用 attach 连接。本阶段只做模拟验证，未执行实机验收。完整用法和协议见 [RTT 后端说明](docs/rtt-backend.md)，UI 需求和接线方式见 [RTT UI 接入说明](docs/rtt-ui-integration.md)。

## 自动验证命令行

流程文件的格式见 [自动验证接口](docs/flow-api.md)，样例在 `examples/flow-api.json`。命令行在本进程中连接（附加方式），结束后断开：

```powershell
# 只校验流程
.\.venv\Scripts\python.exe -m daplink_tools.flow.cli check my-flow.json
# 用模拟后端运行；真实目标用 --probe 指定完整序列号，--port 来源名=COM7 替换串口，--json 只在最后输出报告
.\.venv\Scripts\python.exe -m daplink_tools.flow.cli run my-flow.json --demo
```

安装本项目（`pip install -e .`）后也可以直接用 `daplink-flow` 命令。

退出码：0 通过，1 失败，2 流程或参数无效、连接失败或执行出错，130 按 Ctrl+C 取消。报告默认写到 `<工具根目录>/reports`。

## 架构与开发

见 [实现架构](docs/architecture.md)、[界面设计](docs/ui-design.md)、[多探针接口](docs/probe-api.md)、[存储与固件接口](docs/storage-api.md)、[变量观察接口](docs/watch-api.md)、[故障与寄存器接口](docs/fault-api.md)、[串口接口](docs/serial-api.md)、[自动验证接口](docs/flow-api.md)、[调试服务接口](docs/debug-api.md)、[开发计划](docs/development-plan.md)、[便携版打包](docs/packaging.md) 和 [功能与技术路线](docs/desktop-tool-design.md)。原始 BAT 保留不变，便于对照与回归。

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m ruff format --check src tests scripts

# 用模拟后端生成浅色与深色界面截图（不打开窗口，使用系统字体）；加 --only rtt 只生成 RTT 页，
# --only storage 只生成备份、比对和多镜像，--only watch 只生成变量页，--only fault 只生成诊断页，
# --only serial / flow / debug 只生成串口终端、自动验证、调试服务与 OpenOCD
.\.venv\Scripts\python.exe scripts\preview_ui.py --theme both --output captures\ui-review
```

测试仅使用模拟内存和 pyOCD 适配器替身，不连接真实目标；其中 nRF54L15 页缓冲测试使用 pyOCD 真实的 Flash / 烧录器代码，只模拟目标 RAM 和算法执行时序。

硬件工作进程与窗口是同一个程序：`daplink-tools --worker` 启动后端，不导入 Qt。源码运行时用 `python -m daplink_tools --worker`；打包后（`sys.frozen`）直接用可执行文件加 `--worker`，不依赖 `python -m`；打包后的自检会实际启动它（见[便携版打包](docs/packaging.md#自检)）。

## 现有脚本

`flash_daplink.bat` 是批处理入口与 Python 程序的混合文件，依赖 Python、pyOCD 和 IntelHex。以下命令会操作已连接的硬件：

```bat
flash_daplink.bat path\to\application.hex
flash_daplink.bat --recover
```

不传参数时，默认使用脚本目录下的 `merged.hex`，也支持将 HEX 文件拖到脚本上。

脚本固定目标为 `nrf54l`、默认 SWD 频率为 `10M`，只选择 CMSIS-DAP 探针。正常下载执行复位暂停、按配置擦写、逐字节读回校验、复位运行；`--recover` 执行目标的整片恢复擦除，并对启动存储区域读回查空。

**数据影响：** 当前脚本没有关闭 pyOCD 默认的自动解锁。连接受保护目标时可能触发整片擦除。`--recover` 通过 CTRL-AP 发出 ERASEALL，会清除固件和 settings，还可能清除 UICR、SICR 等配置。按扇区烧录也不能保证同一擦除单元中、HEX 未覆盖的字节自动保留。

脚本含 nRF54L 页缓冲区调整与恢复擦除后的同步处理。桌面工具采用同样的思路：pyOCD 自带的 nRF54L15 两个页缓冲区只相隔 4 字节，双缓冲时会互相覆盖，工具把它们移到算法工作区之后、按页对齐的 RAM 中并保留双缓冲（见架构文档）。仍需硬件回归。脚本内容在仓库初始化时未修改。

本仓库管理源代码和文档；固件、设备备份、运行日志及本地工具默认放入 `.gitignore` 指定目录。需要版本化的测试固件应显式选择路径并单独评审。
