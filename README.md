# DAPLink Tools

面向 CMSIS-DAP / DAPLink 探针的桌面烧录与日志工具。当前已有 nRF54L15 烧录脚本，上位机处于方案设计阶段。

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

## 上位机规划

见 [桌面工具设计方案](docs/desktop-tool-design.md)，包含功能优先级、UI 草图、技术路线、后端架构及验收建议。推荐先采用 Python + PySide6 Qt Widgets + pyOCD，后续接入 OpenOCD。

本仓库管理源代码和文档；固件、设备备份、运行日志及本地工具默认放入 `.gitignore` 指定目录。需要版本化的测试固件应显式选择路径并单独评审。
