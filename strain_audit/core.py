"""流式 SA02 应变班次审核核心实现。

帧布局（小端）::

    b"SA02" | u32 样点数 n | n * i32 样点 | u32 CRC32

CRC32 覆盖其之前的全部字节（魔数、点数、样点）。本模块只依赖标准库，
输入分片只能遍历一次，处理过程中 Python 堆占用与临时文件写入量均为
有界常量（与班内样点数无关的线性小缓冲）。
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import zlib
from array import array
from collections import namedtuple

__all__ = ["inspect", "ShiftReport", "MAGIC", "MAX_POINTS"]

MAGIC = b"SA02"
MAX_POINTS = 1_000_000

#: 落盘/读盘的块大小（64 KiB），大块缓冲都不超过这个量级加一个分片。
_BLOCK = 1 << 16
_SIGN_BIT = 1 << 31
_U32_MASK = 0xFFFFFFFF
_TEMP_PREFIX = ".strain_audit-"
_TEMP_SUFFIX = ".tmp"

_U32 = struct.Struct("<I")

#: 有效班次的摘要：总点数、下四分位数、中位数、上四分位数。
ShiftReport = namedtuple("ShiftReport", "total q1 median q3")


class _Truncated(Exception):
    """内部信号：流在取满所需字节前结束。

    clean=True 表示流在帧边界上干净结束（没有任何残留字节）；
    clean=False 表示帧中途断流，仍有已取到但不完整的字节。
    """

    __slots__ = ("clean",)

    def __init__(self, clean):
        super().__init__("truncated chunk stream")
        self.clean = clean


class _Streamer:
    """只能遍历一次的 bytes 分片上的字节流。

    只保留至多一个分片的残余（``_buf``），任何字节都不会被反复拼接：

    * :meth:`read_exact` 服务 4 字节的头/尾，至多拼接 4 个单字节分片；
    * :meth:`pipe_payload` 逐分片把载荷落盘，写入侧在本类内做一次
      64 KiB 级合并，分片对象用过即释放，驻留数量与分片大小无关。
    """

    __slots__ = ("_it", "_buf", "_eof")

    def __init__(self, chunks):
        self._it = iter(chunks)
        self._buf = b""
        self._eof = False

    def _pull(self):
        """取下一个非空分片；流已尽时返回 b""。"""
        while not self._eof:
            try:
                piece = next(self._it)
            except StopIteration:
                self._eof = True
                return b""
            if piece:
                return piece
        return b""

    def read_exact(self, size):
        """恰好返回 size 个字节（仅用于很小的定长字段）。"""
        buf = self._buf
        if len(buf) >= size:
            self._buf = buf[size:]
            return buf[:size]

        parts = [buf] if buf else []
        have = len(buf)
        self._buf = b""
        while have < size:
            piece = self._pull()
            if not piece:
                raise _Truncated(clean=(have == 0))
            parts.append(piece)
            have += len(piece)

        data = b"".join(parts)
        self._buf = data[size:]
        return data[:size]

    def pipe_payload(self, nbytes, fh, crc):
        """消费恰好 nbytes 个载荷字节，边落盘边累计 CRC。

        返回更新后的 CRC。每个分片只被处理一次；残余至多一个分片，
        写入在 ``out`` 中合并到块级，避免逐字节系统调用。
        """
        remaining = nbytes
        out = bytearray()
        while remaining:
            if self._buf:
                piece = self._buf
                self._buf = b""
            else:
                piece = self._pull()
                if not piece:
                    if out:
                        fh.write(out)
                    # 已在帧内部，断流永远是非干净截断。
                    raise _Truncated(clean=False)

            if len(piece) <= remaining:
                out.extend(piece)
                remaining -= len(piece)
            else:
                out.extend(piece[:remaining])
                self._buf = piece[remaining:]
                remaining = 0

            if len(out) >= _BLOCK:
                fh.write(out)
                crc = zlib.crc32(out, crc)
                out.clear()

        if out:
            fh.write(out)
            crc = zlib.crc32(out, crc)
        return crc


def _new_temp(scratch):
    """在 scratch 中创建一个仅属于本次调用的空临时文件，返回路径。"""
    fd, path = tempfile.mkstemp(
        prefix=_TEMP_PREFIX, suffix=_TEMP_SUFFIX, dir=scratch
    )
    os.close(fd)
    return path


def _unlink(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _to_signed(raw):
    """把 i32 的无符号表示还原成 Python 有符号整数。"""
    return raw - (1 << 32) if raw & _SIGN_BIT else raw


def _select_quantiles(path, n):
    """从只含 n 个小端 i32 的文件中求三个分位值。

    分位定义为累计比例首次达到 25% / 50% / 75% 的次序统计量，
    即 1 基秩 ceil(n/4)、ceil(n/2)、ceil(3n/4)，转 0 基后减一。

    采用四趟基数选择（每趟 8 位），三个秩在同一趟里并行收窄；
    有符号整数通过与 0x80000000 异或映射成保序的无符号键。
    时间 O(n)，额外内存为若干个 256 长计数器，与 n 无关。
    """
    rank_q1 = (n + 3) // 4 - 1
    rank_med = (n + 1) // 2 - 1
    rank_q3 = (3 * n + 3) // 4 - 1
    targets = sorted({rank_q1, rank_med, rank_q3})

    # 每个状态：[区间内相对秩, 键区间下界, 键区间上界]（闭区间）
    states = [[t, 0, _U32_MASK] for t in targets]
    swap = sys.byteorder != "little"

    for shift in (24, 16, 8, 0):
        # 区间相同的状态共享一组计数器；同层区间要么相同要么不相交。
        groups = []
        for st in states:
            for group in groups:
                if group[0] == st[1] and group[1] == st[2]:
                    group[2].append(st)
                    break
            else:
                groups.append([st[1], st[2], [st]])

        group_lo = [g[0] for g in groups]
        group_hi = [g[1] for g in groups]
        counters = [[0] * 256 for _ in groups]
        group_count = len(groups)

        with open(path, "rb") as fh:
            while True:
                block = fh.read(_BLOCK)
                if not block:
                    break
                vals = array("I")
                vals.frombytes(block)
                if swap:
                    vals.byteswap()
                for raw in vals:
                    key = raw ^ _SIGN_BIT
                    for gi in range(group_count):
                        if group_lo[gi] <= key <= group_hi[gi]:
                            counters[gi][(key >> shift) & 0xFF] += 1
                            break

        for gi, group in enumerate(groups):
            lo, hi, members = group
            lo_bucket = (lo >> shift) & 0xFF
            hi_bucket = (hi >> shift) & 0xFF
            prefix = (lo >> (shift + 8)) << (shift + 8)
            counts = counters[gi]

            member_targets = sorted(m[0] for m in members)
            choices = {}
            start = 0
            ti = 0
            for bucket in range(lo_bucket, hi_bucket + 1):
                end = start + counts[bucket]
                while ti < len(member_targets) and member_targets[ti] < end:
                    choices[member_targets[ti]] = (bucket, start)
                    ti += 1
                start = end

            for st in members:
                bucket, start = choices[st[0]]
                st[1] = prefix | (bucket << shift)
                st[2] = prefix | ((bucket + 1) << shift) - 1
                st[0] -= start

    values = {}
    for target, st in zip(targets, states):
        raw = st[1] ^ _SIGN_BIT
        values[target] = _to_signed(raw)

    return values[rank_q1], values[rank_med], values[rank_q3]


def _emit_outliers(path, q1, q3, emit):
    """按原顺序交付严格落在四分位区间之外的样点。"""
    swap = sys.byteorder != "little"
    index = 0
    with open(path, "rb") as fh:
        while True:
            block = fh.read(_BLOCK)
            if not block:
                break
            vals = array("i")
            vals.frombytes(block)
            if swap:
                vals.byteswap()
            for value in vals:
                if value < q1 or value > q3:
                    emit((index, value))
                index += 1


def inspect(chunks, emit, scratch):
    """连续审核零个或多个 SA02 班次。

    参数:
        chunks: 只能遍历一次的 bytes 分片可迭代对象，每片可空、至多 4096 字节。
        emit: 单参数可调用对象，逐项接收 ``(原点号, 原值)`` 二元组。
        scratch: 可写本地目录，用于存放本函数自建的临时文件。

    返回:
        与流中班次同序的列表，每班一项：有效班次为 :class:`ShiftReport`，
        被拒收的班次为 ``None``。空输入返回 ``[]``。

    拒收规则:
        魔数不符或点数越界（帧边界不可信）立即终止，后续字节不再处理；
        点数合法但 CRC 不符时，本班零交付并继续下一帧（帧长由点数确定）；
        流在帧中途结束或帧尾出现赘字时，最后一项为 ``None``。
        任何拒收都不会向 emit 交付该项所属班次的任何内容。
    """
    if not callable(emit):
        raise TypeError("emit must be callable with one (index, value) tuple")

    stream = _Streamer(chunks)
    reports = []
    temp_path = None

    try:
        while True:
            try:
                magic = stream.read_exact(4)
            except _Truncated as exc:
                if not exc.clean:
                    # 帧边界上残留 1~3 个杂散字节，属于赘字。
                    reports.append(None)
                return reports

            if magic != MAGIC:
                reports.append(None)
                return reports

            try:
                header = stream.read_exact(4)
            except _Truncated:
                reports.append(None)
                return reports

            (count,) = _U32.unpack(header)
            if count == 0 or count > MAX_POINTS:
                # 无法确定帧边界，不能继续解释后续字节。
                reports.append(None)
                return reports

            temp_path = _new_temp(scratch)
            crc = zlib.crc32(MAGIC)
            crc = zlib.crc32(header, crc)

            try:
                with open(temp_path, "wb") as fh:
                    crc = stream.pipe_payload(count * 4, fh, crc)
                    tail = stream.read_exact(4)
            except _Truncated:
                reports.append(None)
                return reports

            (stored_crc,) = _U32.unpack(tail)
            if (crc & _U32_MASK) != stored_crc:
                # 点数合法 => 本帧边界可信，拒收本班后继续下一帧。
                reports.append(None)
                _unlink(temp_path)
                temp_path = None
                continue

            q1, median, q3 = _select_quantiles(temp_path, count)
            _emit_outliers(temp_path, q1, q3, emit)
            reports.append(ShiftReport(count, q1, median, q3))

            _unlink(temp_path)
            temp_path = None
    finally:
        if temp_path is not None:
            _unlink(temp_path)
