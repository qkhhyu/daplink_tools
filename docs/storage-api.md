# 存储与固件接口约定

状态：F2 接口 v1，已在后端和桌面界面实现（批次 B、C，2026-12-21）。目前只有模拟后端和离屏界面测试通过（“软件接通”），尚未实机验证，待验证项见开发计划的 F2 完成清单。本文固定备份文件格式、差异分页接口和多镜像 prepare 接口；字段含义有变化时，先改本文和样例。功能范围和完成标准见 [开发计划](development-plan.md) 的 F2 行。

样例：[examples/storage-api.json](../examples/storage-api.json)。其中 read_ranges、backup、backup_bin、restore 和 compare 部分的数据、哈希、Base64 与 HEX 文本互相一致，可直接作测试夹具；multi_image 的哈希是占位值。地址、路径和探针均为虚构。worker 的 JSON 行协议仍是 `protocol=1`，本期只新增命令和字段。

## 分工

worker 只做必须访问目标的事：读芯片、写芯片。文件格式和比对算法放在 core，不依赖 Qt、USB 或 pyOCD。界面在后台线程直接调用这些函数；worker 在 prepare 时调用同一组函数加载和检查文件。

| 功能 | worker 命令 | core 模块 | 需要连接 |
| --- | --- | --- | --- |
| 备份 | `read_ranges` 读取 | `core/backup.py` 写出 HEX 或 BIN 与元数据（界面后台线程） | 是 |
| 恢复 | `prepare {kind: "restore"}` → `execute` | `core/backup.py` 加载与完整性检查 | 是 |
| 芯片比对 | `read_ranges` 读取比对范围 | `core/compare.py` | 是 |
| 离线比对 | 无 | `core/compare.py` | 否 |
| 多镜像预览 | 无（`inspect` 也接受 `images`） | `core/images.py` | 否 |
| 多镜像烧录、校验 | `prepare {kind: "program", images}`、`verify {images}` | `core/images.py` | 是 |

写入和擦除的 `token` 仅在生成它的连接会话中有效，执行一次即失效。RTT 自动重连、启动 GDB 或调用 OpenOCD 控制台后需要重新生成计划。`execute` 可带 `require_reset: true`，用于自动验证在 `run_after` 复位失败时保留原始错误。手动操作默认仍分别报告校验成功和复位异常。

`preserve`、`reset_before`、`run_after`、`require_reset` 和 `read_ranges` 的 `halt` 只接受 JSON 布尔值。读回校验结束后、复位运行之前会再次检查取消请求。此时若取消，已写入的内容保留，目标保持暂停。

OpenOCD 将共享擦除扇区的多个数据段合并后写入，避免后一个段擦掉前一个段。`preserve` 决定是否保留所涉扇区内未指定的字节，未涉及的扇区保持原样。

离线比对不经过 worker，理由与固件预览相同：worker 是单线程，在它里面算比对会让 RTT 轮询停顿、前台任务排队，后端重启期间也无法比对。芯片比对由 worker 读出快照，比对和翻页同样在界面进程完成。两种比对共用一套结果与分页接口，worker 不保存比对状态。

连接后的 `info.capabilities` 新增 `backup`、`restore`、`compare`、`multi_image`，界面据此开放对应功能；没有这些值的 worker 视为不支持。离线比对和多镜像预览不经过 worker，始终可用。

配置区沿用现有边界：Flash 中不可擦除的区域（如 UICR）可以读取、备份和比对，但恢复和烧录都不写入，提示与现有烧录相同。

## 读取多段 read_ranges

请求：

```json
{
  "ranges": [
    {"address": "0x0017C000", "length": 32},
    {"address": "0x00FFD000", "length": 16}
  ],
  "halt": true
}
```

- `ranges` 1–256 段，address、length 接受整数或字符串（同 `read`）。每段按 `read` 的规则检查：只允许 Flash 和 RAM，配置区可读。各段不能重叠（可以相邻），合计不超过 16 MiB。重叠返回 `RANGE_OVERLAP`。
- `halt` 缺省 false：不改变 CPU 状态，读取在运行中进行，固件同时在写的数据可能前后不一致。为 true 时，只暂停正在运行的目标（RUNNING 或 SLEEPING），读完后无论成功、失败或取消都恢复运行。目标原本就暂停，或处于复位、锁死等其它状态时不改变：只恢复由本命令暂停的目标。结果的 `halted` 表示本命令是否暂停过目标。
- 进度阶段为“读取”，按总字节计。执行期间和 `read` 一样暂停 RTT 采集，成功后重新定位控制块。

