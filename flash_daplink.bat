@setlocal & set "PYTHONIOENCODING=utf-8" & python -x "%~f0" %* & call exit /b %%ERRORLEVEL%%
# 第 1 行是批处理：用 python -x（跳过第 1 行）把本文件当作 Python 脚本运行，运行完带着 Python 的
# 返回码立即退出（0 = 成功）。cmd 只执行第 1 行，所以启动命令必须全部写在这一行里。这样不管文件是
# CRLF 还是 LF 换行、里面有多少中文，cmd 都不会解析错位（多行批处理遇到 UTF-8 中文时会把行的碎片当命令执行）。
#
# DAPLink (CMSIS-DAP) + pyOCD 烧录 nRF54L15
#   用法: flash_daplink.bat [hex文件]
#         不带参数时烧录本脚本所在目录的 merged.hex；也可以把 hex 文件拖到本脚本上。
#         flash_daplink.bat --recover   只整片擦除、不烧录（相当于 nrfjprog --recover）
#   依赖: Python 3 + pyOCD（pip install -U pyocd，需要带内置 nrf54l 目标的版本）
#   流程: 只选 CMSIS-DAP 探针 -> 复位并暂停 -> 擦写 -> 逐字节读回校验 -> 复位运行
#         --recover: CTRL-AP ERASEALL 擦掉整个 RRAM（含 UICR）-> 读回查空（应全为 0xFF）
#   注意: 如果芯片开了 APPROTECT，pyOCD 会自动整片擦除来解锁（相当于 nrfjprog --recover），
#         RRAM 里的数据（包括 settings 分区）会全部清掉。

# ================================ 配置 ================================
TARGET = 'nrf54l'           # pyOCD 目标名，nRF54L15 对应 nrf54l
SWD_FREQ = '10M'             # SWD 时钟；连线较长或连接不稳定时改成 '1M'
ERASE_MODE = 'sector'       # 'sector': 只擦 hex 覆盖到的 4KB 扇区，其余区域（如 settings）保留
                            # 'chip'  : 先整片擦除
PROBE_UID = ''              # 探针序列号（写一部分即可）。留空 = 自动选唯一的 CMSIS-DAP 探针，有多个时会提示选择。
                            # 只匹配 CMSIS-DAP，不会误用同时插着的 J-Link。
DEFAULT_HEX = 'merged.hex'  # 不带参数运行时，烧录本脚本所在目录下的这个文件
PAUSE_AT_END = False        # 双击运行时想停下来看结果，改成 True
# =====================================================================

import os
import sys

# 不从脚本所在目录导入模块，免得目录里同名的 .py 文件干扰
if sys.path and os.path.abspath(sys.path[0]) == os.path.dirname(os.path.abspath(__file__)):
    del sys.path[0]

import logging
import time


class VerifyError(Exception):
    pass


class _HideNoise(logging.Filter):
    """芯片没开 APPROTECT（开发阶段的正常状态）时 pyOCD 也会报 "not in a secure state"，过滤掉以免误解。"""

    def filter(self, record):
        msg = record.getMessage()
        return 'not in a secure state' not in msg and 'Checking CTRL-AP' not in msg


def fix_page_buffers(target):
    """pyOCD 内置 nrf54l 目标给烧写算法的两个页缓冲区是 0x20001000 和 0x20001004，只隔 4 字节，
    但 pyOCD 每次下发 4KB 一页。双缓冲烧写时，当前页还没写完，下一页的数据就会覆盖它的缓冲区，
    有写坏数据的风险。这里把缓冲区放到算法栈顶之后，按页大小错开。"""
    for region in target.memory_map.regions:
        if not region.is_flash or region.flash is None:
            continue
        flash, size = region.flash, region.page_size
        bufs = sorted(flash.page_buffers)
        stack_top = flash.flash_algo.get('begin_stack', 0)
        if not bufs or (bufs[0] >= stack_top and all(b - a >= size for a, b in zip(bufs, bufs[1:]))):
            continue
        base = (max(bufs[0], stack_top) + 0xFFF) & ~0xFFF
        new_bufs = [base + n * size for n in range(len(bufs))]
        ram = target.memory_map.get_region_for_address(new_bufs[-1] + size - 1)
        if ram is None or not ram.is_ram:
            raise RuntimeError('RAM 不够放下互不重叠的页缓冲区')
        flash.page_buffers = new_bufs


def recover_chip(session, target):
    """--recover：通过 CTRL-AP 发 ERASEALL，擦掉整个 RRAM（含 UICR、SICR），和 nrfjprog --recover 一样，
    芯片锁住或固件跑飞时也能擦。擦完 CTRL-AP 会复位芯片，再把 RRAM 主区逐块读回，确认全是 0xFF。"""
    from pyocd.core.target import Target

    print('整片擦除（CTRL-AP ERASEALL）...')
    if not target.mass_erase():
        raise RuntimeError('整片擦除失败：等待 ERASEALLSTATUS 超时')
    # mass_erase() 最后写 CTRL-AP RESET 复位芯片，但这两次写只进了探针的发送队列，它里面的 0.2 s 延时其实等在
    # 复位之前；不先发出去的话，复位会和下一次读一起发，读正好撞上芯片在复位 -> FAULT ACK。先发出去再等复位完成。
    target.flush()
    time.sleep(0.2)
    # 芯片是被 CTRL-AP 复位的，pyOCD 不知道，通知它丢掉 DP/AP 的寄存器缓存
    session.notify(Target.Event.POST_RESET, target)

    region = target.memory_map.get_boot_memory()
    print(f'查空校验（读回 0x{region.start:08X}-0x{region.end:08X}，应全为 0xFF）...')
    for addr in range(region.start, region.end + 1, 0x10000):
        data = bytes(target.read_memory_block8(addr, min(0x10000, region.end + 1 - addr)))
        i = len(data) - len(data.lstrip(b'\xff'))
        if i < len(data):
            raise VerifyError(f'0x{addr + i:08X} 读回 0x{data[i]:02X}，应为 0xFF')


