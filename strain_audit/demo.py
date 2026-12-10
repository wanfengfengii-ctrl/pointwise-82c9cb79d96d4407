"""业务演示入口：``python3 -B -m strain_audit.demo``。

先用坏 CRC、截断、非法点数、坏魔数等异常输入展示受控拒收（零交付），
再用合法班次（含跨头/样点/尾的任意字节切割）展示解码与离群交付，
最后演示同一 scratch 目录连续处理多个班次互不影响。
"""

import os
import struct
import sys
import tempfile
import zlib
from array import array

from strain_audit import MAGIC, ShiftReport, inspect

_U32 = struct.Struct("<I")


def build_frame(values, *, bad_crc=False, bad_magic=False):
    head = MAGIC + _U32.pack(len(values))
    payload = array("i", values).tobytes()
    body = head + payload
    crc = zlib.crc32(body) & 0xFFFFFFFF
    if bad_crc:
        crc ^= 0xA5A5A5A5
    frame = body + _U32.pack(crc)
    if bad_magic:
        frame = b"XXXX" + frame[4:]
    return frame


def awkward_chunks(data, pattern=(1, 0, 3, 7, 2, 4096, 5)):
    """按别扭的尺寸序列切割，空片也保留，模拟任意分片边界。"""
    pos = 0
    i = 0
    out = []
    n = len(data)
    while pos < n:
        size = pattern[i % len(pattern)]
        i += 1
        if size == 0:
            out.append(b"")
            continue
        out.append(data[pos:pos + size])
        pos += size
    return out


def describe(report, emitted):
    if report is None:
        print("  结果: 拒收 (None)，出口收到 0 项")
        assert emitted == [], "拒收班次不得有任何交付"
        return
    print(f"  结果: 有效班次 total={report.total} "
          f"Q1={report.q1} median={report.median} Q3={report.q3}")
    print(f"  离群交付（严格落在 [{report.q1}, {report.q3}] 之外）:")
    if emitted:
        for index, value in emitted:
            print(f"    点号 {index:>3d}  原值 {value}")
    else:
        print("    （无）")


def main():
    scratch = tempfile.mkdtemp(prefix="strain-audit-demo-")
    print(f"scratch 目录: {scratch}")
    print("=" * 68)

    print("场景 1：CRC 被篡改的班次（合法点数，可控拒收后继续下一帧）")
    values = [1, 2, 3, 4, 5]
    print(f"  样点: {values}（CRC 异或 0xA5A5A5A5）")
    emitted = []
    reports = inspect(awkward_chunks(build_frame(values, bad_crc=True)),
                      emitted.append, scratch)
    describe(reports[0], emitted)

    print()
    print("场景 2：帧中途截断的班次")
    frame = build_frame([10, 20, 30, 40])
    emitted = []
    reports = inspect(awkward_chunks(frame[: len(frame) - 6]),
                      emitted.append, scratch)
    describe(reports[0], emitted)

    print()
    print("场景 3：点数越界（0 与 100 万零 1）")
    emitted = []
    bad_count = MAGIC + _U32.pack(0)
    reports = inspect(iter([bad_count]), emitted.append, scratch)
    describe(reports[0], emitted)
    emitted = []
    bad_count = MAGIC + _U32.pack(1_000_001)
    reports = inspect(iter([bad_count]), emitted.append, scratch)
    describe(reports[0], emitted)

    print()
    print("场景 4：坏魔数 + 帧尾赘字")
    emitted = []
    data = build_frame([7, 8], bad_magic=True)
    reports = inspect(awkward_chunks(data), emitted.append, scratch)
    describe(reports[0], emitted)
    emitted = []
    data = build_frame([7, 8, 9]) + b"\xAA\xBB"
    reports = inspect(awkward_chunks(data), emitted.append, scratch)
    print("  帧尾追加 2 个杂散字节：")
    describe(reports[-1], emitted)

    print()
    print("场景 5：合法班次，分片边界横跨头/样点/CRC，解码正常")
    values = [15, -3, 15, 42, 0, -8, 15, 7, 30, 15]
    print(f"  样点: {values}")
    emitted = []
    reports = inspect(awkward_chunks(build_frame(values)),
                      emitted.append, scratch)
    describe(reports[0], emitted)
    # n=10：秩 ceil(10/4)=3 -> Q1=0，秩 5 -> median=15，秩 8 -> Q3=15。
    assert reports[0] == ShiftReport(10, 0, 15, 15)
    # 严格落在 [0, 15] 之外的只有 -3、42、-8、30，按原序交付。
    assert emitted == [(1, -3), (3, 42), (5, -8), (8, 30)], emitted

    print()
    print("场景 6：全班同值，摘要有效且零离群")
    values = [2026] * 16
    emitted = []
    reports = inspect(awkward_chunks(build_frame(values)),
                      emitted.append, scratch)
    describe(reports[0], emitted)
    assert reports[0] == ShiftReport(16, 2026, 2026, 2026)

    print()
    print("场景 7：同一 scratch 连续处理多班（坏班夹在好班之间）")
    stream = b"".join([
        build_frame([1, 2, 3, 4, 5]),
        build_frame([9, 9, 9], bad_crc=True),
        build_frame(list(range(-2, 3))),
    ])
    caller_file = os.path.join(scratch, "caller-owned.txt")
    with open(caller_file, "wb") as fh:
        fh.write(b"do not touch")
    emitted = []
    reports = inspect(awkward_chunks(stream), emitted.append, scratch)
    for i, report in enumerate(reports):
        print(f"  班次 {i}: "
              + ("拒收" if report is None else
                 f"total={report.total} Q1={report.q1} "
                 f"median={report.median} Q3={report.q3}"))
    print(f"  出口累计收到 {len(emitted)} 项（坏班无贡献）: {emitted}")
    leftovers = sorted(os.listdir(scratch))
    print(f"  结束后 scratch 内容: {leftovers}（仅调用方原文件）")
    assert reports[1] is None
    assert leftovers == ["caller-owned.txt"], leftovers

    print()
    print("全部演示断言通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