结果中各段顺序与请求相同：

```json
{
  "ranges": [
    {"address": 1556480, "length": 32, "regions": ["RRAM"], "sha256": "5cb6…df78", "data": "Wk1TAQIAEAAQERITFBUWF/////////////////////8="},
    {"address": 16764928, "length": 16, "regions": ["UICR"], "sha256": "ccab…f3bb", "data": "/////wAAAAD//////////w=="}
  ],
  "size": 48,
  "state_before": "RUNNING",
  "halted": true,
  "state_after": "RUNNING"
}
```

`data` 是 Base64，单次总量的上限与 `read` 相同（16 MiB）。`state_before` 和 `state_after` 是目标状态文字，如 RUNNING、HALTED。读完后恢复运行失败时，结果另带 `warning` 说明原因；读到的数据仍然有效。

## 备份文件 v1

一份备份由同一目录下的数据文件和一个描述文件组成。数据有两种格式，备份时选择，默认 HEX：

- HEX：一个 `<名称>.hex`，Intel HEX。只用 00、04、01 三种记录，每条数据记录 16 字节，ASCII，CRLF 行尾，不写起始地址记录。范围内的每个字节都写出，包括 0xFF，所以恢复时不会把没写出的字节误当作“保持原样”。HEX 自带地址，其它烧录工具也能直接使用。
- BIN：每段一个原始二进制文件，内容就是该段的字节。只有一段时为 `<名称>.bin`；多段时为 `<名称>-0x<起始地址>.bin`（8 位大写十六进制），如 `nrf54l-RRAM+UICR-20261218-153012-0x00FFD000.bin`。BIN 不含地址，地址记在描述文件里；交给其它工具时按文件名或描述填写地址。
- `<名称>.backup.json`：描述文件（元数据）。UTF-8，两个空格缩进，中文不转义，末尾换行。

默认名称为 `<目标>-<区域>-<YYYYMMDD-HHMMSS>`，例如 `nrf54l-RRAM-20261218-153012`。多个区域用 `+` 连接，如 `nrf54l-RRAM+UICR-…`；自定义范围用起始地址代替区域名，如 `nrf54l-0x0017C000-…`；超过三项时只写前三项，再加 `-N段`（N 为总项数）。这个名称的任一文件（`.backup.json`、`.hex`、`.bin` 或 `-0x….bin`）已存在时，界面依次改用 `-2`、`-3`… 结尾的名称，两种格式不会混用同一名称。默认目录为 `<工具目录>\backups`，与 RTT 日志目录 `<工具目录>\rtt` 同级；界面记住上次使用的目录。

元数据字段：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `format` | string | 固定为 `memory-backup` |
| `version` | integer | 本格式为 1；读取方遇到不认识的版本时拒绝 |
| `created` | string | 读取完成时的本地时间，ISO 8601，带时区 |
| `tool` | object | `name`、`version`：生成备份的工具和版本 |
| `note` | string | 备注，可以为空 |
| `data` | object | 数据文件，见下文。文件名都不含路径，与描述文件同目录 |
| `target` | object | `id`：连接配置中的目标标识，如 `nrf54l`；`name`：连接信息中的目标名 |
| `probe` | object | 读取时所用探针的完整身份：`backend`、`probe_type`、`probe_id` |
| `read` | object | `state_before`：读取前的目标状态；`halted`：是否为读取暂停过 CPU；`frequency`：请求的 SWD 时钟 |
| `ranges` | array | 按地址升序、互不重叠，字段见下表 |
| `total_bytes` | integer | 各段长度之和 |

| ranges 字段 | 类型 | 含义 |
| --- | --- | --- |
| `address` | string | 起始地址，`0x` 加 8 位大写十六进制；读取方也接受整数 |
| `length` | integer | 字节数 |
| `region` | string | 所在内存区域的名称。每段只属于一个区域，跨区域的范围在备份时拆开 |
| `config` | boolean | 是否为配置区（Flash 中不可擦除的区域，如 UICR）。配置区可以备份，恢复时不写入 |
| `sha256` | string | 该段原始字节的 SHA256 |

