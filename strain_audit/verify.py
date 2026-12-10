"""本地核验入口：``python3 -B -m strain_audit.verify``。

覆盖：分位定义、离群交付顺序与边界、任意分片切割一致性、CRC/截断/
赘字/非法点数拒收、多班次隔离、scratch 清理，以及 100 万点班次的
堆峰值（≤2 MiB）与临时文件写入量（≤12 MiB）实测。
"""

import os
import builtins
import struct
import tempfile
import tracemalloc
import unittest
import unittest.mock
import zlib
from array import array
from random import Random

from strain_audit import MAGIC, MAX_POINTS, ShiftReport, inspect
from strain_audit import core as _core

_U32 = struct.Struct("<I")


def build_frame(values, bad_crc=False, bad_magic=False):
    """按 SA02 布局构造一个完整班次的字节串。"""
    payload = array("i", values).tobytes()
    head = MAGIC + _U32.pack(len(values))
    body = head + payload
    crc = zlib.crc32(body) & 0xFFFFFFFF
    if bad_crc:
        crc ^= 0xA5A5A5A5
    data = body + _U32.pack(crc)
    if bad_magic:
        data = b"XXXX" + data[4:]
    return data


def chunked(data, sizes):
    """按给定分片大小序列切字节，允许 0（空片）；一次性迭代器。

    调用方需保证 sizes 中至少有一个非零值，否则无法推进数据。
    """
    pos = 0
    si = 0
    n = len(data)
    while pos < n:
        size = sizes[si % len(sizes)]
        si += 1
        if size == 0:
            yield b""
            continue
        yield data[pos:pos + size]
        pos += size


