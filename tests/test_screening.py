"""Offline regression tests for read-only screens."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from acquisition import screening as s
from acquisition.collector import HOME, Collector


class ReviewTest(unittest.TestCase):
    def test_portable_sample(self):
        result = s.scan([HOME / "samples" / "offline-demo.csv"])
        self.assertFalse(result["fragment_partial"])
        self.assertEqual(len(result["fragments"]), 2)
        exact, tails = result["fragments"]
        self.assertEqual(exact["n"], 8)
        self.assertTrue(exact["a"].endswith("!C1:J1"))
        self.assertTrue(exact["b"].endswith("!B2:I2"))
        self.assertEqual(tails["tails"], ["041", "715", "002", "648", "009", "572"])
        self.assertIn("!D4:K4", s.html_report(result))

    def test_cross_file_column_and_row(self):
        common = [11, 7, 0, 4, 3, 5, 8, 2, 1, 9, 10, 32, 74]
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a.csv", Path(d) / "b.tsv"
            a.write_text("\n".join("col," + str(x) for x in [5, 3] + common + [99]))
            b.write_text("\t".join(map(str, [1] + common + [2, 3])))
            result = s.scan([a, b])
            self.assertEqual(len(result["fragments"]), 1)
            hit = result["fragments"][0]
            self.assertEqual(hit["n"], 13)
            self.assertTrue(hit["a"].endswith("!B3:B15"))
            self.assertTrue(hit["b"].endswith("!B1:N1"))

    def test_same_row_nonoverlap(self):
        a = [9, 15, 0, 13, 3, 5, 8, 2]
        m = s.Match()
        m.add("F1 / Experiment!A1:Q1", a + [7] + a, "")
        self.assertEqual(len(m.fragments.hits), 1)
        self.assertTrue(m.fragments.hits[0]["b"].endswith("!J1:Q1"))
        m = s.Match()
        m.add("A", a[:5] * 3, "")
        self.assertFalse(m.fragments.hits)

    def test_fragment_exclusions(self):
        a = [2.04, 1.81, 8.11, 3.55, 12.50, 5.99, 9.73, 0.02]
        for prev, later in [
            (a, a),
            (a, a[:7] + [999]),
            (a, a[::-1]),
            ([12] + list(range(8)), list(range(8)) + [6]),
            ([x + 0.3 for x in range(9)], [x * x + 0.3 for x in range(10)]),
        ]:
            m = s.Match()
            m.add("A", prev, "")
            m.add("B", later, "")
            self.assertFalse(m.fragments.hits)

    def test_zero_runs_do_not_exhaust_index(self):
        m = s.Match()
        a = [0] * 5000 + [4, 8, 2, 3, 6, 1, 5, 3]
        m.add("A", a + [9], "")
        m.add("B", [3] + a, "")
        self.assertFalse(m.fragments.partial)
        self.assertEqual([x["n"] for x in m.fragments.hits], [5008])
        self.assertIn("零值", m.fragments.hits[0]["hint"])

    def test_pattern_hints(self):
        values = [0.01667, 0.03333, 0.05, 0.06667, 0.08333, 0.1, 0.11667, 0.13333]
        self.assertIn("步长", s.pattern_hint(values, values, None))
        self.assertIn("等差", s.pattern_hint(values, values, list(range(8))))

    def test_fragment_limits(self):
        with patch.object(s, "MAX_WINDOWS", 1):
            result = s.scan([HOME / "samples" / "offline-demo.csv"])
            self.assertTrue(result["fragment_partial"])
            self.assertIn("局部比对达到上限", s.html_report(result))

    def test_fragment_hash_collision(self):
        with patch.object(s, "hash", return_value=0, create=True):
            m = s.Match()
            m.add("A", [1, 6, 4, 7, 11, 9, 12, 10, 2], "")
            m.add("B", [1, 6, 4, 7, 11, 9, 12, 3], "")
            self.assertFalse(m.fragments.hits)

    def test_series(self):
        a = [1.1012, 5.2022, 3.3032, 4.4042, 11.5052]
        for rule, b in [
            ("数值相同", a),
            ("等比例", [x * 1.5 for x in a]),
            ("保留三位小数后相同", [x + 0.0001 for x in a]),
            ("仅小数部分前三位相同", [x + i for i, x in enumerate(a)]),
        ]:
            m = s.Match()
            m.add("A", a, "")
            m.add("B", b, "")
            self.assertEqual([r["rule"] for r in m.hits], [rule])
            if rule == "等比例":
                self.assertAlmostEqual(m.hits[0]["ratio"], 1.5)

    def test_exclude(self):
        d = {(1, j): j for j in range(1, 12)}
        d.update({(2, j): 3 for j in range(1, 12)})
        d.update({(3, j): v for j, v in enumerate([3, 8, 5, "", 3, 7, 4, 2], 1)})
        self.assertEqual(list(s.stretches(d)), [])

    def test_classify(self):
        f = {
            (1, 2): "=A1+0.1",
            (1, 3): "=B1",
            (1, 4): "=TTEST(D7:D8,B7:B8,2,2)",
            (2, 2): "=A2*2",
            (3, 3): "=RAND()",
        }
        rows, counts = s.inspect_formulas(
            {(1, 1): 7, (2, 1): 2}, f, {(1, 2): 7.1, (1, 3): 7.1, (2, 2): 9}
        )
        self.assertEqual(counts["统计或汇总"], 1)
        self.assertEqual(counts["随机函数"], 1)
        self.assertEqual(rows[0]["check"], "吻合")
        self.assertEqual(rows[3]["check"], "缓存差异")

    def test_two_tables(self):
        with tempfile.TemporaryDirectory() as d:
            a = Path(d) / "a.csv"
            b = Path(d) / "b.tsv"
            c = Path(d) / "c.csv"
            a.write_text("1,6,3,5,9\n")
            b.write_text("2\t12\t6\t10\t18\n")
            c.write_bytes(a.read_bytes())
            found = s.scan([a, b, c])
            self.assertEqual(found["n_matches"], 1)
            self.assertEqual(found["files"][2]["duplicate_of"], "F1")

    def test_isolated_failure(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "test.xlsx"
            f.write_text("not a workbook")
            self.assertIn("error", s.scan([f])["files"][0])

    def test_target(self):
        with tempfile.TemporaryDirectory() as d:
            url = "https://www.nature.com/articles/test"
            job = Collector(d, log=lambda x: None)
            job.web.get = Mock(
                side_effect=[
                    (
                        b'<a href="x_MOESM3_ESM.csv">Source Data</a><a href="x_MOESM33_ESM.csv">Source Data</a>',
                        url,
                    ),
                    (b"sample,val\nx,2\n", url + "/x_MOESM33_ESM.csv"),
                ]
            )
            r = job.run([url + "#MOESM33"])[0]
            self.assertEqual(r["state"], "attachment")
            self.assertEqual(job.web.get.call_count, 2)
            self.assertIn("MOESM33", r["supplements"][0]["source"])

    @unittest.skipUnless((HOME / "checks/figure9").exists(), "local article not included")
    def test_real_file(self):
        p = next((HOME / "checks/figure9").glob("*.xlsx"))
        before = hashlib.sha256(p.read_bytes()).hexdigest()
        r = s.scan([p])
        sh = r["files"][0]["sheets"][0]
        self.assertEqual(sh["n_formulas"], 40)
        self.assertEqual(sh["counts"], {"相邻加减常数": 37, "相邻沿用": 2, "统计或汇总": 1})
        self.assertEqual(sum(x["check"] == "吻合" for x in sh["formulas"]), 39)
        self.assertEqual(before, hashlib.sha256(p.read_bytes()).hexdigest())