`data` 按 `format` 分两种：

- `ihex`：`file` 为数据文件名，`size` 为文件字节数，`sha256` 为数据文件的 SHA256。
- `bin`：`files` 与 `ranges` 一一对应、顺序相同，每项有 `file`、`size`、`sha256`。BIN 文件就是该段的字节，所以 `size` 必须等于该段的 `length`，`sha256` 必须等于该段的 `sha256`，否则视为描述无效。

```json
"data": {
  "format": "bin",
  "files": [
    {"file": "nrf54l-RRAM+UICR-20261218-153012-0x0017C000.bin", "size": 32, "sha256": "5cb6…df78"},
    {"file": "nrf54l-RRAM+UICR-20261218-153012-0x00FFD000.bin", "size": 16, "sha256": "ccab…f3bb"}
  ]
}
```

HEX 的 `data.sha256` 校验文件本身，`ranges[*].sha256` 校验内容。HEX 被其它工具重新排版后，文件哈希会变，但内容哈希不变。BIN 的文件就是内容，两种哈希相同。两种格式的描述文件只有 `data` 不同，完整示例见样例的 `backup` 和 `backup_bin`。

备份只限 Flash 区域（含配置区）。RAM 是运行时数据，需要时用内存页的“导出 BIN”。

写出（`core/backup.py`，在界面后台线程执行）：

1. 检查各段：位于 Flash，各自只属于一个区域，升序且不重叠，合计不超过 16 MiB；数据长度和 SHA256 与 `read_ranges` 给出的一致。
2. 先把各数据文件和描述文件写成 `.part`，都写盘后再改名为正式文件名：数据文件在前，描述文件最后出现。改名中途失败时删除已改名的数据文件。目标文件已存在时，只有调用方明确同意才覆盖。
3. 用加载函数重新读取全部文件并核对；不一致时删除刚写的文件并报错。

加载与检查（界面预览、比对来源和 worker 的 restore 共用）：

- `path` 可以指向描述文件，也可以指向任一数据文件：`<名称>.hex` 或 `<名称>.bin` 取同名的 `.backup.json`；`<名称>-0x<地址>.bin` 去掉地址部分再找（同名描述存在时以它为准）。
- 以下情况返回 `BACKUP_INVALID`：元数据不是 JSON 对象；`format` 或 `version` 不符；字段缺失或类型错误；数据文件名含目录或重复；`bin` 的 `files` 与 `ranges` 数量不同，或某项的大小、哈希与对应的段不符；数据文件不存在。
- 以下情况返回 `BACKUP_MODIFIED`：数据文件的 SHA256 或大小不符（BIN 能定位到段，另带 `index`）；HEX 覆盖的地址与 `ranges` 不完全一致（多出或缺少字节）；某一段的 SHA256 不符。HEX 先核对文件哈希再解析，所以解析器只会遇到本格式写出的文件。
- 整片 RRAM（1.5 MiB）的备份约有 4.4 MB HEX。intelhex 解析同样大小的 HEX 需要约 3.5 秒，峰值内存约 180 MB，所以 `core/hexfile.py` 改为逐行解析并检查每行的校验和；固件预览和烧录读取 HEX 也改用它。格式本身不变。

列出目录（`list_backups(folder)`，界面的备份列表用）：只读取各 `.backup.json` 并计算各数据文件的 SHA256，不解析 HEX。每项是 `read_metadata` 的字段（含 `format` 和 `data_files`；BIN 有多个文件时 `sha256` 为 null）加上 `state`：`ok`、`modified`（某个数据文件的哈希不符，`message` 写明是哪个）、`missing`（缺少数据文件）或 `invalid`（描述无法识别，此时只有 `name`、`path`、`message`）。按创建时间从新到旧排列，无法识别的排在最后；目录不存在时返回空列表。界面选中一份后再用加载函数做完整检查。

## 恢复 prepare kind=restore

```json
{
  "kind": "restore",
  "path": "E:/backups/nrf54l-RRAM+UICR-20261218-153012.backup.json",
  "ranges": [0],
  "preserve": true,
  "reset_before": false,
  "run_after": false
}
```