def main(argv, recover=False):
    if not recover:
        script_dir = os.path.dirname(os.path.abspath(argv[0]))
        hex_path = os.path.abspath(argv[1]) if len(argv) > 1 else os.path.join(script_dir, DEFAULT_HEX)
        if not os.path.isfile(hex_path):
            print(f'[错误] 找不到烧录文件: {hex_path}')
            return 2
        if ERASE_MODE not in ('sector', 'chip', 'auto'):
            print(f"[错误] ERASE_MODE 只能是 'sector' / 'chip' / 'auto'，当前是: {ERASE_MODE!r}")
            return 2
    try:
        from intelhex import IntelHex
        from pyocd.core.exceptions import TransferError
        from pyocd.core.helpers import ConnectHelper
        from pyocd.flash.file_programmer import FileProgrammer
        from pyocd.target import TARGET as KNOWN_TARGETS
        from pyocd.utility.cmdline import convert_frequency
    except ImportError as err:
        print(f'[错误] 缺少 Python 包（{err}），请先执行: pip install -U pyocd')
        return 2
    if TARGET not in KNOWN_TARGETS:
        print(f'[错误] 当前 pyOCD 不支持目标 {TARGET}，请升级: pip install -U pyocd')
        return 2

    logging.basicConfig(level=logging.WARNING, format='%(levelname)s: %(message)s')
    logging.getLogger('pyocd.target.family.target_nRF54L').setLevel(logging.INFO)  # 芯片型号、BLE MAC、APPROTECT 解锁
    logging.getLogger('pyocd.flash.loader').setLevel(logging.INFO)  # 擦写进度和统计
    for handler in logging.getLogger().handlers:
        handler.addFilter(_HideNoise())

    if recover:
        print('操作: 整片擦除（--recover），不烧录')
        print(f'目标: {TARGET}   SWD: {SWD_FREQ}')
    else:
        ih = IntelHex(hex_path)
        segments = ih.segments()
        print(f'烧录文件: {hex_path}')
        print(f'HEX 内容: {sum(e - s for s, e in segments)} 字节，'
              + ', '.join(f'0x{s:08X}-0x{e - 1:08X}' for s, e in segments))
        print(f'目标: {TARGET}   SWD: {SWD_FREQ}   擦除: {ERASE_MODE}')

    session = ConnectHelper.session_with_chosen_probe(
        blocking=False, unique_id='cmsisdap:' + PROBE_UID, target_override=TARGET,
        frequency=convert_frequency(SWD_FREQ))
    if session is None:
        print('[错误] 没有找到 CMSIS-DAP / DAPLink 探针' + (f'（序列号含 {PROBE_UID}）' if PROBE_UID else ''))
        return 3
    print(f'探针: {session.probe.description} ({session.probe.unique_id})')

    t0 = time.time()
    with session:
        target = session.target
        try:
            if recover:
                recover_chip(session, target)
            else:
                target.reset_and_halt()
                fix_page_buffers(target)
                FileProgrammer(session, chip_erase=ERASE_MODE).program(hex_path, file_format='hex')

                print('读回校验...')
                for seg_start, seg_end in segments:
                    expected = ih.tobinstr(start=seg_start, size=seg_end - seg_start)
                    actual = bytes(target.read_memory_block8(seg_start, seg_end - seg_start))
                    if actual != expected:
                        i = next(n for n in range(len(expected)) if actual[n] != expected[n])
                        raise VerifyError(f'0x{seg_start + i:08X} 读回 0x{actual[i]:02X}，应为 0x{expected[i]:02X}')
        except BaseException:
            # 失败时断开后让 CPU 保持暂停，不运行写了一半的固件
            session.options.set('resume_on_disconnect', False)
            raise
        print(f'校验通过，耗时 {time.time() - t0:.1f} s')

        try:
            target.reset()
        except TransferError:
            # 复位瞬间调试口可能短暂断开，属正常（pyOCD 自己的 load 命令也这样处理）
            session.options.set('resume_on_disconnect', False)
    return 0


if __name__ == '__main__':
    recover = len(sys.argv) > 1 and sys.argv[1].lower() == '--recover'
    try:
        rc = main(sys.argv, recover)
    except KeyboardInterrupt:
        print('\n[取消] 用户中断')
        rc = 130
    except Exception as err:
        print(f'[错误] {type(err).__name__}: {err}')
        rc = 1
    print()
    if rc == 0:
        print('[SUCCESS] 整片擦除完成，查空通过。' if recover else '[SUCCESS] 烧录并校验通过，芯片已复位运行。')
    else:
        print(f'[FAILED] 错误码 {rc}')
        if rc == 1:
            print('可能原因:\n'
                  '  1. SWDIO / SWCLK / GND 接线不良，或目标板没上电\n'
                  "  2. SWD 时钟太高，把 SWD_FREQ 改成 '1M' 再试\n"
                  '  3. 芯片处于 System OFF 等低功耗状态，复位或重新上电后再试')
        elif rc == 3:
            print('检查 DAPLink 的 USB 连接，可以用 pyocd list 确认探针是否被识别。')
    if PAUSE_AT_END:
        try:
            input('按回车键退出...')
        except EOFError:
            pass
    sys.exit(rc)
