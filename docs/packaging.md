# 便携版打包

把工具打成一个 Windows 程序 `DAPLinkTools.exe`，复制到另一台电脑就能运行，不需要安装 Python。

## 生成

```powershell
# 只需一次：安装 PyInstaller
.\.venv\Scripts\python.exe -m pip install -e .[package]
# 生成 dist\DAPLinkTools.exe，并自检
.\.venv\Scripts\python.exe scripts\build_exe.py
```

| 选项 | 作用 |
|---|---|
| （无） | 单个 exe：`dist\DAPLinkTools.exe`，约 52 MB |
| `--folder` | 文件夹 `dist\DAPLinkTools\` 和压缩包 `dist\DAPLinkTools-<版本>.zip`（约 52 MB）。启动不用解压，更快；杀毒软件拦截单个 exe 时也用它 |
| `--openocd <安装目录>` | 带上指定的 OpenOCD；默认带本机找到的那份 |
| `--no-openocd` | 不带 OpenOCD |
| `--skip-check` | 生成后不自检 |

- 脚本只写 `build\package` 和 `dist`，生成一次约 2 分钟。
- 生成后用程序自己的 `--self-check` 检查结果，PATH 中只留 Windows 自己的目录（没有 Python 和 OpenOCD），模拟另一台电脑。必需部分不通过，或没有用到自带的 OpenOCD 时，脚本报错退出。

## 包含什么

| 部分 | 说明 |
|---|---|
| Python 3.10 运行环境、PySide6（Qt 6） | 只带界面用到的 Qt 模块和插件；PDF、QML、虚拟键盘、网络与 TLS、软件 OpenGL 和 Qt 自带的翻译不带 |
| pyOCD 0.45.1 及其目标、SVD 和 Flash 算法 | CMSIS-DAP（HID 和 WinUSB，含 libusb）与 J-Link 的接口代码 |
| capstone、cmsis-pack-manager、pyelftools、intelhex、pyserial、PyYAML | 诊断页反汇编、CMSIS-Pack、ELF、HEX、串口、读取 `partitions.yml` |
| OpenOCD 的 `bin\openocd.exe` 和 `share\openocd\scripts` | 供 OpenOCD 后端使用，连接设置中显示“随工具提供”。FTDI 等其它适配器的 DLL 和驱动安装程序不带 |

## 另一台电脑需要什么

- Windows 10 或 11，64 位。
- CMSIS-DAP / DAPLink 探针：不需要另装驱动，HID 和 WinUSB 由系统识别。
- J-Link 探针：需要安装 SEGGER J-Link Software and Documentation Pack（https://www.segger.com/downloads/jlink/）。SEGGER 的软件库不能随工具分发；没有安装时，探针列表中的 J-Link 显示“缺少依赖”并给出下载地址。
- OpenOCD：已随工具提供。要用其它版本时，在连接设置中指定 openocd.exe，或放到程序旁的 `openocd` 文件夹（`openocd\bin\openocd.exe` 和 `openocd\share\openocd\scripts`），两者都优先于自带的那份。
- GDB 客户端（arm-none-eabi-gdb、VS Code Cortex-Debug）不在工具内，只有用 GDB 服务调试时，在那台电脑上自行安装。

## 运行时的文件位置

- 默认的日志、备份、记录、快照和报告目录在程序所在的文件夹（`rtt`、`serial`、`backups`、`watch`、`snapshots`、`reports`），第一次用到时创建。请把 exe 放在单独的文件夹里，不要直接放在桌面。
- 界面设置在 `%LOCALAPPDATA%\DAPLinkTools\DAPLinkTools\settings.local.json`，路径的保存方式见[界面设计](ui-design.md#路径的保存方式)。
- 单个 exe 每次启动时解压到 `%TEMP%\_MEI…`，退出时删除；后端进程沿用同一份，不再解压。

## 自检

```powershell
DAPLinkTools.exe --self-check [报告.json]
```

不连接探针，也不改界面设置。窗口不会出现，命令行不等它结束：几秒后打开报告（默认在程序旁的 `self-check.json`），`summary` 是结论，`checks` 逐项写明结果和原因。报告在每一项之后都会重写，程序中途退出时也能看到停在哪一项。退出码 0 表示必需部分全部可用。从源码运行时是 `python -m daplink_tools --self-check`。

| 项 | 必需 | 检查什么 |
|---|---|---|
| Qt 界面库 | 是 | PySide6 能加载，Windows 显示插件存在 |
| pyOCD 与目标支持 | 是 | pyOCD 能加载，有 `nrf54l` 目标，CMSIS-DAP 驱动已注册 |
| USB 访问（CMSIS-DAP） | 是 | HID 模块和 libusb 动态库 |
| 外设描述（SVD） | 是 | 读出 pyOCD 自带的 nrf54l15.svd |
| 反汇编（诊断页） | 是 | capstone 能反汇编一条 Thumb 指令 |
| 后端进程 | 是 | 按窗口的方式启动真实后端，等到“就绪”后结束，不查找探针 |
| 主窗口（模拟模式） | 是 | 不显示地打开全部页面，模拟后端就绪并列出模拟探针 |
| OpenOCD | 否 | 找到的程序、版本不低于 0.12.0、脚本目录，以及是否随工具提供 |
| J-Link 软件库 | 否 | 能否加载 SEGGER 的软件库；没有时说明去哪下载 |

## 已知限制

- 单个 exe 启动约 7 秒，其中约 5 秒用于解压；文件夹版约 2 秒。常用的电脑上建议用文件夹版。
- 程序没有代码签名。从网络或聊天工具收到后第一次运行时，Windows SmartScreen 可能提示“已保护你的电脑”，点“更多信息”后选“仍要运行”。个别杀毒软件可能误报单个 exe，这时改用文件夹版。
- 目前只在生成它的这台电脑上自检过（装有 J-Link 软件和 OpenOCD）。在没有这些软件的另一台电脑上运行、以及连接真实探针，都还没有验证；探针相关的实机验证见各接口文档的“实机待验证”。
- 随工具提供的 OpenOCD 以 GNU GPL v2 或更新版本发布。在公司外分发时，附上许可证全文和源代码位置（`openocd\README.txt` 写明了位置）。

## 实现

- `scripts/build_exe.py`：生成图标（`ui/icons.app_pixmap`，即导航栏的标志）和版本信息，复制 OpenOCD，写出 PyInstaller 的 spec（`build\package\DAPLinkTools.spec`，含不带的 Qt 部分 `DROP`），生成后运行自检。
- `src/daplink_tools/selfcheck.py`：自检，由 `app.py` 的 `--self-check` 进入；`--worker` 和 `--openocd-sim` 同样从这个入口进入，打包后不需要 `python -m`。
- `backends/openocd_process.py`：`bundled_candidates()` 和 `bundled()`。查找顺序：设置中指定的程序、程序旁的 `openocd` 文件夹、自带的那份、PATH、常见安装目录。
- 测试在 `tests/test_packaging.py`：源码运行的自检、失败项与可选项的报告、OpenOCD 的查找顺序、图标、不带哪些 Qt 部分。生成的 exe 由生成脚本的自检验证，不在测试集中。