- `ranges` 是元数据中 ranges 的下标，缺省为全部。所选各段按现有写入边界检查：配置区、非 Flash、超出当前内存图都会被拒绝，提示与烧录相同。界面默认不勾选配置区。
- `preserve` 缺省 true：范围没有对齐擦除块时，块内范围以外的字节先读出，擦写后写回。worker 中 `reset_before` 和 `run_after` 缺省 false，不带时完成后目标保持暂停。界面的“完成后复位运行”默认勾选，请求带 `run_after: true`，理由见“默认选择”。
- 备份的 `target.id` 与当前连接的目标不同时不拒绝，因为可能只是同一芯片的不同写法。差异放进计划的 `warnings`，由确认对话框醒目显示；地址能否写入仍由当前内存图决定。
- 文件只在 prepare 时读取一次，execute 和读回校验都使用这一份字节，与烧录相同。

计划示例（与 write 计划同名的字段含义不变）：

```json
{
  "token": "5f0c…8e10",
  "kind": "restore",
  "name": "nrf54l-RRAM+UICR-20261218-153012",
  "format": "ihex",
  "sha256": "116f…a61a",
  "metadata_sha256": "63a2…e848",
  "backup": {"created": "2026-12-18T15:30:12+08:00", "target": {…}, "probe": {…}, "note": "…", "read": {…}},
  "size": 32,
  "segments": [{"index": 0, "address": 1556480, "length": 32, "region": "RRAM", "config": false, "sha256": "5cb6…df78"}],
  "skipped": [{"index": 1, "address": 16764928, "length": 16, "region": "UICR", "config": true, "reason": "not_selected"}],
  "memory_kind": "flash",
  "preserve": true,
  "erase_ranges": [{"address": 1556480, "length": 4096}],
  "erase_bytes": 4096,
  "run_after": false,
  "reset_before": false,
  "warnings": []
}
```

`format` 是备份的数据格式（`ihex` 或 `bin`）。`sha256` 是数据文件的哈希，与固件计划中的同名字段一样，指来源文件；BIN 有多个文件时为 null，界面改为显示各段的哈希（就是各 BIN 文件的哈希）。`warnings` 每项含 `code` 和 `message`，本期只有 `TARGET_MISMATCH`。execute 走现有写入流程：暂停、擦写、逐字节读回校验，`run_after` 为 true 时再复位并读取状态。结果的 `message` 为“恢复完成，逐字节读回校验通过”（复位后另加“；已复位，状态已读取”），其余字段与 write 相同。确认对话框沿用写入和擦除的样式，默认按钮为“取消”。

## 多镜像

prepare：

```json
{
  "kind": "program",
  "images": [
    {"path": "E:/build/mcuboot.hex"},
    {"path": "E:/build/app.signed.bin", "base_address": "0x0000C000"}
  ],
  "preserve": true,
  "reset_before": true,
  "run_after": true
}
```

- `images` 1–16 项。每项有 `path` 和可选的 `base_address`：BIN 必填，HEX 和 ELF 忽略。带 `images` 时，顶层不能再有 `path` 或 `base_address`。原来的单文件请求不变。
- 每个文件只读取一次。任意两个镜像的地址有重叠就拒绝，内容相同也拒绝，以免同一处数据来源不明。错误码为 `IMAGE_OVERLAP`，details 列出全部重叠（最多 32 处）：`{"overlaps": [{"address", "length", "images": [0, 1], "identical": false}]}`。单个镜像内部的重叠沿用现有检查。
- 可加载数据合计不超过 16 MiB。落点规则与单文件相同：只写 Flash，拒绝配置区。擦除块按地址合并，两个镜像共用的擦除块只擦一次。

计划新增以下字段。单文件计划也带上它们，界面可以统一处理：

| 字段 | 含义 |
| --- | --- |
| `images` | 每个镜像的 `name`、`path`、`format`、`sha256`、`size`、`segments`；BIN 还有 `base_address` |
| `segments[*].image` | 该段来自 `images` 中的哪一项（下标） |

多镜像时，`name` 为“<第一个文件名> 等 N 个镜像”，`size` 为合计，`sha256` 为 null，因为没有单一来源文件，界面改为显示各镜像自己的哈希。单文件时这三个字段的含义不变。

`verify {images: [...]}` 的规则与 prepare 相同，逐个镜像校验，结果带 `images`。`inspect {images: [...]}` 不需要连接，返回 `images`、`segments`、`size` 和 `overlaps`；有重叠时不报错，方便预览显示。界面的预览直接调用 `core/images.py`，不经过 worker；只根据各镜像的地址段计算重叠时没有字节内容，此时不带 `identical`。

