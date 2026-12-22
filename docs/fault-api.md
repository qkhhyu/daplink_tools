# 故障与寄存器接口约定

状态：F4 接口 v1。批次 A（2026-12-21）、B、C 和 D 的模拟部分（2026-12-22）完成，实机待验证（见 [实机待验证](#实机待验证)）。字段含义有变化时，先改本文和样例。功能范围和完成标准见 [开发计划](development-plan.md) 的 F4 行。ELF 的加载、符号和行号与 F3 共用，见 [变量观察接口](watch-api.md#elf)。

样例：[examples/fault-api.json](../examples/fault-api.json)；示例 SVD：[examples/sample-device.svd](../examples/sample-device.svd)；示例固件与 F3 相同（[examples/sample-firmware](../examples/sample-firmware/)）。快照中的代码地址、指令、行号和 CFI 取自 sample.elf；寄存器和栈按这些代码构造，每个保存的 LR 都是真实 BL 指令的返回地址，预期的回溯已按 ELF 的 CFI 核对。样例的 `report` 只列测试要比较的字段。结果中的数值一律为十进制整数；请求中的地址与 `read` 一样，也可以写成 `0x` 开头的字符串。本文中的十六进制只为阅读方便。worker 的 JSON 行协议仍是 `protocol=1`，本期只新增命令。

## 分工

| 功能 | worker 命令 | core 模块 | 需要连接 |
| --- | --- | --- | --- |
| 内核与故障快照 | `core_snapshot` | 无 | 是 |
| 故障分析、回溯、报告 | 无 | `core/fault.py`、`core/unwind.py`（新增），`core/elf.py`（与 F3 共用） | 否 |
| 离线分析 | 无 | 同上，读入保存的快照文件和 ELF | 否 |
| 外设寄存器查看 | `read_mmio`（读值） | `core/svd.py`（新增） | 读值时是 |

worker 只读原始值。解析、回溯和报告在界面进程的后台线程进行，所以保存下来的快照可以在没有硬件时重新分析。开发计划要求先给出的“离线故障快照”就是样例中的快照，界面可以先用它们完成报告与查看。连接后的 `info.capabilities` 新增 `core_snapshot`、`read_mmio`，`info` 另带 `svd`（见[来源](#来源)）。没有这些能力时，界面仍可打开快照文件和 SVD 离线查看。

## 快照 core_snapshot

请求（均为缺省值）：

```json
{"halt": true, "keep_halted": false, "stack_bytes": 1024, "code_bytes": 32}
```

- `halt` 缺省 true：内核寄存器只能在 CPU 暂停时读取。为 false 且 CPU 在运行时，只读存储器映射的系统寄存器和向量表，内核寄存器全部记为读不到（原因 `running`）。
- `keep_halted` 缺省 false：与 `read_ranges` 的 `halt` 规则相同，只恢复由本命令从 RUNNING 或 SLEEPING 暂停的 CPU；原本就暂停、锁死或在复位中的不恢复。为 true 时读完保持暂停，便于继续查看内存和外设。
- `stack_bytes` 缺省 1024（0–16384）：从每个栈指针向高地址读取的字节数，截止到所在 RAM 区域的末尾。栈指针按 msp、psp、msp_s、psp_s、msp_ns、psp_ns 的顺序取，内核没有或读不到的跳过；值相同的只读一次，记在第一个名字下；不在 RAM 中的不读，记入 `skipped`。样例的请求用 256，使栈内容短一些。
- `code_bytes` 缺省 32（0–256）：PC 附近的代码，用于核对 ELF 与芯片是否一致。从 PC 按 4 字节向下对齐、再往前 `code_bytes` 的一半处开始读，截在 PC 所在的 Flash 或 RAM 区域之内；PC 不在这些区域中时不读，记入 `skipped`。
- 执行期间暂停 RTT 和变量采样，结束后自动继续，与 `read` 相同（见 [变量观察接口](watch-api.md#与其它任务)）。
- 本命令除了暂停和恢复 CPU，不写任何寄存器；读取的系统寄存器都没有读取副作用。

结果是快照 v1。下面是样例 usage_fault 的 `snapshot`：

```json
{
  "format": "daplink-tools/core-snapshot",
  "version": 1,
  "time": "2026-12-21T10:15:02.418+08:00",
  "target": "nrf54l",
  "probe": {"backend": "pyocd", "probe_type": "cmsisdap", "probe_id": "DEMO-CMSIS-DAP-001"},
  "request": {"halt": true, "keep_halted": false, "stack_bytes": 256, "code_bytes": 32},
  "core": {"name": "Cortex-M33", "architecture": "ARMv8-M Mainline", "security_extension": true, "fpu": true},
  "state_before": "RUNNING",
  "halted": true,
  "state_after": "RUNNING",
  "security_state": "secure",
  "registers": {
    "r0": 344, "r1": 0, "r2": 0, "r3": 536871024, "r4": 536870920, "r5": 8, "r6": 0, "r7": 0, "r8": 0,
    "r9": 0, "r10": 0, "r11": 0, "r12": 0, "sp": 537132976, "lr": 4294967289, "pc": 82, "xpsr": 16777222,
    "msp": 537132976, "psp": 0, "control": 0, "primask": 0, "basepri": 0, "faultmask": 0,
    "msp_s": 537132976, "psp_s": 0, "msp_ns": 0, "psp_ns": 0, "msplim_s": 0, "psplim_s": 0
  },
  "unreadable": {},
  "system": {
    "cpuid": 1091555860, "icsr": 2054, "vtor": 0, "aircr": 4194631680, "ccr": 529, "shcsr": 983048,
    "cfsr": 33554432, "hfsr": 0, "dfsr": 1, "mmfar": 0, "bfar": 0, "afsr": 0, "sfsr": 0, "sfar": 0,
    "dhcsr": 1245187, "demcr": 16777216, "fpccr": 3221225472
  },
  "system_ns": {"vtor": 0, "ccr": 513, "shcsr": 0, "cfsr": 0, "mmfar": 0},
  "memory": [
    {"role": "stack", "register": "msp", "address": 537132976, "length": 80,
     "data": "WAEAAAAAAAAAAAAAcAAAIAAAAABtAAAAQAAAAAAAAAEIAAAAcAAAIAAAACCnAAAAAAAAAAAAAAAAAAAA3wAAAAAAAADtAAAAAAAAAP////8="},
    {"role": "code", "address": 64, "length": 32, "data": "kPvx8HBHAGhwR/7n/uf+5/7n/uf+5/7nOLUERgZLHWg="},
    {"role": "vectors", "address": 0, "length": 64,
     "data": "AAAEIOcAAABLAAAATQAAAE8AAABRAAAAUwAAAFUAAAAAAAAAAAAAAAAAAABXAAAAVwAAAAAAAABXAAAAVwAAAA=="}
  ],
  "skipped": [{"role": "stack", "register": "psp", "address": 0, "reason": "not_in_ram"}]
}
```

- `state_before`、`state_after` 是 RUNNING、HALTED、SLEEPING、LOCKUP、RESET 之一；`halted` 表示本命令是否暂停过 CPU。
- `core.architecture`：ARMv6-M、ARMv7-M、ARMv8-M Baseline、ARMv8-M Mainline、ARMv8.1-M Mainline。
- `security_state`：暂停时 CPU 所处的安全状态，`secure` 或 `nonsecure`；没有安全扩展时为 null。
- `registers` 使用 pyOCD 的寄存器名。内核没有的寄存器不出现，例如 ARMv6-M 没有 basepri、faultmask。
- `unreadable` 是“名字 → 原因”：`running`（CPU 未暂停）、`secure`（调试连接没有安全权限）、`error`（其它）。系统寄存器读不到时也记在这里。有 `error` 时另带 `errors`，以名字为键放错误说明。
- `system` 是下表中的系统寄存器，地址也在样例 `scb` 中。有安全扩展且调试连接有安全权限时，这些地址读到的是安全视图，另从非安全别名（0xE002EDxx）读 vtor、ccr、shcsr、cfsr、mmfar 放入 `system_ns`。没有安全权限时，标准地址读到的就是非安全视图，没有 `system_ns`，SFSR、SFAR 记为 `secure`（样例 nonsecure_session）。
- `memory` 的 `role` 为 `stack`（带 `register`）、`code` 或 `vectors`（VTOR 处的 64 字节），`data` 为 Base64。
- `skipped` 列出没有读的内容：`role`，栈另带 `register`，`address` 是栈指针或 PC 的值，以及原因：`not_in_ram`（栈指针不在 RAM 中）、`not_readable`（PC 不在 Flash 或 RAM 中，如锁死时）、`running`（CPU 未暂停，不知道栈和代码在哪里，此时没有 `register` 和 `address`）。

| 寄存器 | 地址 | 用途 |
| --- | --- | --- |
| CPUID | 0xE000ED00 | 识别内核 |
| ICSR | 0xE000ED04 | 当前异常号（VECTACTIVE）、挂起状态 |
| VTOR | 0xE000ED08 | 向量表位置 |
| AIRCR | 0xE000ED0C | 有安全扩展时，BFHFNMINS 决定 HardFault、BusFault 由哪一方处理 |
| CCR | 0xE000ED14 | DIV_0_TRP、UNALIGN_TRP 等陷阱开关 |
| SHCSR | 0xE000ED24 | 各故障是否使能、是否正在处理 |
| CFSR | 0xE000ED28 | MMFSR [7:0]、BFSR [15:8]、UFSR [31:16] |
| HFSR | 0xE000ED2C | HardFault 原因 |
| DFSR | 0xE000ED30 | 调试暂停原因 |
| MMFAR、BFAR | 0xE000ED34、0xE000ED38 | 故障地址，只在对应的 VALID 位为 1 时有效 |
| AFSR | 0xE000ED3C | 厂商定义 |
| SFSR、SFAR | 0xE000EDE4、0xE000EDE8 | 安全故障（ARMv8-M 安全扩展） |
| DHCSR | 0xE000EDF0 | 暂停、睡眠、锁死、复位状态；锁死位在 CPU 进入调试状态后清零 |
| DEMCR | 0xE000EDFC | 调试与向量捕获设置 |
| FPCCR | 0xE000EF34 | 有 FPU 时读取；TS 位决定安全栈上的扩展栈帧是否包括 S16–S31 |

## 快照文件

界面可以把快照另存为 `.snapshot.json`：内容就是上面的结果，另加 `elf`（当时加载的 ELF 的文件名和 SHA-256，没有时为 null）。以后在没有硬件时与 ELF 一起重新分析，选择的 ELF 与记录的不同时提示。默认目录为 `<工具目录>\snapshots`（与 `rtt`、`backups`、`watch` 并列），文件名为 `snapshot-YYYYMMDD-HHMMSS`，同名时加序号。打开时检查 `format` 和 `version`，不认识的返回 `SNAPSHOT_INVALID`。

## 分析

`core/fault.py` 的 `analyse(snapshot, elf=None)` 返回报告。没有 ELF 时缺少符号、行号、回溯和 ELF 核对，其余照常。每个结论都带依据：哪个寄存器、哪一位、什么值；原始值随快照保留。

### 种类

按顺序判断：

| kind | 条件 |
| --- | --- |
| `lockup` | `state_before` 为 LOCKUP。它来自暂停前的 DHCSR.S_LOCKUP；CPU 进入调试状态后该位清零，所以快照里的 DHCSR 看不出锁死 |
| `fault` | CFSR、HFSR 或 SFSR 有原因位，或当前异常是故障（HardFault、MemManage、BusFault、UsageFault、SecureFault） |
| `unknown` | 内核有 CFSR、HFSR，却读不到，无法判断 |
| `none` | 以上都不是 |

当前异常号取 xPSR 的 IPSR；没有内核寄存器时取 ICSR.VECTACTIVE。故障位还在、CPU 却不在故障处理中时，报告注明“可能是之前发生并已处理的故障，故障位要由软件写 1 清除”。

### 故障寄存器

逐位解释，只列出为 1 的位。CFSR 的位带子寄存器名，如 `UFSR.DIVBYZERO`、`BFSR.PRECISERR`；HFSR、SFSR 只写位名，如 `FORCED`。

| 寄存器 | 位 |
| --- | --- |
| MMFSR | IACCVIOL(0) 取指违反 MPU；DACCVIOL(1) 数据访问违反 MPU；MUNSTKERR(3) 异常返回出栈时；MSTKERR(4) 异常入栈时；MLSPERR(5) 浮点惰性保存时；MMARVALID(7) MMFAR 有效 |
| BFSR | IBUSERR(8) 取指总线错误；PRECISERR(9) 精确数据总线错误；IMPRECISERR(10) 不精确数据总线错误；UNSTKERR(11)；STKERR(12)；LSPERR(13)；BFARVALID(15) BFAR 有效 |
| UFSR | UNDEFINSTR(16) 未定义指令；INVSTATE(17) 非法状态（如跳转地址的 Thumb 位为 0）；INVPC(18) 非法的 EXC_RETURN；NOCP(19) 协处理器不可用（如未开启 FPU）；STKOF(20) 栈越过下限（ARMv8-M）；UNALIGNED(24) 非对齐访问；DIVBYZERO(25) 整数除以零 |
| HFSR | VECTTBL(1) 取向量失败；FORCED(30) 由可配置故障升级；DEBUGEVT(31) 调试事件 |
| SFSR | INVEP(0)、INVIS(1)、INVER(2)、AUVIOL(3)、INVTRAN(4)、LSPERR(5)、SFARVALID(6)、LSERR(7) |
| DFSR | HALTED(0)、BKPT(1)、DWTTRAP(2)、VCATCH(3)、EXTERNAL(4) |

- DFSR 说明调试暂停的原因（HALTED 表示被调试器暂停），在报告中单独显示，不算故障。
- 故障地址：MMFAR、BFAR、SFAR 分别只在 MMARVALID、BFARVALID、SFARVALID 为 1 时有效。VALID 位为 1 或值不为 0 的列入 `fault_addresses` 并标明是否有效，无效的只显示原值。样例 forced_bus_fault 中 MMFAR 与 BFAR 的值相同（有的内核两者共用存储），但只有 BFAR 有效。
- HFSR.FORCED 为 1 时，HardFault 由可配置故障升级而来，`exception.escalated` 为 true，原因看 CFSR。
- IMPRECISERR：栈帧中的 PC 可能在真正出错的指令之后，报告中注明。
- 有安全扩展时，MMFSR、UFSR 和 MMFAR 分安全状态：按出错代码的安全状态（异常栈帧的 EXC_RETURN.S）从 `system` 或 `system_ns` 中选取，来自 `system_ns` 的寄存器在 `faults` 中写作 `CFSR_NS`、`MMFAR_NS`。BFSR、BFAR、HFSR 不分安全状态，取 `system`。需要的视图读不到时注明。
- ARMv6-M 和 ARMv8-M Baseline 没有 CFSR、HFSR，只能报告 HardFault，不细分原因。

### 回溯

`core/unwind.py` 只按 ELF 的 CFI（`.debug_frame`）回溯，不扫描栈来猜返回地址。

1. 从当前的 PC、SP、LR 开始。每一帧按 PC 找 CFI，算出 CFA（调用者的 SP）。返回地址取 CFI 记录的保存位置，从快照的栈内容中读；没有记录时取 LR，这只在第 0 帧和刚进入被打断上下文的那一帧有效，其它帧遇到这种情况时停止（`lr_unknown`）。
2. 返回地址是 EXC_RETURN（不小于 0xFFFFFF80 且第 1 位为 0）时，进入被打断的上下文：
   - 栈帧所在的栈由 EXC_RETURN 的 SPSEL（第 2 位：MSP 或 PSP）和 S（第 6 位：安全或非安全）决定。若它正是处理函数自己使用的栈，即 MSP 且 S 与处理函数的安全状态 ES（第 0 位）相同，栈帧位于处理函数的 CFA；否则处理函数没有用过这个栈指针，栈帧就在它的当前值处。`basis.frame_at` 记为 `cfa` 或所用栈指针的名字：与 CPU 当前安全状态相同的写 `msp`、`psp`，否则写 `msp_s`、`psp_ns` 这样带安全状态的名字。
   - 栈帧在安全栈上（S 为 1），且处理函数是非安全的（ES 为 0）或 DCRS（第 5 位）为 0 时，栈帧开头是 40 字节的附加状态（完整性签名、保留字和 R4–R11），基本栈帧在它之后，`additional_state` 为 true。
   - 基本栈帧依次是 R0–R3、R12、LR、PC、xPSR，共 0x20 字节。FType（第 4 位）为 0 时后面还有浮点上下文（S0–S15、FPSCR 和保留字），共 0x68 字节；栈帧在安全栈上且 FPCCR.TS（第 26 位）为 1 时再加 S16–S31，共 0xA8 字节。栈帧中 xPSR 的第 9 位为 1 表示入栈时为 8 字节对齐多用了 4 字节（`padding`）。被打断时的 SP（`sp_before`）等于栈帧地址加上这些长度。
   - 没有安全扩展时不看 S、ES、DCRS：只有一个 MSP 和一个 PSP，没有附加状态，`security` 为 null。
   - 被打断的帧按栈帧中的 PC 查找（这是被打断的指令，不减 1），它的 LR 取栈帧中的 LR。
3. 调用者帧按“返回地址减 1”查找函数和行号，得到调用指令所在的行；`pc` 字段仍写返回地址。示例中 Reset_Handler 调用 main 后不再返回，返回地址 0xEC 已在函数之外，减 1 后才落在 Reset_Handler 内。
4. 每一帧带结构化的 `basis`：`current_pc`；`exception_frame`（PC 来自异常栈帧）；`cfi`（由哪个函数的 CFI 得到：CFA 规则，返回地址是从哪个地址读出的还是仍在 LR）；异常边界为 `exc_return`（栈帧位于处理函数的 CFA 还是哪个栈指针处）。
5. `frames` 中函数帧的 `kind` 为 `function`；异常边界单独占一项，`kind` 为 `exception`，带异常名、EXC_RETURN、栈、安全状态、栈帧类型（`basic` 或 `extended`）、地址、是否有附加状态和对齐填充。

样例 usage_fault 的回溯：

```
#0  0x00000052  UsageFault_Handler      sample.c:147   当前 PC
#1  ── UsageFault：EXC_RETURN 0xFFFFFFF9，MSP，基本栈帧，位于 0x2003FFB0（处理函数的 CFA）
#2  0x00000040  scale                   sample.c:73    异常栈帧中的 PC
#3  0x0000006C  sensor_update+0x14      sample.c:87    scale 的 CFI：CFA=SP+0，返回地址在 LR
#4  0x000000A6  app_step+0x2A           sample.c:99    sensor_update 的 CFI：CFA=SP+16，LR 保存在 0x2003FFDC
#5  0x000000DE  main+0xA                sample.c:110   app_step 的 CFI：CFA=SP+16，LR 保存在 0x2003FFEC
#6  0x000000EC  Reset_Handler+0x6       sample.c:117   main 的 CFI：CFA=SP+8，LR 保存在 0x2003FFF4
停止：Reset_Handler 保存的返回地址为 0xFFFFFFFF（复位值）
```

`stop` 带 `reason`，有关时另带 `address`（返回地址、缺少的栈地址或没有 CFI 的地址）和 `function`（停在哪个函数）：

| reason | 含义 |
| --- | --- |
| `return_address_invalid` | 返回地址为 0、0xFFFFFFFF（复位值）或不在 ELF 的代码中：调用链到此结束 |
| `no_cfi` | 该地址没有 CFI：汇编函数、库没有调试信息，或地址不在 ELF 中 |
| `lr_unknown` | 函数没有保存 LR，而 LR 的值已无法确定 |
| `stack_not_captured` | 需要的栈内容不在快照里：加大 `stack_bytes` 再试 |
| `secure_boundary` | 返回地址是 FNC_RETURN（0xFEFFFFFE 或 0xFEFFFFFF）：非安全函数由安全代码调用，调用者在安全侧，本期不继续 |
| `loop` | 同一个栈上 CFA 没有增大，栈可能已损坏 |
| `depth_limit` | 超过 64 帧 |
| `no_registers` | 没有内核寄存器（CPU 未暂停） |
| `lockup` | 锁死时 PC 固定为锁死地址（ARMv8-M 为 0xEFFFFFFE，ARMv6-M、ARMv7-M 为 0xFFFFFFFE），不回溯 |
| `no_elf` | 没有 ELF |

故障位置（`location`）取第一个异常栈帧中的 PC；没有异常栈帧时取当前 PC。出错指令（`instruction`）用 capstone 从 ELF 中反汇编（pyOCD 已依赖 capstone）；ELF 与芯片不一致时不显示。没有 ELF 时回溯只有第 0 帧，且只有地址；第一个异常栈帧只在第 0 帧的 LR 就是 EXC_RETURN、栈帧又不在处理函数的 CFA 处（在 PSP 或另一安全状态的栈上）时能确定，否则 `frame` 为 null。

### ELF 与芯片是否一致

把快照中的 `vectors` 和 `code` 与 ELF 在同一地址的内容比较，`checked` 列出比较过的范围。`match` 为 `yes`（全部相同）、`no`（给出第一个不同的地址；此时符号、行号和回溯都标为“可能不可靠”）或 `unknown`（地址不在 ELF 的加载内容中，例如向量表在 RAM）。

### 报告

报告的字段（样例各场景的 `report`）：

- `kind`；`exception`：异常号、名字、是否由其它故障升级。
- `faults`：寄存器、值、为 1 的位；`fault_addresses`：寄存器、值、是否有效。
- `frame`：第一个异常栈帧，包括栈、安全状态、类型、EXC_RETURN、地址、是否有附加状态、对齐填充、被打断时的 SP 和栈帧中的寄存器。
- `location`、`instruction`；`backtrace`：`frames` 和 `stop`。
- `elf`：核对结果和核对过的范围；`unreadable`：读不到的寄存器，按原因分组。
- `title`、`notes`：说明文字，由实现生成，测试不比较。

导出：文本报告（标题、时间、目标与探针、结论、故障寄存器逐位、栈帧、回溯及依据、读不到的寄存器、ELF 核对、全部原始寄存器值）和快照 JSON。

## 外设寄存器（SVD）

### 来源

1. 目标自带：pyOCD 的部分内置目标附带 SVD，打包在 pyOCD 的 `svd_data.zip` 中；nRF54L15 为 `nrf54l15.svd`（3.6 MB）。连接结果和 `info` 新增 `"svd": {"source": "pyocd", "name": "nrf54l15.svd"}`，没有时为 null。界面从同一个 zip 读取。
2. 用户选择的 `.svd` 文件，随项目配置保存。

### 解析

`core/svd.py` 用标准库解析 XML（nrf54l15.svd 约 0.1 秒），按 CMSIS-SVD 1.3 展开为扁平的寄存器表：

- `derivedFrom`：外设、簇、寄存器、字段和枚举值都可以继承；派生的外设替换基地址、名字和自己写出的元素。
- 数组：`dim`、`dimIncrement`、`dimIndex`，名字中的 `[%s]` 或 `%s` 换成下标。簇也可以是数组，路径写成 `PWM0.SEQ[1].CNT`。
- size、access、resetValue、resetMask 依次从设备、外设、簇继承到寄存器。
- 字段位置有 `bitOffset`+`bitWidth`、`lsb`+`msb`、`bitRange`（`[msb:lsb]`）三种写法。
- 枚举值：`isDefault` 表示其它所有值；`usage` 为 write 的枚举不用于显示读到的值。
- `alternatePeripheral`、`alternateRegister`：同一地址的另一种视图，分别列出。

nrf54l15.svd 中有 183 个外设、129 处 `derivedFrom`、201 个簇、158 个数组，字段全部用 `lsb`/`msb` 表示，没有 `readAction`。

展开结果（样例 `svd.peripherals`，展开了 FICR、派生自 TIMER0 的 TIMER1、UART0 和 PWM0）：每个外设有 `base`、`derived_from`、`group` 和 `registers`。每个寄存器有 `path`、`address`、`size`（位）、`access`、`reset`、`read_action`、`readable` 和 `fields`；字段有 `name`、`lsb`、`width`，有枚举时带 `enums`，每项为 `{"value", "name"}`，`isDefault` 的一项写作 `{"default": true, "name"}`。

### 读取 read_mmio

请求（样例 `read_mmio.request` 的节选）：

```json
{"registers": [{"address": "0x40011140", "width": 32}, {"address": "0x40011400", "width": 16}]}
```

- 1–1024 个寄存器；`address` 接受整数或字符串（同 `read`），`width` 为 8、16 或 32，地址按宽度对齐。每个寄存器用一次该宽度的总线访问读出，因为外设常常不支持其它宽度。
- 不限于内存图：外设、系统控制空间和 FICR 都在内存图之外。读取不暂停 CPU；执行期间暂停 RTT 和变量采样，结束后自动继续。
- 单个寄存器读取失败不影响其它，结果中该项带 `error`（`bus_fault`、`secure` 或 `error`）和说明。
- worker 不判断副作用，由界面按 SVD 决定读哪些：access 为 write-only、writeOnce 的不读；有 `readAction`（读后清除等）的不自动读，用户逐个确认后才读。nrf54l15.svd 没有标注读取副作用，界面注明“SVD 未标注读取副作用”。

结果（样例 `read_mmio.result` 的节选）：`state` 是读取时 CPU 的状态。

```json
{"values": [
  {"address": 1073811776, "width": 32, "value": 1},
  {"address": 1074331648, "width": 32, "error": "bus_fault",
   "message": "读取失败：总线错误（地址没有映射，或外设未上电、没有时钟）"}
], "state": "RUNNING"}
```

查看只读，本期不提供写寄存器。

## 错误码

沿用 [多探针接口](probe-api.md#错误和信号) 中 error 事件的 `code` 和 `details`，core 中抛出的 ToolError 使用同一组 code。F4 新增：

| code | 来源 | 含义 | details |
| --- | --- | --- | --- |
| `SNAPSHOT_INVALID` | 打开快照文件 | 不是本工具的快照，或版本不支持 | `path` |
| `SVD_INVALID` | 加载 SVD | XML 错误或缺少必需的元素 | `path`；能定位时带 `line` |

`ELF_INVALID` 同 F3。`core_snapshot` 中读不到的寄存器、`read_mmio` 中读取失败的寄存器不算错误，写在结果里。数量、宽度、对齐和长度范围等参数错误与现有命令一样，不带 code。

## 界面

- 新增诊断功能，分“故障”和“外设”两部分。批次 B 按导航栏的空间决定放在一个“诊断”页（导航第 9 项，Ctrl+9），用页内的分段切换；导航栏放不下第十项。布局和交互见 [桌面界面设计](ui-design.md#诊断页)。
- 故障：“读取快照”，选项“读取后保持暂停”（默认不勾）和栈读取长度；ELF 与变量页、RTT 页共用。报告依次显示结论与位置、故障寄存器逐位、异常栈帧、回溯（每一帧可以展开依据）、ELF 核对和读不到的寄存器。可以保存快照、打开快照（离线分析）和导出文本报告。
- 外设：SVD 来源（目标自带或文件）、外设列表（可搜索）、寄存器表（地址、读到的值、复位值）和字段解码（枚举名）。“读取”读当前外设中可读的寄存器；有读取副作用的寄存器单独确认。
- 已连接的 worker 缺少能力时，不能读取快照或外设，但可以打开快照文件和 SVD。

## 默认选择

| 项目 | 默认 | 理由 |
| --- | --- | --- |
| 快照时暂停 CPU | 是 | 内核寄存器只能在暂停时读取；暂停只持续读取的几十毫秒 |
| 读取后 | 恢复运行（只恢复本次暂停的） | 少打扰运行中的设备；要继续查看内存或外设时勾选“保持暂停” |
| 栈读取长度 | 每个栈指针 1 KiB | 覆盖常见的十几层调用；回溯提示缺栈时再加大 |
| 回溯依据 | 只用 CFI | 不凭栈中看起来像返回地址的值猜调用链 |
| 快照文件目录 | `<工具目录>\snapshots` | 与 RTT 日志、备份、变量记录并列 |
| SVD | 目标自带优先 | nRF54L15 自带；其它目标选择文件 |
| 有读取副作用的寄存器 | 不自动读取 | 读 FIFO、读后清除会改变设备行为 |

## 本期不做

- 故障发生时自动暂停（向量捕获，DEMCR.VC_*）。这样能得到最可靠的现场，作为下一步。
- 写外设寄存器、修改内核寄存器。
- 没有 `.debug_frame` 时用 `.ARM.exidx` 回溯；越过 FNC_RETURN 继续回溯到另一安全状态；没有 ELF 时按栈内容推测。
- RTOS 的线程列表（如 Zephyr 各线程的栈）。
- 推断锁死的原因：只报告寄存器。
- 浮点寄存器（S0–S31、FPSCR）的显示。

## 测试与验收

core（不需要硬件）：

- 分析：样例 6 个场景的 `report`，逐项比较 kind、exception、faults、fault_addresses、frame、location、instruction、backtrace（frames 与 stop）、elf、unreadable。另外构造：附加状态（ES 为 0、DCRS 为 0 两种）、扩展栈帧（0x68，以及 FPCCR.TS 为 1 时的 0xA8）、对齐填充、另一安全状态的栈、非安全视图中的故障位（`CFSR_NS`）、IMPRECISERR、缺少 CFI、栈不够长、FNC_RETURN、CFA 不增大、没有安全扩展的内核（ARMv7-M、ARMv6-M）、ELF 与芯片不一致、没有 ELF。
- 行号：0x40 为第 73 行（与 addr2line 的 74 不同，见 [ELF](watch-api.md#elf)）。
- SVD：sample-device.svd 展开后与样例 `svd.peripherals` 一致；nrf54l15.svd 能解析，外设数量和若干已知寄存器的地址正确；XML 错误返回 `SVD_INVALID`。
- 快照文件写出后读回相同；格式或版本不对时返回 `SNAPSHOT_INVALID`。

worker（模拟后端）：core_snapshot 的暂停和恢复规则（运行中、睡眠、已暂停、锁死、复位中），`halt` 为 false，栈读到 RAM 末尾为止，栈指针去重和不在 RAM 中，读不到的寄存器（安全、错误），读取失败与取消；read_mmio 的数量、宽度、对齐检查和单项失败。模拟后端新增场景 `fault`：目标停在样例 usage_fault 的状态，Flash 中有示例固件的代码，外设地址按 sample-device.svd 返回值；`info.svd` 为 null，目标自带 SVD 的读取由单元测试覆盖。

界面（模拟 worker，离屏渲染）：读取快照并显示报告、“保持暂停”选项、打开离线快照、导出报告；SVD 自带与文件两种来源、读取外设、有副作用寄存器的确认；缺少能力时禁用读取；深浅主题截图。

## 批次

| 批次 | 内容 | 状态 |
| --- | --- | --- |
| A 契约（本文） | 接口、样例、示例 SVD | 完成（2026-12-21） |
| B 实现 | 后端：`core/fault.py`、`core/unwind.py`、`core/svd.py`、`core/diagnostics.py`，service 与 worker 的命令，pyOCD 和模拟后端的寄存器读取。界面：诊断页（`ui/diagnostics_page.py`） | 完成（2026-12-22） |
| C 接通 | 模拟模式端到端：故障场景 → 读取快照 → 报告 → 保存 → 离线打开；读取外设 | 完成（2026-12-22，模拟模式） |
| D 验证 | 完整回归；更新 README、architecture、ui-design、development-plan；截图；记录实机待验证项 | 模拟部分完成（2026-12-22）；实机见下 |

提交仍按后端、界面、文档分开。

## 实机待验证

以下在模拟后端和离线样例上已有测试，真实硬件上还没有验证：

- nRF54L15（Cortex-M33，有安全扩展和 FPU）上的 `core_snapshot`：暂停、读取、恢复的总用时；`read_core_registers_raw` 能否读出全部名字（msp_s、psp_s、msp_ns、psp_ns、msplim_s、psplim_s），读不到的是否落在 `unreadable`；`security_state` 是否与 DHCSR、EXC_RETURN 一致。
- 没有安全调试权限的会话（非安全调试、APPROTECT 部分开放）：标准地址读到的是否为非安全视图，SFSR、SFAR、非安全别名的读取结果。pyOCD 后端目前只把 `TransferFaultError` 报为 `bus_fault`，不会产生 `secure`；需要确认真实情况下的异常类型，再决定是否区分。
- 真实故障固件：除零、非对齐访问、访问未映射地址（精确与非精确 BusFault）、栈溢出（MSPLIM）、FPU 打开时的扩展栈帧（FPCCR.LSPEN、TS），回溯与 `addr2line`、IDE 调用栈对照；锁死时的读取。
- 运行中目标的暂停与恢复：读完后固件是否继续正常运行（看门狗、外设 DMA、RTT 输出），`keep_halted` 后在设备页恢复。
- `read_mmio`：外设未上电或没有时钟时是否报 `bus_fault`；8、16 位访问在 nRF54L15 外设上的行为；读取 1,024 个寄存器（如 GLOBAL_ICACHEDATA_S 的一半）的用时；FICR、UICR 等不在内存图中的地址。
- 目标自带 SVD：连接真实 nRF54L15 时 `info.svd` 是否为 `nrf54l15.svd`（取自 pyOCD 目标的 `_svd_location`，内部属性，pyOCD 升级时要核对）；其它目标没有 SVD 时为 null。
- 与 RTT、变量采样同时进行时，前后的暂停与恢复；以上流程在 J-Link 上的表现。
