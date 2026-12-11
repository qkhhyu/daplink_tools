# DAPLink Tools

基于 PySide6 和 pyOCD 的 CMSIS-DAP / DAPLink 桌面工具。当前实现烧录、擦除、内存读写和目标控制；默认目标为 nRF54L15。RTT 和 OpenOCD 接口仍处于规划阶段。

## 启动桌面工具

已建立本地 `.venv`。在当前电脑上双击 `run_gui.bat` 即可启动；首次换电脑时先运行 `setup_dev.bat`，需要 Python 3.10 或更高版本。

```powershell
# 使用真实 CMSIS-DAP 探针；启动时仅枚举 USB，点击连接后才打开目标
.\run_gui.bat

# 模拟模式：不访问硬件，可以验证完整烧录、读写、擦除流程
.\run_gui.bat --demo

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

- 探针：只枚举 CMSIS-DAP，按完整序列号选择；内置目标可搜索输入，也可显式加载 CMSIS-Pack。
- 连接：100 kHz 至 20 MHz 的多个 SWD 时钟选项；附加、暂停、复位期间连接、先复位再连接。更改连接参数须先断开。
- 烧录：HEX / BIN / ELF / AXF / OUT，拖放选择、独立镜像预览、一键烧录并校验（无需二次确认）、烧录前复位、完成后运行、独立校验。烧录会重新解析当前文件并检查目标地址，预览不是必经步骤。BIN 基地址必须明确填写；ELF 使用物理加载地址，忽略 BSS，只接受 32 位小端 ELF。
- 内存：Flash / RAM 按地址读取、HEX 与 ASCII 表格、完整 BIN 导出；按地址写 HEX 字节或 BIN 文件并读回校验。单次读取或镜像有效数据最大 16 MiB，表格最多预览前 64 KiB。
- 擦除：全片擦除、按地址范围擦除、实际擦除块范围预览、读回查空。未对齐的范围会扩展到完整擦除块，确认后才执行。
- 控制：复位运行、复位并暂停、暂停、继续运行；目标默认 / 硬件 / 系统 / 内核复位方式。
- 辅助：内存布局、目标状态、JSON 项目预设、自动保存上次参数、进度、操作日志导出、工作进程重启、在安全边界取消。

桌面工具普通连接显式关闭 `auto_unlock`。受保护目标会报错，不会自动整片擦除。全片擦除使用普通 Flash 算法，不代表 Recover 解锁；不可擦除的配置区不开放写入。首版只支持内存图中的 Flash / RAM，不开放外设寄存器写入。

Flash 写入默认保留涉及擦除块中未覆盖的数据，仍会使用目标 RAM 执行烧写算法；失败、掉电或取消后不能保证原数据完整。擦除和按地址写入完成后目标保持暂停。普通读取不主动暂停；运行中读取的数据可能随固件变化。

模拟模式数据仅在当前后端进程内保留，重启后端即清空。真实硬件功能已实现，但尚未执行实际芯片烧录、擦除和读写验收。

## 架构与开发

见 [实现架构](docs/architecture.md)、[界面设计](docs/ui-design.md) 和 [功能与技术路线](docs/desktop-tool-design.md)。原始 BAT 保留不变，便于对照与回归。

连接模式、复位方式和 CMSIS-Pack 在连接栏右侧的高级设置中展开。日志默认收起，点击“操作日志”查看完整输出，出错时自动展开。烧录操作栏固定显示，镜像预览与一键烧录保持分离。

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check src tests
.\.venv\Scripts\python.exe -m ruff format --check src tests
```

测试仅使用模拟内存和 pyOCD 适配器替身，不连接真实目标。Windows 的 offscreen Qt 插件可能缺少字体；实际 UI 使用原生 Windows 字体渲染。

## 现有脚本

`flash_daplink.bat` 是批处理入口与 Python 程序的混合文件，依赖 Python、pyOCD 和 IntelHex。以下命令会操作已连接的硬件：

```bat
flash_daplink.bat path\to\application.hex
flash_daplink.bat --recover
```

不传参数时，默认使用脚本目录下的 `merged.hex`，也支持将 HEX 文件拖到脚本上。

脚本固定目标为 `nrf54l`、默认 SWD 频率为 `10M`，只选择 CMSIS-DAP 探针。正常下载执行复位暂停、按配置擦写、逐字节读回校验、复位运行；`--recover` 执行目标的整片恢复擦除，并对启动存储区域读回查空。

**数据影响：** 当前脚本没有关闭 pyOCD 默认的自动解锁。连接受保护目标时可能触发整片擦除，包括原有 settings 数据；`--recover` 本身也是破坏性操作。按扇区烧录也不能保证同一擦除单元中、HEX 未覆盖的字节自动保留。

脚本含 nRF54L 页缓冲区调整与恢复擦除后的同步处理，迁移时应保留其背景并做硬件回归。脚本内容在仓库初始化时未修改。

本仓库管理源代码和文档；固件、设备备份、运行日志及本地工具默认放入 `.gitignore` 指定目录。需要版本化的测试固件应显式选择路径并单独评审。