所有校验失败（单文件、多镜像、烧录或恢复后的读回校验）新增 `code: "VERIFY_MISMATCH"`，details 为第一个不同字节：`{"address", "expected", "actual"}`。界面据此提供“查看差异”。

## 比对与差异分页

`core/compare.py` 提供以下 Python 接口。界面在自己的进程内调用，比对放在后台线程：

```python
left = file_source(path, base_address=None)   # HEX / BIN / ELF，解析规则同烧录
left = backup_source(path)                    # 备份，先做完整性检查
right = chip_source(read_result, session)     # read_ranges 的结果，加上目标、探针和读取时间
result = compare(left, right, merge_gap=16)

result.summary()                # 可直接写成 JSON 的摘要，见下
result.run_count                # 已记录的差异区数
result.runs(offset, limit)      # limit 为 1–1000
result.locate(address)          # 第一个结束地址大于 address 的差异区下标，用于跳转
result.window(address, length)  # length 为 1–4096，左右两侧逐字节，没有数据处为 None
result.write_report(path)       # 文本报告
```

芯片比对时，界面按另一侧的地址段调用 `read_ranges`，因此两侧的覆盖范围相同。只能有一侧是芯片。

定义：

- 只比较两侧都有数据的地址（`overlap`）。只有一侧有数据的地址列在 `only_left`、`only_right`，不计入不同字节。
- 差异区以不同的字节开始和结束；区内连续相等的字节不超过 `merge_gap` 个，0 表示只合并紧挨着的不同字节。差异区不跨越 overlap 中的间断。`diff_bytes` 只计不同的字节。界面默认 `merge_gap=16`；表格和对照视图仍逐字节标出不同之处。
- 最多记录 1,000,000 个差异区。超出时 `runs_truncated` 为 true，`diff_bytes` 仍是准确的总数。
- `equal` 为 true 表示没有不同字节，且两侧覆盖的地址完全相同。

摘要示例（两个 BIN 文件，基地址都是 0x0000C000，后者多 16 字节）：

```json
{
  "left": {"kind": "file", "name": "app-v1.bin", "path": "E:/build/v1/app-v1.bin", "format": "bin", "base_address": 49152, "sha256": "fdea…1108", "size": 64, "segments": [{"address": 49152, "length": 64}]},
  "right": {"kind": "file", "name": "app-v2.bin", "…": "…"},
  "compared_at": "2026-12-18T15:40:02+08:00",
  "merge_gap": 16,
  "overlap": [{"address": 49152, "length": 64}],
  "overlap_bytes": 64,
  "only_left": [],
  "only_left_bytes": 0,
  "only_right": [{"address": 49216, "length": 16}],
  "only_right_bytes": 16,
  "diff_bytes": 7,
  "run_count": 2,
  "runs_truncated": false,
  "first_difference": 49157,
  "equal": false
}
```

来源描述（`left`、`right`）的公共字段为 `kind`（file、backup 或 chip）、`name`、`sha256`、`size`、`segments`，各类另有：

| kind | 其它字段 |
| --- | --- |
| file | `path`、`format`、`base_address`（BIN）；`sha256` 为文件哈希 |
| backup | `path`、`format`、`metadata_sha256`、`created`、`target`、`note`；`sha256` 为数据文件哈希，BIN 有多个文件时为 null |
| chip | `target`、`probe`、`read_at`、`state_before`、`halted`；`sha256` 为 null |

`sha256` 为 null 的来源（芯片，或分成多个 BIN 文件的备份），`segments` 每段另带内容的 `sha256`。

`runs()` 的每一项为 `{"index", "address", "length", "diff_bytes"}`。`window()` 返回 `{"address", "left", "right"}`，两侧都是长度相同的列表，元素为 0–255 或 None。

报告是 UTF-8 文本。开头几行以 `#` 起始，写明生成时间、两侧来源（名称、路径、哈希，芯片侧为身份和读取时间）、比对范围、仅一侧有的范围和计数；之后每个差异区一行，用制表符分隔：序号、起始地址、结束地址、长度、不同字节数、两侧前 16 字节，可以用表格软件打开。默认文件名为 `compare-<YYYYMMDD-HHMMSS>.txt`，放在备份目录。完整示例见样例的 `compare.report`。