def brute_quantiles(values):
    """独立的朴素实现，用于交叉验证。"""
    ordered = sorted(values)
    n = len(ordered)
    q1 = ordered[(n + 3) // 4 - 1]
    median = ordered[(n + 1) // 2 - 1]
    q3 = ordered[(3 * n + 3) // 4 - 1]
    report = ShiftReport(n, q1, median, q3)
    outliers = [(i, v) for i, v in enumerate(values) if v < q1 or v > q3]
    return report, outliers


class QuantileTests(unittest.TestCase):
    """分位定义与离群边界的小例子手算核对。"""

    def _run_one(self, values):
        with tempfile.TemporaryDirectory() as scratch:
            got = []
            reports = inspect(chunked(build_frame(values), (3, 1, 0, 7, 2)),
                              got.append, scratch)
        expect_report, expect_outliers = brute_quantiles(values)
        self.assertEqual(reports, [expect_report])
        self.assertEqual(got, expect_outliers)

    def test_hand_computed_tiny_shifts(self):
        # n=1：三个分位都是唯一值，没有严格落在区间外的点。
        self._run_one([42])
        # n=2：秩 1/1/2；q1=a，median=a，q3=b，区间内两点全保留。
        self._run_one([10, 20])
        # n=3：秩 1/2/3，恰好就是最小、中位、最大。
        self._run_one([3, 1, 2])
        # n=4：秩 1/2/3，最大值严格大于 q3 必须交付。
        self._run_one([1, 2, 3, 100])
        # n=5：秩 2/3/4（0 基 1/2/3）。
        self._run_one([5, 1, 4, 2, 3])
        # n=8：q1 秩 2、median 秩 4、q3 秩 6（1 基）。
        self._run_one(list(range(1, 9)))

    def test_full_int32_range_ordering(self):
        values = [0, 2147483647, -2147483648, -1, 0, 2147483647]
        self._run_one(values)

    def test_all_equal_is_still_valid(self):
        values = [7] * 37
        with tempfile.TemporaryDirectory() as scratch:
            emitted = []
            reports = inspect(chunked(build_frame(values), (5,)),
                              emitted.append, scratch)
        self.assertEqual(reports, [ShiftReport(37, 7, 7, 7)])
        self.assertEqual(emitted, [])

    def test_duplicates_keep_original_indices(self):
        values = [5, 1, 5, 1, 5, 9, 5]
        report, outliers = brute_quantiles(values)
        with tempfile.TemporaryDirectory() as scratch:
            emitted = []
            reports = inspect(iter([build_frame(values)]), emitted.append,
                              scratch)
        self.assertEqual(reports, [report])
        self.assertEqual(emitted, outliers)
        # 原值为 9 的点按原顺序、原点号交付。
        self.assertEqual(emitted, [(5, 9)])

    def test_values_equal_to_quartiles_are_kept(self):
        # n=8：q1=第2小=2，median=4，q3=6；2、4、6 本身一律不交。
        values = [6, 2, 4, 8, 1, 3, 5, 7]
        with tempfile.TemporaryDirectory() as scratch:
            emitted = []
            reports = inspect(iter([build_frame(values)]), emitted.append,
                              scratch)
        self.assertEqual(reports, [ShiftReport(8, 2, 4, 6)])
        # 原序：点3=8、点4=1、点7=7 都严格落在 [2, 6] 之外；
        # 恰等于 2、4、6 的样点全部保留。
        self.assertEqual(emitted, [(3, 8), (4, 1), (7, 7)])


class ProtocolTests(unittest.TestCase):
    """帧协议、拒收规则与多班次行为。"""

    def test_empty_input(self):
        with tempfile.TemporaryDirectory() as scratch:
            emitted = []
            reports = inspect(iter(()), emitted.append, scratch)
        self.assertEqual(reports, [])
        self.assertEqual(emitted, [])

    def test_split_invariance_all_positions(self):
        rng = Random(101)
        values = [rng.randint(-50, 50) for _ in range(63)]
        data = build_frame(values)
        expect_report, expect_outliers = brute_quantiles(values)

        for size in list(range(1, 17)) + [37, 256, 1024, 4096]:
            sizes = [size]
            with tempfile.TemporaryDirectory() as scratch:
                emitted = []
                reports = inspect(chunked(data, sizes), emitted.append,
                                  scratch)
            self.assertEqual(reports, [expect_report],
                             f"分片大小 {size} 下摘要不一致")
            self.assertEqual(emitted, expect_outliers,
                             f"分片大小 {size} 下交付不一致")

    def test_empty_chunks_everywhere(self):
        values = [-3, 10, -3, 10, 0, 10, -3]
        data = build_frame(values)
        sizes = [0, 0, 1, 0, 4, 2, 0, 9, 0]
        with tempfile.TemporaryDirectory() as scratch:
            emitted = []
            reports = inspect(chunked(data, sizes), emitted.append, scratch)
        report, outliers = brute_quantiles(values)
        self.assertEqual(reports, [report])
        self.assertEqual(emitted, outliers)

    def test_bad_crc_zero_delivery_and_next_shift_ok(self):
        good = build_frame([1, 2, 3, 4, 5])
        bad = build_frame([1, 2, 3, 4, 5], bad_crc=True)
        data = bad + good
        with tempfile.TemporaryDirectory() as scratch:
            emitted = []
            reports = inspect(chunked(data, (13, 3, 4096)), emitted.append,
                              scratch)
        self.assertEqual(reports[0], None)
        self.assertEqual(reports[1], ShiftReport(5, 2, 3, 4))
        # 坏班零交付，只看到好班的离群项（1 和 5 在 q1=2、q3=4 之外）。
        self.assertEqual(emitted, [(0, 1), (4, 5)])

    def test_truncated_at_every_position(self):
        values = list(range(20))
        data = build_frame(values)
        for cut in range(1, len(data)):
            with tempfile.TemporaryDirectory() as scratch:
                emitted = []
                reports = inspect(chunked(data[:cut], (1, 2, 5)),
                                  emitted.append, scratch)
            self.assertEqual(reports, [None], f"截断位置 {cut} 未拒收")
            self.assertEqual(emitted, [], f"截断位置 {cut} 发生了交付")

    def test_truncation_after_good_shift(self):
        data = build_frame([1, 2, 3]) + b"SA02\x05"
        with tempfile.TemporaryDirectory() as scratch:
            emitted = []
            reports = inspect(chunked(data, (7,)), emitted.append, scratch)
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[0], ShiftReport(3, 1, 2, 3))
        self.assertIsNone(reports[1])

    def test_trailing_garbage_bytes(self):
        for tail in (b"\x00", b"\x01\x02", b"\x01\x02\x03"):
            data = build_frame([1, 2, 3, 4]) + tail
            with tempfile.TemporaryDirectory() as scratch:
                emitted = []
                reports = inspect(chunked(data, (4,)), emitted.append,
                                  scratch)
            self.assertEqual(len(reports), 2)
            self.assertIsInstance(reports[0], ShiftReport)
            self.assertIsNone(reports[1])

    def test_bad_magic_stops_stream(self):
        data = build_frame([1, 2], bad_magic=True) + build_frame([9, 8])
        with tempfile.TemporaryDirectory() as scratch:
            emitted = []
            reports = inspect(chunked(data, (6,)), emitted.append, scratch)
        self.assertEqual(reports, [None])
        self.assertEqual(emitted, [])

    def test_illegal_point_counts(self):
        for n in (0, MAX_POINTS + 1, 0xFFFFFFFF):
            frame = MAGIC + _U32.pack(n)
            with tempfile.TemporaryDirectory() as scratch:
                emitted = []
                reports = inspect(chunked(frame, (3,)), emitted.append,
                                  scratch)
            self.assertEqual(reports, [None])
            self.assertEqual(emitted, [])

    def test_count_boundary_one_million_accepted(self):
        values = [((i * 2654435761) & 0xFFFFFFFF) - (1 << 31)
                  for i in range(MAX_POINTS)]
        data = build_frame(values)
        with tempfile.TemporaryDirectory() as scratch:
            reports = inspect(chunked(data, (4096,)), lambda item: None,
                              scratch)
        self.assertEqual(reports[0].total, MAX_POINTS)

    def test_multiple_shifts_share_scratch_independently(self):
        rng = Random(7)
        frames = []
        expected = []
        for _ in range(4):
            values = [rng.randint(-20, 20) for _ in range(rng.randint(1, 30))]
            frames.append(build_frame(values))
            expected.append(brute_quantiles(values))
        # 中间插一个 CRC 损坏班。
        frames.insert(2, build_frame([1, 2, 3], bad_crc=True))
        expected.insert(2, (None, []))
        data = b"".join(frames)

        with tempfile.TemporaryDirectory() as scratch:
            caller_file = os.path.join(scratch, "caller-owned.txt")
            with open(caller_file, "wb") as fh:
                fh.write(b"keep me")
            emitted = []
            reports = inspect(chunked(data, (11, 1, 4096, 0, 64)),
                              emitted.append, scratch)

            leftovers = sorted(os.listdir(scratch))
            with open(caller_file, "rb") as fh:
                self.assertEqual(fh.read(), b"keep me")
            # 临时材料全部清走，只剩调用方自己的文件。
            self.assertEqual(leftovers, ["caller-owned.txt"])

        flat_outliers = []
        for report, outliers in expected:
            if report is not None:
                self.assertIn(report, reports)
                flat_outliers.extend(outliers)
        self.assertEqual(reports[2], None)
        self.assertEqual(emitted, flat_outliers)

    def test_temp_cleanup_when_emit_raises(self):
        values = list(range(10))
        with tempfile.TemporaryDirectory() as scratch:
            def boom(_item):
                raise RuntimeError("consumer exploded")

            with self.assertRaises(RuntimeError):
                inspect(chunked(build_frame(values), (4,)), boom, scratch)
            self.assertEqual(
                [n for n in os.listdir(scratch)
                 if n.startswith(_core._TEMP_PREFIX)],
                [],
            )

    def test_emit_receives_two_tuples_only(self):
        seen = []
        with tempfile.TemporaryDirectory() as scratch:
            inspect(chunked(build_frame([1, 2, 100]), (2,)),
                    lambda item: seen.append(item), scratch)
        self.assertTrue(all(isinstance(item, tuple) and len(item) == 2
                            for item in seen))

    def test_non_callable_emit_rejected(self):
        with tempfile.TemporaryDirectory() as scratch:
            with self.assertRaises(TypeError):
                inspect(iter(()), None, scratch)


class FuzzTests(unittest.TestCase):
    """随机帧 + 随机切割的朴素实现交叉验证。"""

    def test_random_frames(self):
        rng = Random(20261210)
        for _ in range(120):
            n = rng.randint(1, 60)
            values = [rng.randint(-6, 6) for _ in range(n)]
            if rng.random() < 0.2:
                values += rng.choice([
                    [-2147483648], [2147483647], [-1], [0],
                ])
            sizes = [rng.choice([0, 1, 2, 3, 5, 8, 13, 64, 4096])
                     for _ in range(rng.randint(1, 6))]
            if not any(sizes):
                sizes[-1] = 1
            expect_report, expect_outliers = brute_quantiles(values)
            with tempfile.TemporaryDirectory() as scratch:
                emitted = []
                reports = inspect(chunked(build_frame(values), sizes),
                                  emitted.append, scratch)
            self.assertEqual(reports, [expect_report])
            self.assertEqual(emitted, expect_outliers)


class ResourceBudgetTests(unittest.TestCase):
    """100 万点班次：堆峰值 ≤2 MiB、临时写入 ≤12 MiB。"""

    def test_large_shift_budgets_and_correctness(self):
        rng = Random(99)
        n = MAX_POINTS
        values = [rng.randint(-2147483648, 2147483647) for _ in range(n)]
        data = build_frame(values)
        expect_report, expect_outliers = brute_quantiles(values)

        real_open = builtins.open
        written = 0

        def counting_open(path, mode="r", *args, **kwargs):
            fh = real_open(path, mode, *args, **kwargs)
            if "w" in mode or "a" in mode:
                real_write = fh.write

                def write_wrap(buf, *wargs, **wkwargs):
                    nonlocal written
                    written += len(buf)
                    return real_write(buf, *wargs, **wkwargs)

                fh.write = write_wrap
            return fh

        with tempfile.TemporaryDirectory() as scratch:
            emitted_count = 0

            def sink(item):
                nonlocal emitted_count
                emitted_count += 1

            tracemalloc.start()
            baseline, _ = tracemalloc.get_traced_memory()
            try:
                with unittest.mock.patch("builtins.open", counting_open):
                    reports = inspect(chunked(data, (4096,)), sink, scratch)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            leftovers = os.listdir(scratch)

        delta_peak = peak - baseline
        self.assertLessEqual(
            delta_peak, 2 * 1024 * 1024,
            f"新增堆峰值 {delta_peak} 字节超过 2 MiB",
        )
        self.assertLessEqual(
            written, 12 * 1024 * 1024,
            f"临时写入 {written} 字节超过 12 MiB",
        )
        self.assertEqual(leftovers, [])
        self.assertEqual(reports, [expect_report])
        self.assertEqual(emitted_count, len(expect_outliers))
        print(f"\n[资源实测] 100 万点：新增堆峰值 {delta_peak} 字节"
              f"（{delta_peak / 1024:.1f} KiB），临时写入 {written} 字节"
              f"（{written / 1024 / 1024:.2f} MiB），离群 {emitted_count} 项")

    def test_large_shift_single_byte_chunks_budget(self):
        """极端分片：约 400 万个 1 字节分片 + 丢弃型逐项出口。"""
        rng = Random(123)
        n = MAX_POINTS
        values = [rng.randint(-2147483648, 2147483647) for _ in range(n)]
        data = build_frame(values)
        expect_report, expect_outliers = brute_quantiles(values)

        def single_bytes(blob):
            for byte in blob:
                yield bytes((byte,))

        with tempfile.TemporaryDirectory() as scratch:
            emitted_count = 0

            def sink(item):
                nonlocal emitted_count
                emitted_count += 1

            tracemalloc.start()
            baseline, _ = tracemalloc.get_traced_memory()
            try:
                reports = inspect(single_bytes(data), sink, scratch)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            leftovers = os.listdir(scratch)

        delta_peak = peak - baseline
        self.assertLessEqual(delta_peak, 2 * 1024 * 1024)
        self.assertEqual(leftovers, [])
        self.assertEqual(reports, [expect_report])
        self.assertEqual(emitted_count, len(expect_outliers))
        print(f"\n[资源实测] 100 万点/1 字节分片：新增堆峰值 {delta_peak}"
              f" 字节（{delta_peak / 1024:.1f} KiB），离群 {emitted_count} 项")


if __name__ == "__main__":
    unittest.main(verbosity=2)