性能：按 64 KiB 分块，相同的块直接跳过；不同的块用异或加字节正则，在 C 层找出差异区。原型实测（只计数，不保存差异区）：16 MiB、每三个字节就有一处不同时，合并间隔 16 约 1.1 秒，间隔 0 约 1.7 秒。

## 错误码

沿用 [多探针接口](probe-api.md#错误和信号) 中 error 事件的 `code` 和 `details`。F2 新增：

| code | 来源 | 含义 | details |
| --- | --- | --- | --- |
| `RANGE_OVERLAP` | read_ranges | 请求的范围互相重叠 | `address`：重叠的起点 |
| `BACKUP_INVALID` | 备份加载（预览、比对、restore） | 不是本工具认识的备份，或数据文件缺失 | `path` |
| `BACKUP_MODIFIED` | 同上 | 数据文件或内容与元数据不符 | `path`；能定位到某段时另带 `index` |
| `IMAGE_OVERLAP` | 多镜像 prepare、verify 和加载 | 镜像之间地址重叠 | `overlaps` |
| `VERIFY_MISMATCH` | verify，以及 execute 的读回校验 | 读回的内容与期望不同 | `address`、`expected`、`actual` |

已有的错误保持原样，不带 code，例如地址不在 Flash 或 RAM、写入配置区、BIN 缺少基地址。

## 界面

- 烧录页可以添加多个镜像。只有一个时保持现在的文件卡；两个及以上时改为镜像列表，每行显示名称、格式、BIN 地址、大小、SHA256，可以移除。写入位置图按镜像着色，重叠处标红并写明涉及哪两个文件；有重叠时烧录按钮不可用。F5 一次烧录全部镜像。“仅校验”失败时，结果横幅提供“查看差异”：打开比对页，A 为当前镜像，B 为芯片，并直接开始比对。
- 新增“备份”页。上半部分新建备份：勾选区域，配置区注明“只备份、不恢复”；可加自定义地址范围；备注；“读取时暂停 CPU”默认勾选；格式 HEX / BIN，默认 HEX；保存目录。下半部分列出该目录中的备份，显示时间、目标、范围、大小、格式、备注和完整性。选中一份后显示各段，可以勾选要恢复的段；“完成后复位运行”默认勾选；“恢复…”经 prepare 后弹出确认对话框；“与芯片比对”跳到比对页。
- 新增“比对”页。A、B 两侧各自选择文件、备份或芯片；下方依次是结果摘要、差异区表（翻页时按需加载）、左右十六进制对照（不同字节高亮），以及“导出报告”。芯片一侧可选“读取时暂停 CPU”，默认不勾选：比较代码区时不需要暂停。
- 导航顺序：烧录、内存、擦除、备份、比对、设备、RTT。新页面沿用现有的流程（Flow）、自动连接和忙碌状态管理。
- 已连接的后端缺少某项能力时，对应按钮不可用：没有 `backup` 不能备份，没有 `restore` 不能恢复，没有 `compare` 不能做涉及芯片的比对，没有 `multi_image` 不能添加镜像、已有的多个镜像不能烧录。文件之间的比对和多镜像预览不受影响。

实际的布局和交互见 [桌面界面设计](ui-design.md#备份页)。

## 默认选择

以下默认值在 2026-12-21 评估后确定，界面的选项都可以改，并随项目文件保存：

| 项目 | 默认 | 理由 |
| --- | --- | --- |
| 备份格式 | HEX | 单个文件，自带地址，其它烧录工具可以直接使用。BIN 适合用十六进制编辑器查看或交给只收 BIN 的工具；两种格式的完整性检查、恢复和比对相同 |
| 备份时暂停 CPU | 勾选 | 固件可能正在改写要备份的数据，暂停才能得到一致的快照。只暂停原本在运行的目标，读完立即恢复，停顿与读取时间相当 |
| 芯片比对时暂停 CPU | 不勾选 | 比对多用于确认代码区，运行中内容不变，没有必要打断目标；比对数据区时可以勾选 |
| 恢复后复位运行 | 勾选（界面） | 恢复写入的数据要等固件重新启动才会被读取。保持暂停后若点“继续运行”，固件可能把内存中的旧数据写回 Flash，抵消恢复。需要先检查时取消勾选，之后用复位而不是继续运行 |
| 备份目标与当前不同 | 只警告 | 目标标识是连接配置中的写法，同一芯片可能写法不同；能否写入仍由当前内存图决定；确认对话框首先显示这条警告，默认按钮为“取消” |
| 镜像地址重叠 | 一律拒绝 | 重叠几乎都是选错文件或基地址，内容相同也多半是同一文件加了两次。拒绝后每个字节只有一个来源，烧录结果可以追溯 |
| 差异合并间隔 | 16 字节 | 正好是十六进制视图的一行，零散的不同字节合并为少量差异区；对照视图仍逐字节标出 |

## 本期不做

- 备份和恢复流程不处理 RAM，不写配置区，也不会触发[芯片 Recover](architecture.md#nrf54l-recover)。nRF54L15 的 pyOCD 内存图将 RRAM 和 UICR 列为 Flash。UICR 能否备份取决于目标是否允许读取，若返回 `FAULT ACK`，可单独备份主 RRAM。主区备份不包含配置区。FICR 等未映射区域和片外 QSPI Flash 不在本期范围。
- 不把多个镜像合并导出为一个 HEX。core 已有 HEX 写出，需要时可以再加。
- 元数据不记录芯片唯一 ID（与具体芯片有关，以后按目标再加）。
- 比对只看字节，不做 ELF 符号级别的差异。

## 测试与验收

后端（core 与 service，使用模拟后端）：

- 备份：写出后重新加载一致；intelhex 读出的字节与原数据相同；数据文件改一个字节、元数据改范围、删除数据文件、`data.file` 带目录、未知版本，分别得到对应的 code；同名文件不会被悄悄覆盖。样例的 `backup.files` 写到临时目录后应能通过加载检查。BIN：写出的文件与样例 `backup_bin` 逐字节相同；从任一文件都能加载；单段只有 `<名称>.bin`；改动、删除某个文件，`files` 数量、大小、哈希与段不符，文件名重复，分别得到对应的 code；列目录时指出是哪个文件；任一格式的同名文件都会让新备份换名。
- read_ranges：多段读取；重叠被拒绝；配置区可读；halt 之后恢复运行，包括读取失败和取消的情况；进度；RTT 暂停与重新定位。
- 恢复：全部范围和部分范围；从 BIN 备份恢复；`run_after` 为 true 时复位运行；配置区被拒绝；目标不同时给出 warning；没有对齐擦除块时保留块内其它字节；校验失败时返回 `VERIFY_MISMATCH`。
- 多镜像：重叠（内容不同、内容相同、多处重叠）；合计超过 16 MiB；BIN 缺少基地址；`path` 与 `images` 同时出现；两个镜像共用擦除块；烧录后逐个镜像校验。
- 比对：完全相同；单字节不同；合并间隔的边界（间隔 16 合并、17 分开）；覆盖范围不同；跨分块拼接差异区；截断上限；窗口；报告内容；16 MiB 的耗时。样例的 `compare` 部分作为期望值。

界面（模拟 worker，离屏渲染）：多镜像列表和重叠提示；“查看差异”跳转；备份列表及完整性状态；BIN 备份的写出、列表和恢复；恢复后复位运行与保持暂停；恢复确认对话框（含 warning）；比对页的翻页和对照；缺少能力时禁用入口；深浅主题截图。

## 批次

| 批次 | 内容 | 状态 |
| --- | --- | --- |
| A 契约（本文） | 接口和样例，不改源码 | 完成 |
| B 实现 | 后端：`core/backup.py`、`core/compare.py`、`core/hexfile.py`（新增），`core/images.py`、`core/service.py`、模拟后端的演示数据。界面：烧录页多镜像、备份页、比对页 | 完成 |
| C 接通 | 模拟模式下端到端：备份 → 改写 → 比对出差异 → 恢复 → 再比对一致；多镜像烧录与校验 | 完成（模拟） |
| D 验证 | 完整回归；更新 README、architecture、ui-design、development-plan；截图；记录实机待验证项 | 软件部分完成，实机待验证 |
| E 补充（2026-12-21） | 备份可选 BIN 格式；恢复可选完成后复位运行；确定各项默认值 | 完成（模拟） |

提交仍按后端、界面、文档分开。
